# read-aloud

Self-hosted **text/URL → speech** web app. Multi-tenant, Google sign-in, per-user
history. A hybrid design that keeps the cloud footprint tiny by running the actual
speech synthesis on a machine you already own.

- **Control plane:** AWS (API Gateway + Lambda + SQS + S3) — serves the app, handles
  auth, and queues jobs. Runs in the free/near-free tier.
- **Compute plane:** a home server running [Kokoro](https://github.com/hexgrad/kokoro)
  TTS, pulling jobs outbound from the queue. No inbound ports opened at home.

Paste text or a URL, pick a voice, and get an MP3 you can play or download. Audio is
stored in S3, so previously generated clips keep playing even if the home server is
offline.

---

## Architecture

```
Browser ── Google sign-in (GSI) ──> Google ID token
   │  same-origin cookies (frontend + API both served by API Gateway)
   ▼
API Gateway (HTTP API)  ──>  Lambda (API + frontend)
   • serves frontend (GET /) + API        • verify Google token + allowlist -> mint session cookie
                                          • POST /speak/start -> enqueue to SQS
                                          • GET history/progress/audio -> read S3 (audio via presigned URL)
   ▼
SQS jobs queue (SSE) ──outbound pull──> home worker (launchd/systemd service)
                                          • Kokoro TTS -> MP3
                                          • writes MP3 + metadata + progress to S3
   ▼
S3 data bucket (private)  ← the "database" (no DB); Lambda reads, worker writes
```

**Key property:** no inbound ports at home — the worker only makes outbound calls to
AWS. Old audio keeps playing (served from S3) even if the home server or its internet
is down.

### S3 layout (data bucket)
```
{uid}/{id}.mp3            audio
{uid}/{id}.json           metadata (title, date, voice, size, duration)
{uid}/jobs/{id}.json      live progress {status, percent}
{uid}/usage/{day}.json    daily job counter (quota)
_config/allowlist.json    who may sign in
_config/session_policy.json   {"min_iat": N}  session kill-switch
```
`{uid}` = the Google `sub` claim. Every S3 key and query is scoped by `uid`;
cross-user access returns 404.

---

## Auth & security model

- **Sign-in:** raw Google OIDC (GSI button) → Lambda `/auth/verify` verifies the ID
  token (signature, `aud`, `iss`, `exp`, `email_verified`).
- **Allowlist:** must be `email_verified` **and** listed in `_config/allowlist.json`,
  else `403` (fail-closed). Read on each sign-in.
- **Session:** a first-party HS256 JWT in an httpOnly / Secure / SameSite=Lax cookie,
  24h lifetime. Signing secret lives in SSM Parameter Store (never in code/env).
- **Kill-switch:** tokens with `iat < min_iat` (from `_config/session_policy.json`) are
  rejected (checked per request, short cache). Set `min_iat = now` to sign everyone out.
- **SSRF guard (worker):** only fetches http(s) URLs whose every redirect hop resolves
  to a **public** IP (blocks loopback/LAN/link-local).
- **Quota:** configurable jobs/user/day (best-effort S3 counter).

---

## Repo layout

```
cloud/lambda_function.py   the Lambda (API + frontend serving)
cloud/index.html           the frontend (bundled into the Lambda zip)
cloud/sw.js, manifest.webmanifest, icons/   PWA shell (Home Screen install + offline shell)
cloud/build.sh             builds function.zip with Linux wheels
cloud/requirements.txt     Lambda deps (boto3 comes from the runtime)
worker/worker.py           the SQS -> Kokoro -> S3 worker
worker/tts.py              shared Kokoro synthesis
worker/ai.readaloud.worker.plist   launchd unit for the worker (macOS)
config/allowlist.example.json      sample allowlist (copy to your own, not committed)
config/session_policy.json         kill-switch template
```

---

## Deploy

### Cloud (Lambda) — CI/CD
Pushes to `main` that touch `cloud/**` are built and deployed automatically by GitHub
Actions (`.github/workflows/deploy-lambda.yml`) using GitHub OIDC → a scoped AWS IAM
role (no long-lived AWS keys stored in the repo).

Manual build/deploy, if needed:
```
cd cloud && ./build.sh
aws lambda update-function-code --function-name read-aloud-api --zip-file fileb://function.zip
```

### Worker (home server)
Copy `worker/worker.py` and `worker/tts.py` to the server, install Kokoro deps, set the
worker's env (AWS creds scoped to `s3:PutObject` + SQS receive/delete, queue URL, data
bucket), and run it as a service (launchd on macOS, systemd on Linux). Restart the
service to pick up new code.

### Config
```
# allowlist (who can sign in) — copy the example, fill in real emails, upload:
aws s3 cp config/allowlist.json s3://<data-bucket>/_config/allowlist.json --content-type application/json

# sign everyone out (revoke all sessions):
printf '{"min_iat":%s}' $(date +%s) | \
  aws s3 cp - s3://<data-bucket>/_config/session_policy.json --content-type application/json
```

---

## Configuration (AWS-side)

**Lambda env vars:** `GOOGLE_CLIENT_ID`, `RA_QUEUE_URL`, `RA_DATA_BUCKET`,
`RA_OWNER_EMAIL` (break-glass owner), optional `RA_DAILY_JOBS` (default 50),
`RA_SECRET_PARAM` (SSM path of the session secret, default `/read-aloud/session-secret`).

**Google OAuth:** a Web OAuth client (consent screen configured), with your app's origin
in **Authorized JavaScript origins**. Origins are managed in the Google Cloud console —
there is no API/gcloud/Terraform path for them.

**Voices:** af_heart (default), af_bella, af_nicole, am_michael, am_adam, bf_emma,
bm_george.

---

## License

Personal project — no license granted. Code is public for reference/portfolio purposes.
