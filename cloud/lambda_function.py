"""read-aloud API — AWS Lambda (Function URL, payload v2).

Stateless control plane: verifies Google ID tokens, mints our session cookie,
enqueues jobs to SQS, and reads results/metadata/progress from S3. The Mac Mini
worker does the actual synthesis. No database — S3 is the store.

S3 layout (bucket = RA_DATA_BUCKET):
    {uid}/{id}.mp3              audio
    {uid}/{id}.json            metadata
    {uid}/jobs/{id}.json       live progress
    {uid}/usage/{day}.json     daily job counter (quota)
"""
import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from email.utils import formatdate
from xml.sax.saxutils import escape

import boto3
import jwt
from botocore.config import Config
from google.auth.transport import requests as greq
from google.oauth2 import id_token as gidt

GOOGLE_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
QUEUE_URL = os.environ["RA_QUEUE_URL"]
BUCKET = os.environ["RA_DATA_BUCKET"]
SESSION_TTL = int(os.environ.get("SESSION_TTL", "86400"))  # 24h
SECRET_PARAM = os.environ.get("RA_SECRET_PARAM", "/read-aloud/session-secret")
DAILY_JOBS = int(os.environ.get("RA_DAILY_JOBS", "50"))
MAX_CHARS = 20000
COOKIE = "ra_session"
OWNER_EMAIL = os.environ.get("RA_OWNER_EMAIL", "").lower()  # break-glass: always allowed
ALLOWLIST_KEY = "_config/allowlist.json"

s3 = boto3.client("s3", region_name="us-east-1",
                  config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
sqs = boto3.client("sqs")
ssm = boto3.client("ssm", region_name="us-east-1")


def _load_secret():
    try:
        val = ssm.get_parameter(Name=SECRET_PARAM, WithDecryption=True)["Parameter"]["Value"]
        print("session secret loaded from SSM")
        return val
    except Exception as e:  # noqa: BLE001 — env fallback during transition
        env = os.environ.get("SESSION_SECRET")
        if env:
            print(f"SSM secret unavailable ({e}); using env fallback")
            return env
        raise


SESSION_SECRET = _load_secret()

try:
    with open(os.path.join(os.path.dirname(__file__), "index.html"), encoding="utf-8") as _f:
        INDEX_HTML = _f.read()
except OSError:
    INDEX_HTML = "<!doctype html><h1>read-aloud</h1>"

# Static app-shell files (PWA): fixed list, bundled next to this file by build.sh.
# path -> (bundled file, content-type, cache-control, binary)
_STATIC_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "no-cache", False),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8", "no-cache", False),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png", "public, max-age=86400", True),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png", "public, max-age=86400", True),
    "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png", "public, max-age=86400", True),
    "/icons/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png", "public, max-age=86400", True),
    "/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png", "public, max-age=86400", True),
    "/apple-touch-icon-precomposed.png": ("icons/apple-touch-icon.png", "image/png", "public, max-age=86400", True),
}
STATIC = {}
for _path, (_file, _ctype, _cache, _binary) in _STATIC_FILES.items():
    try:
        with open(os.path.join(os.path.dirname(__file__), _file), "rb") as _f:
            _raw = _f.read()
    except OSError:
        continue
    STATIC[_path] = {"statusCode": 200, "headers": {"content-type": _ctype, "cache-control": _cache},
                     "isBase64Encoded": _binary,
                     "body": base64.b64encode(_raw).decode() if _binary else _raw.decode("utf-8")}
_greq = greq.Request()


# --------------------------------------------------------------------------- #
# response + request helpers (Lambda Function URL payload v2)
# --------------------------------------------------------------------------- #
def reply(status, body=None, cookies=None):
    out = {"statusCode": status, "headers": {"content-type": "application/json"},
           "body": json.dumps(body if body is not None else {})}
    if cookies:
        out["cookies"] = cookies
    return out


def redirect(url):
    return {"statusCode": 302, "headers": {"location": url}, "body": ""}


def get_cookie(event, name):
    for c in event.get("cookies", []) or []:
        if c.startswith(name + "="):
            return c.split("=", 1)[1]
    return None


def make_session(info):
    now = int(time.time())
    return jwt.encode({"sub": info["sub"], "email": info.get("email"), "name": info.get("name"),
                       "iat": now, "exp": now + SESSION_TTL}, SESSION_SECRET, algorithm="HS256")


def session_cookie(token, max_age):
    return f"{COOKIE}={token}; Max-Age={max_age}; HttpOnly; Secure; SameSite=Lax; Path=/"


