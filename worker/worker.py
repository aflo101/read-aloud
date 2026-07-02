"""read-aloud cloud worker — runs on the Mac Mini.

Long-polls the SQS queue, synthesizes speech with Kokoro, and writes results to S3.
Outbound-only: no inbound ports. Auth/identity already happened at the API edge;
each job message carries a trusted user_id.

Deploy: managed by the ai.readaloud.deploy launchd timer, which pulls this repo
and restarts the worker when worker.py/tts.py change. Edit here + push, not on the Mini.

S3 layout (bucket = $RA_DATA_BUCKET):
    {user_id}/{job_id}.mp3        audio
    {user_id}/{job_id}.json       metadata (title, date, voice, size, duration)
    {user_id}/jobs/{job_id}.json  live progress {status, percent, error?}
"""
import ipaddress
import json
import logging
import os
import socket
import time
from urllib.parse import urljoin, urlparse

import boto3
import requests
import trafilatura

import tts

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_CHARS = 20000

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class _DropPhonemizerNoise(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "words count mismatch" not in record.getMessage()


for _h in logging.getLogger().handlers:
    _h.addFilter(_DropPhonemizerNoise())
log = logging.getLogger("worker")


def _load_env(path: str) -> None:
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)


_load_env(os.path.join(HERE, "aws.env"))
QUEUE_URL = os.environ["RA_QUEUE_URL"]
BUCKET = os.environ["RA_DATA_BUCKET"]
sqs = boto3.client("sqs")
s3 = boto3.client("s3")


def _put_json(key: str, obj: dict) -> None:
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(obj).encode(),
                  ContentType="application/json")


def _title_from_text(text: str) -> str:
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return first[:80] or "Untitled"


def _assert_public_url(url: str) -> None:
    """Block SSRF: only http(s) to hosts that resolve to public IPs. The worker
    sits on the home LAN, so internal/loopback fetches would be dangerous.
    Logs the specific reason but raises a generic error (don't leak internals)."""
    def block(reason: str):
        log.warning("blocked url %r: %s", url, reason)
        raise RuntimeError("URL not allowed")

    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        block(f"scheme {p.scheme!r}")
    if not p.hostname:
        block("no host")
    port = p.port or (443 if p.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(p.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        block(f"cannot resolve ({e})")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            block(f"non-public address {ip}")


def _safe_fetch(url: str, max_redirects: int = 5) -> str:
    """Fetch a URL, validating EVERY hop is public (redirects can't escape to LAN)."""
    for _ in range(max_redirects + 1):
        _assert_public_url(url)
        r = requests.get(url, timeout=20, allow_redirects=False,
                         headers={"User-Agent": "read-aloud/1.0"})
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location")
            if not loc:
                return r.text
            url = urljoin(url, loc)
            continue
        return r.text
    raise RuntimeError("too many redirects")


def _extract_article(url: str) -> tuple[str, str | None]:
    html = _safe_fetch(url)
    text = trafilatura.extract(html, include_comments=False, include_tables=False)
    if not text:
        raise RuntimeError("could not extract readable text from url")
    title = None
    try:
        from trafilatura.metadata import extract_metadata
        md = extract_metadata(html)
        if md and md.title:
            title = md.title.strip()
    except Exception:  # noqa: BLE001
        pass
    return text, title


def _resolve(job: dict) -> tuple[str, str, str, str | None]:
    if job.get("url"):
        url = job["url"].strip()
        text, title = _extract_article(url)
        return text[:MAX_CHARS], (title or url), "url", url
    text = (job.get("text") or "").strip()
    if not text:
        raise RuntimeError("job has neither text nor url")
    return text[:MAX_CHARS], _title_from_text(text), "text", None


def handle(job: dict) -> None:
    uid, jid, voice = job["user_id"], job["job_id"], job.get("voice", "af_heart")
    pkey = f"{uid}/jobs/{jid}.json"
    try:
        text, title, source, url = _resolve(job)
        _put_json(pkey, {"status": "running", "percent": 0})
        log.info("job %s: synthesizing %d chars (%s)", jid[:8], len(text), source)
        last = [0]

        def on_progress(p):
            if p - last[0] >= 5:  # throttle S3 writes to every ~5%
                last[0] = p
                _put_json(pkey, {"status": "running", "percent": p})

        audio, duration = tts.synthesize(text, voice, on_progress=on_progress)
        s3.put_object(Bucket=BUCKET, Key=f"{uid}/{jid}.mp3", Body=audio, ContentType="audio/mpeg")
        _put_json(f"{uid}/{jid}.json", {
            "id": jid, "user_id": uid, "created": time.time(), "source": source,
            "title": title, "url": url, "voice": voice, "size": len(audio), "duration": duration,
        })
        _put_json(pkey, {"status": "done", "percent": 100})
        log.info("job %s: done -> s3 (%d bytes, %.1fs)", jid[:8], len(audio), duration)
    except Exception as e:  # noqa: BLE001
        log.error("job %s: failed: %s", jid[:8], e)
        try:
            _put_json(pkey, {"status": "error", "percent": 0, "error": str(e)})
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    log.info("worker started; polling %s", QUEUE_URL)
    while True:
        resp = sqs.receive_message(QueueUrl=QUEUE_URL, MaxNumberOfMessages=1,
                                   WaitTimeSeconds=20, VisibilityTimeout=900)
        for msg in resp.get("Messages", []):
            try:
                handle(json.loads(msg["Body"]))
            except Exception as e:  # noqa: BLE001
                log.error("bad message: %s", e)
            finally:
                sqs.delete_message(QueueUrl=QUEUE_URL, ReceiptHandle=msg["ReceiptHandle"])


if __name__ == "__main__":
    main()
