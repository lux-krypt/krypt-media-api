# KRYPT MEDIA DOWNLOADER API

Standalone Python + FastAPI service that extracts and downloads
public media from YouTube, TikTok, Instagram, Facebook, X,
Pinterest, Reddit, Snapchat, Vimeo and Dailymotion — powered by
[yt-dlp](https://github.com/yt-dlp/yt-dlp), with FFmpeg for
merging and audio conversion.

This is the API only. The website (KRYPT MEDIA DOWNLOADER) lives
in a separate project and connects to this API through its Vercel
proxy — see [How the website connects](#how-the-website-connects)
(task 2). The API never serves the website itself.

Deployed on **Render** (native Python environment, free tier).
Docker is supported for local development — see
[Run with Docker](#run-with-docker).

## Endpoints

All endpoints are under `/api` except `/ping`. Every non-health
endpoint requires a valid API key in the `X-KRYPT-Api-Key`
header (see [Security](#security)); missing or wrong key → `401`.

| Method | Path | Auth | Description |
| ------ | ---- | ---- | ----------- |
| GET | `/ping` | open | Minimal liveness probe → `{"status": "ok"}`. Render's health check and the self-ping task hit this. No yt-dlp/disk work. |
| GET | `/api/health` | open | Engine status: yt-dlp + FFmpeg versions, uptime, free disk, active downloads, job counts, `authEnabled`. Metadata only. |
| GET | `/api/health/live` | open | `{"live": true}` while the process responds. |
| GET | `/api/health/ready` | open | `{"ready": true, "checks": {...}}` only when the worker can serve (yt-dlp, FFmpeg, writable temp dir, enough free disk); otherwise 503. Docker HEALTHCHECK uses this. |
| GET | `/api/platforms` | key | Platform registry with verified availability. |
| POST | `/api/extract` | key | `{"url"}` → structured media info (title, formats, qualities) without downloading. |
| GET | `/api/download` | key | `?url=&formatId=&title=&mode=download\|preview` — streams the chosen format synchronously (best MP4, a quality id, or `audio` → MP3). |
| POST | `/api/jobs` | key | `{"url", "formatId?", "title?"}` → `202 {"jobId", "status": "queued"}`. |
| GET | `/api/jobs/{id}` | key | Job status + progress (0–100). |
| GET | `/api/jobs/{id}/download` | key | Streams the finished job's file once, then deletes it (a later status check answers 404). |

Errors are JSON: `{"error": {"code": "...", "message": "..."}}`
with honest codes (`UNSUPPORTED_PLATFORM`, `INVALID_URL`,
`PLATFORM_UNAVAILABLE`, `RATE_LIMITED`, `DISK_FULL`,
`DOWNLOAD_TIMEOUT`, `JOB_NOT_FOUND`, `BODY_TOO_LARGE`, …).
Failures never return fabricated results.

## API documentation UI

Open the API root in a browser — `https://krypt-media-api.onrender.com/`
— for the built-in documentation and testing interface: live API
status, authentication instructions, every endpoint with parameters
and real request/response examples, an interactive tester (paste your
API key; it is stored on the device only if you tick "Remember on
this device"), copyable curl / Python / JavaScript examples, the full
error reference, and the usage limits. The page is a single
self-contained file (`static/index.html`, no external assets) served
by `GET /`.

## Quick start (local)

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then set KRYPT_API_KEY (see below)
.venv/bin/uvicorn krypt.app:app --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/ping
# {"status": "ok"}
curl http://127.0.0.1:8000/api/platforms -H "X-KRYPT-Api-Key: <key>"
```

The app refuses to start without `KRYPT_API_KEY` (fail-closed) —
see [API key](#api-key).

## Configuration

All settings are environment variables with production-safe
defaults (see `.env.example` and `krypt/config.py`):

| Variable | Default | Notes |
| -------- | ------- | ----- |
| `KRYPT_API_KEY` | — (required) | Shared secret, min 32 chars. See below. |
| `RENDER_EXTERNAL_URL` | — (empty) | Public URL of this service. Render sets it automatically; self-ping only runs when it is set. |
| `KRYPT_SELF_PING_INTERVAL_S` | `840` (14 min) | Self-ping interval in seconds. |
| `KRYPT_ENV` | `production` | `development` also allows local origins through CORS. |
| `CORS_ORIGINS` | — (empty) | Comma-separated exact origins. Empty = same-origin only. |
| `KRYPT_MAX_DOWNLOAD_MB` | `400` | Download size cap (MB). |
| `KRYPT_EXTRACT_TIMEOUT_S` | `30` | Extraction timeout (s). |
| `KRYPT_DOWNLOAD_TIMEOUT_S` | `600` | Download timeout (s). |
| `KRYPT_MAX_CONCURRENT_DOWNLOADS` | `2` | Simultaneous downloads (sync + jobs); further attempts get 429. |
| `KRYPT_MAX_CONCURRENT_EXTRACTS` | `4` | Simultaneous extractions. |
| `KRYPT_RATE_LIMIT_EXTRACT_PER_MIN` | `20` | Per IP, per minute. |
| `KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN` | `5` | Per IP, per minute. |
| `KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN` | `180` | Per IP, per minute. |
| `KRYPT_TEMP_TTL_SECONDS` | `900` | Temp-file lifetime (s). Must stay above 600. |
| `KRYPT_JOB_TTL_SECONDS` | `1800` | Job lifetime (s). |
| `KRYPT_MIN_FREE_MB` | `1024` | Min free temp-disk space (MB) or downloads answer 507. |

### API key

Generate your own — never reuse a test or example value, never
share it, never commit it:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set the **same** value in two places: this API's environment
(Render dashboard, or `.env` locally) and the Vercel project
settings, where the website's proxy holds it. The backend
refuses to start without a key of at least 32 characters.

**Rotation:** generate a new key, set it in both places, restart
this service. The old key stops working on restart; in-flight
jobs are unaffected (the key only gates access, it is not tied
to a job). The proxy reads its key per request, so it needs no
redeploy.

## Deploy on Render

`render.yaml` (Render Blueprint) is the deployment definition:

1. In the Render dashboard: **New + → Blueprint**, point it at
   `https://github.com/lux-krypt/krypt-media-api` (or create the
   web service manually with the same build/start commands and
   env vars).
2. Render prompts for `KRYPT_API_KEY` during the initial
   Blueprint creation (it is declared `sync: false`). Paste the
   generated key. (`sync: false` vars are only prompted at
   initial creation — later changes go in the dashboard's
   Environment tab.)
3. Render builds (`pip install -r requirements.txt`) and starts
   the service (`uvicorn krypt.app:app --host 0.0.0.0 --port $PORT`),
   then gates traffic on the health check (`GET /ping` → 200).
4. Confirm it is live:
   ```bash
   curl https://krypt-media-api.onrender.com/ping
   # {"status": "ok"}
   curl https://krypt-media-api.onrender.com/api/platforms \
     -H "X-KRYPT-Api-Key: <key>"        # -> 200
   curl https://krypt-media-api.onrender.com/api/platforms
   # -> 401
   ```
5. `RENDER_EXTERNAL_URL` is set automatically by Render to the
   service's public URL — no action needed. (If it is ever
   empty, self-ping stays disabled and the service will sleep
   after 15 idle minutes; see [Self-ping](#self-ping).)
6. Set the same `KRYPT_API_KEY` in the Vercel project settings
   for the website's proxy (task 2).

Python version: pinned to **3.12.0** via `PYTHON_VERSION` in
`render.yaml` and the `.python-version` file. (Note: `runtime.txt`
is a Heroku format — Render does not use it.)

### Render free-tier notes

Verified against Render's docs (5 Dec 2026):

- **Plan:** `plan: free` is written explicitly in `render.yaml`
  — omitting it defaults to a paid plan.
- **Compute:** 0.1 CPU, 512 MB RAM, single instance. Downloads
  stream to disk (not RAM), so the 400 MB cap is about disk,
  not memory — but keep the concurrency caps low (defaults: 2
  downloads, 4 extractions). If the service is slow or restarts,
  lower `KRYPT_MAX_CONCURRENT_DOWNLOADS` to 1.
- **Ephemeral filesystem:** local files are lost on every
  redeploy, restart, or spin-down; free services cannot attach a
  persistent disk. That is fine here — downloads are temp files
  served once and deleted — but Render does not document the
  ephemeral disk's size. If downloads answer 507 on Render even
  though the disk looks fine, lower `KRYPT_MIN_FREE_MB` (e.g.
  100) in the dashboard. The default (1024 MB free required)
  stays in the code.
- **Sleep:** the service spins down after 15 minutes without
  inbound traffic and takes about a minute to wake. The
  self-ping task keeps it warm (see below). One always-awake
  service uses ~744 of the 750 free instance hours per month —
  it just fits.
- **Timeouts:** HTTP responses may take up to 100 minutes on
  Render, so long downloads are not cut off by the platform.
  On deploy/restart Render sends SIGTERM, then SIGKILL after
  the shutdown delay (default 30 s) — a download in flight
  during a deploy can be killed.
- **Service-initiated traffic:** Render may suspend a free web
  service that initiates an uncommonly high volume of traffic
  over the public internet (e.g. invoking external APIs,
  transferring data to/from external storage). A media
  downloader that fetches from YouTube/TikTok/etc. is exactly
  service-initiated outbound traffic — if the service is
  suspended for this, the remedy is a paid plan. Keep the rate
  limits and concurrency caps in place; they bound the volume.
- **Bandwidth:** free services count against the workspace's
  monthly included bandwidth (Render does not publish the free
  number in the docs pages checked).

## Self-ping

On Render's free tier the service sleeps after 15 idle minutes.
A background asyncio task, started in the FastAPI lifespan,
keeps it warm by pinging its own `/ping` endpoint every 14
minutes (the Python equivalent of the reference snippet):

```js
if (process.env.RENDER_EXTERNAL_URL) {
    console.log("🔄 Auto-ping enabled for Render");
    setInterval(() => {
        axios.get(process.env.RENDER_EXTERNAL_URL + '/ping')
            .then(() => console.log("✅ Ping successful"))
            .catch(() => console.log("⚠️ Ping failed"));
    }, 14 * 60 * 1000);
}
```

- Only runs when `RENDER_EXTERNAL_URL` is set (Render sets it
  automatically); otherwise it logs "Self-ping disabled" and no
  task is created.
- Interval is `KRYPT_SELF_PING_INTERVAL_S` (default 840 s).
  The first ping happens after one full interval.
- Each attempt uses a 10 s timeout; a failure is logged
  ("⚠️ Ping failed") and swallowed — it can never crash the app.
- The task never blocks startup and is cancelled cleanly on
  shutdown.
- This is a community workaround, not a Render-endorsed feature:
  Render's docs list upgrading to a paid plan as the supported
  way to stay awake.

## How the website connects

Task 2 (separate): the KRYPT MEDIA DOWNLOADER website (Vercel)
connects to this API through its Vercel proxy function
(`api/proxy.py` in the website project). The browser calls
`/api/*` on the website's own origin; the proxy injects the
`X-KRYPT-Api-Key` header server-side and forwards the request
to this service's `RENDER_EXTERNAL_URL`. The browser never sees
the key, and this API never needs to allow the website's origin
in CORS for that path (same-origin for the browser). Direct
browser-to-API calls are not the intended path — they would
answer 401, because the browser holds no key.

## Security

- **API key (the only gate):** every non-health endpoint
  requires `X-KRYPT-Api-Key`, compared in constant time.
  Missing/invalid → 401 with a generic error. The app refuses
  to start without a key ≥ 32 chars (fail-closed, no dev
  bypass). The key lives only in server-side environments
  (Render dashboard, Vercel dashboard) — never in frontend JS.
- **CORS is not authentication:** `CORS_ORIGINS` is an
  exact-origin allowlist (same-origin only by default). It is a
  browser convenience; it cannot stop direct calls (curl,
  scripts, other servers). The key does that.
- **Rate limits** (per IP, per minute): extract 20, download 5,
  job status 180. Unauthenticated requests consume budget, and
  `X-Forwarded-For` is trusted only when the request carries a
  valid key (the key authenticates the proxy) — spoofing a
  fresh forwarded IP cannot buy a fresh bucket.
- **Request-size limits:** POST `/api/*` bodies over 64 KiB →
  413 (streamed bodies counted too); URL cap 2048 chars;
  format ids whitelisted; titles capped at 120 chars.
- **SSRF protection:** every URL is validated against the
  platform registry before any fetch; only the initial host is
  allowlisted.
- **Resource limits:** download size cap, concurrency caps,
  per-request timeouts, disk guard (507 when free space is low),
  100-job store cap, temp-file janitor (60 s sweep).
- **Cleanup:** temp files are deleted after serving, on job
  expiry, and by the janitor; a job's file is served exactly
  once. Error responses never leak tracebacks, paths, or the key.
- **No logins, no cookies, no DRM bypass:** only public content
  is ever fetched.

## Run with Docker

Render native is the primary path; Docker is for local use:

```bash
docker build -t krypt-media-api .
docker run -p 8000:8000 --env-file .env krypt-media-api
```

The image is `python:3.12-slim` + system FFmpeg, runs as the
non-root `krypt` user, and health-checks
`/api/health/ready`. It never bakes the key in (`.env` is
docker-ignored).

## Tests

```bash
# Unit + auth (no network):
.venv/bin/python -m pytest tests/test_unit.py tests/test_auth.py tests/test_ping.py -q
# Live (real platform access; slow, ~6 min):
RUN_LIVE_TESTS=1 KRYPT_MIN_FREE_MB=100 \
  .venv/bin/python -m pytest tests/test_live.py -q
```

`tests/conftest.py` sets an obviously fake test key before any
`krypt.*` import (the backend refuses to start without one).
Production keys must be generated, never copied from tests.

## Project layout

```
krypt-media-api/
├── krypt/                 # FastAPI app (the API)
│   ├── app.py             # routes, auth, rate limits, lifespan
│   ├── config.py          # env-var config (incl. self-ping)
│   ├── selfping.py        # Render self-ping background task
│   ├── downloader.py      # yt-dlp download engine
│   ├── extractor.py       # yt-dlp extraction + normalisation
│   ├── platforms.py       # platform registry
│   ├── jobs.py            # in-memory job store
│   └── tempstore.py       # temp-dir registry + janitor
├── tests/                 # unit (41), auth (12), ping (10), live (11)
├── render.yaml            # Render Blueprint (native Python, free)
├── .python-version        # Python 3.12.0
├── requirements.txt       # pinned: fastapi 0.115.6, yt-dlp-ejs 0.8.0
├── Dockerfile             # local / Docker use
└── .env.example           # all env vars
```