def require_user(event):
    raw = get_cookie(event, COOKIE)
    if not raw:
        return None
    try:
        claims = jwt.decode(raw, SESSION_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if claims.get("iat", 0) < _min_iat():
        return None  # revoked by global kill-switch
    return claims


def _get_json(key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def _exists(key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except Exception:  # noqa: BLE001
        return False


# Global kill-switch: tokens issued before _config/session_policy.json's min_iat
# are rejected. Cached 60s since it's checked on every authenticated request.
_kill = {"t": 0.0, "min_iat": 0}


def _min_iat():
    now = time.time()
    if now - _kill["t"] < 60:
        return _kill["min_iat"]
    try:
        v = int(_get_json("_config/session_policy.json").get("min_iat", 0))
    except Exception:  # noqa: BLE001 — no policy file = nothing revoked
        v = 0
    _kill.update(t=now, min_iat=v)
    return v


def _email_verified(info):
    return info.get("email_verified") in (True, "true", "True")


def is_allowed(email):
    """Explicit-email allowlist read per sign-in from S3. Fails CLOSED."""
    if not email:
        return False
    email = email.lower()
    if OWNER_EMAIL and email == OWNER_EMAIL:
        return True
    try:
        cfg = _get_json(ALLOWLIST_KEY)
    except Exception:  # noqa: BLE001 — missing/unreadable list -> deny
        return False
    if email in {e.lower() for e in cfg.get("emails", [])}:
        return True
    domain = email.rsplit("@", 1)[-1]
    return domain in {d.lower().lstrip("@") for d in cfg.get("domains", [])}


def quota_ok(uid):
    """Best-effort daily job cap via an S3 counter."""
    day = time.strftime("%Y-%m-%d")
    key = f"{uid}/usage/{day}.json"
    try:
        cur = _get_json(key).get("count", 0)
    except Exception:  # noqa: BLE001
        cur = 0
    if cur >= DAILY_JOBS:
        return False
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps({"count": cur + 1}).encode(),
                  ContentType="application/json")
    return True


def list_history(uid):
    items = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=f"{uid}/"):
        for obj in page.get("Contents", []):
            rest = obj["Key"][len(uid) + 1:]
            if "/" in rest or not rest.endswith(".json"):
                continue  # skip jobs/ and usage/ subkeys; metadata is top-level json
            try:
                m = _get_json(obj["Key"])
            except Exception:  # noqa: BLE001
                continue
            items.append({k: m.get(k) for k in ("id", "created", "source", "url", "title", "voice", "size", "duration")})
    items.sort(key=lambda x: x.get("created") or 0, reverse=True)
    return items


# --------------------------------------------------------------------------- #
# private podcast feed
# --------------------------------------------------------------------------- #
# A podcast app can't sign in, so the feed URL carries a capability token:
# "{uid}.{hmac}". The hmac is derived from the session secret (no extra storage);
# rotating that secret rotates every feed URL.
def _feed_sig(uid):
    return hmac.new(SESSION_SECRET.encode(), f"feed-v1:{uid}".encode(), hashlib.sha256).hexdigest()[:32]


def feed_token(uid):
    return f"{uid}.{_feed_sig(uid)}"


def feed_uid(token):
    uid, _, sig = (token or "").rpartition(".")
    if uid and "/" not in uid and hmac.compare_digest(sig, _feed_sig(uid)):
        return uid
    return None


def _host(event):
    return event["requestContext"]["domainName"]


def feed_xml(base, token, items):
    eps = []
    for m in items:
        if not m.get("id"):
            continue
        title = m.get("title") or "Untitled"
        desc = m.get("url") or title
        eps.append(
            "<item>"
            f"<title>{escape(title)}</title>"
            f"<description>{escape(desc)}</description>"
            f'<guid isPermaLink="false">{escape(m["id"])}</guid>'
            f"<pubDate>{formatdate(m.get('created') or 0, usegmt=True)}</pubDate>"
            f'<enclosure url="{base}/feed/{token}/{escape(m["id"])}.mp3" length="{int(m.get("size") or 0)}" type="audio/mpeg"/>'
            f"<itunes:duration>{int(m.get('duration') or 0)}</itunes:duration>"
            "</item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">'
            "<channel><title>read2me</title>"
            f"<link>{base}/</link><description>Articles read aloud.</description>"
            "<language>en</language><itunes:block>Yes</itunes:block>"
            f'<itunes:image href="{base}/icons/icon-512.png"/>'
            + "".join(eps) + "</channel></rss>")


def handle_feed(event, method, seg):
    """Public, token-gated: /feed/{token}.xml and /feed/{token}/{id}.mp3"""
    if method not in ("GET", "HEAD"):
        return reply(404, {"detail": "not found"})
    base = f"https://{_host(event)}"
    if len(seg) == 2 and seg[1].endswith(".xml"):
        token = seg[1][:-4]
        uid = feed_uid(token)
        if not uid:
            return reply(404, {"detail": "not found"})
        items = list_history(uid)
        return {"statusCode": 200,
                "headers": {"content-type": "application/rss+xml; charset=utf-8",
                            "cache-control": "private, max-age=300"},
                "body": "" if method == "HEAD" else feed_xml(base, token, items)}
    if len(seg) == 3 and seg[2].endswith(".mp3"):
        uid = feed_uid(seg[1])
        key = f"{uid}/{seg[2][:-4]}.mp3"
        if not uid or "/" in seg[2] or not _exists(key):
            return reply(404, {"detail": "not found"})
        return redirect(s3.generate_presigned_url("get_object",
                        Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=21600))
    return reply(404, {"detail": "not found"})


# --------------------------------------------------------------------------- #
# handler
# --------------------------------------------------------------------------- #
def handler(event, context):
    method = event["requestContext"]["http"]["method"]
    seg = [s for s in event.get("rawPath", "/").split("/") if s]
    raw = event.get("body") or ""
    if event.get("isBase64Encoded") and raw:
        raw = base64.b64decode(raw).decode()
    data = json.loads(raw) if raw else {}

    # --- public ---
    if method == "GET" and (not seg or seg == ["index.html"]):
        return {"statusCode": 200, "headers": {"content-type": "text/html; charset=utf-8"},
                "body": INDEX_HTML}

    if method == "GET" and event.get("rawPath", "/") in STATIC:
        return dict(STATIC[event["rawPath"]])

    if seg and seg[0] == "feed" and len(seg) >= 2:
        return handle_feed(event, method, seg)

    if seg == ["health"]:
        return reply(200, {"ok": True})

    if method == "POST" and seg == ["auth", "verify"]:
        try:
            info = gidt.verify_oauth2_token(data.get("credential", ""), _greq, GOOGLE_CLIENT_ID)
        except ValueError:
            return reply(401, {"detail": "invalid token"})
        if not _email_verified(info) or not is_allowed(info.get("email", "")):
            return reply(403, {"detail": "access not enabled for this account"})
        token = make_session(info)
        return reply(200, {"sub": info["sub"], "email": info.get("email"),
                           "name": info.get("name"), "picture": info.get("picture")},
                     cookies=[session_cookie(token, SESSION_TTL)])

    if method == "POST" and seg == ["auth", "logout"]:
        return reply(200, {"ok": True}, cookies=[session_cookie("", 0)])

    # --- everything below requires a session ---
    user = require_user(event)
    if not user:
        return reply(401, {"detail": "not signed in"})
    uid = user["sub"]

    if method == "GET" and seg == ["auth", "me"]:
        return reply(200, {"sub": uid, "email": user.get("email"), "name": user.get("name")})

    if method == "GET" and seg == ["feed"]:
        return reply(200, {"url": f"https://{_host(event)}/feed/{feed_token(uid)}.xml"})

    if method == "POST" and seg == ["speak", "start"]:
        voice = (data.get("voice") or "af_heart").strip()
        text = (data.get("text") or "").strip()[:MAX_CHARS]
        url = (data.get("url") or "").strip()
        if not text and not url:
            return reply(400, {"detail": "provide either 'text' or 'url'"})
        if not quota_ok(uid):
            return reply(429, {"detail": f"daily limit reached ({DAILY_JOBS} jobs/day)"})
        jid = uuid.uuid4().hex
        msg = {"job_id": jid, "user_id": uid, "voice": voice}
        msg["url" if url else "text"] = url or text
        s3.put_object(Bucket=BUCKET, Key=f"{uid}/jobs/{jid}.json",
                      Body=json.dumps({"status": "queued", "percent": 0}).encode(),
                      ContentType="application/json")
        sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=json.dumps(msg))
        return reply(200, {"job_id": jid})

    if method == "GET" and len(seg) == 3 and seg[:2] == ["speak", "progress"]:
        try:
            return reply(200, _get_json(f"{uid}/jobs/{seg[2]}.json"))
        except Exception:  # noqa: BLE001
            return reply(404, {"detail": "unknown job"})

    if method == "GET" and seg == ["history"]:
        return reply(200, list_history(uid))

    if seg and seg[0] == "history" and len(seg) >= 2:
        jid = seg[1]
        if method == "GET" and len(seg) == 2:
            try:
                return reply(200, _get_json(f"{uid}/{jid}.json"))
            except Exception:  # noqa: BLE001
                return reply(404, {"detail": "not found"})
        if method == "GET" and len(seg) == 3 and seg[2] == "audio":
            key = f"{uid}/{jid}.mp3"
            if not _exists(key):
                return reply(404, {"detail": "audio not found"})
            return redirect(s3.generate_presigned_url("get_object",
                            Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=3600))
        if method == "DELETE" and len(seg) == 2:
            if not _exists(f"{uid}/{jid}.json"):
                return reply(404, {"detail": "not found"})
            for k in (f"{uid}/{jid}.mp3", f"{uid}/{jid}.json", f"{uid}/jobs/{jid}.json"):
                try:
                    s3.delete_object(Bucket=BUCKET, Key=k)
                except Exception:  # noqa: BLE001
                    pass
            return reply(200, {"deleted": jid})

    return reply(404, {"detail": "not found"})
