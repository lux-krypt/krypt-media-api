"""KRYPT MEDIA DOWNLOADER API — standalone FastAPI service.

Deployed on Render (see README.md and render.yaml): the native
Python environment runs `uvicorn krypt.app:app --host 0.0.0.0
--port $PORT`, with /ping as the health-check path. The website
connects to this API through its Vercel proxy (task 2), which
injects the API key server-side — the browser never calls this
service directly.

  GET  /ping                  — minimal liveness probe (open, no
                                 auth); Render's health check and
                                 the self-ping task hit this
  GET  /                        — API documentation + testing
                                 interface (static/index.html); the
                                 root serves the docs UI, not JSON
  GET  /api/health            — engine status, uptime, disk, jobs
  GET  /api/health/live       — 200 while the process responds
  GET  /api/health/ready      — 200 only when the worker can serve
                                 (yt-dlp, ffmpeg, writable temp dir,
                                 enough free disk); Docker HEALTHCHECK
  GET  /api/platforms         — platform registry with verified status
  POST /api/extract           — {url} -> structured media info (no download)
  GET  /api/download          — ?url=&formatId=&title=&mode=download|preview
                                 streams the chosen format synchronously;
                                 temp file deleted after the response
  POST /api/jobs              — {url, formatId?, title?} -> queued job
  GET  /api/jobs/{id}         — job status + progress
  GET  /api/jobs/{id}/download — streams the finished job's file once

All limits come from krypt/config.py (environment variables).
Cross-origin access is governed by CORS_ORIGINS — same-origin
only by default. Every non-health endpoint requires a valid
API key (header X-KRYPT-Api-Key, constant-time compared with
KRYPT_API_KEY); the key is held server-side only — by the
website's Vercel proxy, which injects it, and by this backend —
and the browser never sees it. The app refuses to start without
a key (fail-closed). Health and /ping stay open (metadata only).
CORS is a browser convenience only, NOT a security boundary —
it cannot stop direct calls (curl, scripts, other servers).
Abuse is bounded by the API key, the rate limits,
request-size limits, size/timeout limits and the
concurrent-download cap (see README.md "Security").

Render free tier: the service spins down after ~15 minutes
without inbound traffic. A background self-ping task (see
krypt/selfping.py) hits /ping every 14 minutes while
RENDER_EXTERNAL_URL is set, so the service stays warm.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import __version__, config, jobs
from .downloader import MAX_BYTES, cleanup_file, download_media

# Make the app's own INFO logs visible. Uvicorn's logging config
# leaves the root logger without a handler, so INFO from our
# modules — including the self-ping "Auto-ping enabled" line —
# would otherwise be swallowed and never reach Render's logs.
# basicConfig is a no-op when a handler already exists (e.g.
# under pytest), so this is safe in tests.
logging.basicConfig(level=logging.INFO)

# Fail-closed startup: refuse to serve anything unless a
# long-enough API key is configured (raises RuntimeError at
# import, so uvicorn exits before binding). No open/dev bypass.
config.require_api_key()
from .extractor import (
    ExtractionError,
    extract_info,
    ffmpeg_info,
    ffmpeg_path,
    normalise,
)
from .platforms import PLATFORMS, detect_platform, public_platforms
from .selfping import start_self_ping
from .tempstore import (
    purge_temp_dirs,
    temp_dir_writable,
    temp_free_mb,
    unregister_temp_dir,
)

STARTED_AT = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown: start the Render self-ping background
    task (only when RENDER_EXTERNAL_URL is set — see
    krypt/selfping.py) and cancel it cleanly on shutdown. The
    task never blocks startup and a failed ping never raises."""
    task, stop = start_self_ping()
    try:
        yield
    finally:
        if task is not None and stop is not None:
            stop.set()
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()


app = FastAPI(title="KRYPT MEDIA DOWNLOADER API", version=__version__,
              lifespan=lifespan)

# ---------------------------------------------------------------------------
# Body-size limit — pure ASGI middleware, registered BEFORE CORS so
# the 413 response still passes through the CORS layer. Counts
# streamed bytes, so chunked bodies without a Content-Length are
# bounded too. POST /api/* bodies are tiny JSON ({url, formatId,
# title}); anything over 64 KiB is abuse, not a real request.
# ---------------------------------------------------------------------------
MAX_BODY_BYTES = 64 * 1024


class _BodySizeLimitMiddleware:
    def __init__(self, app, max_bytes: int = MAX_BODY_BYTES):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") != "POST"
                or not str(scope.get("path", "")).startswith("/api/")):
            await self.app(scope, receive, send)
            return
        total = 0
        too_big = False

        async def limited_receive():
            nonlocal total, too_big
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_bytes:
                    too_big = True
                    # Hand the app an empty, finished body so it
                    # stops reading; its response is replaced below.
                    return {"type": "http.request", "body": b"",
                            "more_body": False}
            return message

        async def limited_send(message):
            nonlocal too_big
            if too_big and message["type"] == "http.response.start":
                await send({"type": "http.response.start", "status": 413,
                            "headers": [[b"content-type",
                                         b"application/json"]]})
                await send({"type": "http.response.body",
                            "body": b'{"error": {"code": "BODY_TOO_LARGE", '
                                    b'"message": "Request body too large '
                                    b'(max 64 KB)."}}'})
                return
            if too_big:
                return  # swallow the app's own response body
            await send(message)

        await self.app(scope, limited_receive, limited_send)


app.add_middleware(_BodySizeLimitMiddleware)

# ---------------------------------------------------------------------------
# CORS — allowlist from env. Same-origin only by default; in
# development the local origins are also allowed. CORS is a
# browser convenience, NOT authentication: it cannot stop direct
# API calls. See README.md "Security".
# ---------------------------------------------------------------------------
_cors_origins = list(config.CORS_ORIGINS)
if config.KRYPT_ENV == "development":
    for local in ("http://127.0.0.1:8000", "http://localhost:8000"):
        if local not in _cors_origins:
            _cors_origins.append(local)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

# ---------------------------------------------------------------------------
# Concurrency + rate limiting (in-memory; a fairness guard, not a
# security boundary — it resets per process and is per-instance in
# multi-replica deployments).
# ---------------------------------------------------------------------------
# One shared download slot counter covers BOTH the synchronous
# endpoint and job downloads (see _acquire_slot/_release_slot).
# Extractions get their own bound so unbounded concurrent
# extraction cannot exhaust threads/CPU.
_extract_semaphore = asyncio.Semaphore(config.KRYPT_MAX_CONCURRENT_EXTRACTS)
_active_downloads = 0
_active_lock = threading.Lock()
_rate: dict[str, list[float]] = {}
_background_tasks: set[asyncio.Task] = set()


def _janitor() -> None:
    """Delete orphaned temp dirs and expired jobs. Runs forever in
    a daemon thread; only touches our own krypt-dl-* dirs and the
    in-memory job store."""
    while True:
        time.sleep(60)
        try:
            purge_temp_dirs(config.KRYPT_TEMP_TTL_SECONDS)
        except Exception:
            pass
        try:
            jobs.purge_expired_jobs(config.KRYPT_JOB_TTL_SECONDS)
        except Exception:
            pass
        try:
            _prune_rate_buckets()
        except Exception:
            pass


threading.Thread(target=_janitor, daemon=True, name="krypt-janitor").start()


def _prune_rate_buckets() -> None:
    """Drop rate-limit buckets with no hits in the last minute, so
    the in-memory table cannot grow without bound from one-off
    client IPs."""
    now = time.time()
    stale = [b for b, hits in _rate.items()
             if not hits or now - hits[-1] > 60]
    for b in stale:
        _rate.pop(b, None)


# ---------------------------------------------------------------------------
# API-key authentication. Every non-health endpoint requires a
# valid key in the X-KRYPT-Api-Key header, compared in constant
# time against KRYPT_API_KEY. Missing or wrong -> 401 with a
# generic error (never a hint about which part failed, never
# the key). The key is held server-side only — the website's
# Vercel proxy injects it; the browser never sees it. Rate limiting runs
# BEFORE this check in the handlers, so unauthenticated
# requests still consume rate-limit budget (brute force is
# bounded); _client_ip below keys those buckets on the peer IP
# unless the request carries a valid key.
# ---------------------------------------------------------------------------
API_KEY_HEADER = "X-KRYPT-Api-Key"


def _valid_api_key(request: Request) -> bool:
    """True only when the request carries the configured key.
    Constant-time compare; the key is never logged or returned."""
    provided = request.headers.get(API_KEY_HEADER)
    if not provided:
        return False
    return secrets.compare_digest(provided, config.KRYPT_API_KEY)


def _require_api_key(request: Request) -> None:
    if not _valid_api_key(request):
        raise HTTPException(
            status_code=401,
            detail={"code": "UNAUTHORIZED",
                    "message": "A valid API key is required."},
        )


def _client_ip(request: Request) -> str:
    """The client IP for rate limiting. X-Forwarded-For is trusted
    ONLY when the request carries a valid API key — the key
    authenticates the proxy, so the client IP it forwarded is
    trustworthy. Without a valid key the header is ignored
    entirely and the direct peer IP is used, so spoofing a fresh
    X-Forwarded-For per request cannot buy a fresh bucket.
    (KRYPT_TRUSTED_PROXIES was removed 5 Dec 2026; the key
    replaces it — a proxy's egress IPs, e.g. Vercel's, are
    dynamic and cannot be allowlisted reliably.)"""
    peer = request.client.host if request.client else "unknown"
    if not _valid_api_key(request):
        return peer
    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return peer
    first = forwarded.split(",")[0].strip()
    try:
        return str(ipaddress.ip_address(first))
    except ValueError:
        return peer


def _check_rate(request: Request, key: str, limit: int) -> None:
    ip = _client_ip(request)
    bucket = f"{key}:{ip}"
    now = time.time()
    hits = [t for t in _rate.get(bucket, []) if now - t < 60]
    if len(hits) >= limit:
        raise HTTPException(
            status_code=429,
            detail={"code": "RATE_LIMITED",
                    "message": "Too many requests. Wait a minute and try again."},
            headers={"Retry-After": "60"},
        )
    hits.append(now)
    _rate[bucket] = hits


def _check_disk_space() -> None:
    """507 when the temp filesystem is too full to start a download."""
    if temp_free_mb() < config.KRYPT_MIN_FREE_MB:
        raise HTTPException(
            status_code=507,
            detail={"code": "DISK_FULL",
                    "message": "The server is out of temporary disk space. "
                               "Try again later."},
        )


def _acquire_slot() -> bool:
    """Non-blocking take of a download slot. False when all
    KRYPT_MAX_CONCURRENT_DOWNLOADS slots are busy."""
    global _active_downloads
    with _active_lock:
        if _active_downloads >= config.KRYPT_MAX_CONCURRENT_DOWNLOADS:
            return False
        _active_downloads += 1
        return True


def _release_slot() -> None:
    global _active_downloads
    with _active_lock:
        _active_downloads = max(0, _active_downloads - 1)


def _busy_response() -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": {"code": "SERVER_BUSY",
                           "message": "All download slots are busy. "
                                      "Try again shortly."}},
        headers={"Retry-After": "30"},
    )


class ExtractRequest(BaseModel):
    url: str


class JobRequest(BaseModel):
    url: str
    formatId: str = "best"
    title: str = ""


# Input caps. A format id reaches yt-dlp's format selector, so it
# is whitelisted: yt-dlp format ids are alphanumerics, dash,
# underscore and plus (e.g. "137", "hls-akfire_interconnect_quic-2644",
# "137+140"); "best" and "audio" are the special values. Anything
# else is rejected before it can reach yt-dlp.
_FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,64}$")
MAX_URL_CHARS = 2048
MAX_TITLE_CHARS = 120


def _validate_format_id(format_id: str):
    if not _FORMAT_ID_RE.match(format_id or ""):
        return _error(400, "INVALID_FORMAT",
                       "That quality option is not valid.")
    return None


def _validate_title(title: str):
    if len(title or "") > MAX_TITLE_CHARS:
        return _error(400, "TITLE_TOO_LONG",
                       "Title is too long (max 120 characters).")
    return None


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": {"code": code, "message": message}})


def _validate_url(raw_url: str):
    """Shared URL/platform validation for extract/download/jobs.
    Returns (platform, error_response)."""
    raw_url = (raw_url or "").strip()
    if not raw_url:
        return None, _error(400, "URL_REQUIRED", "Paste a media link first.")
    if len(raw_url) > MAX_URL_CHARS:
        return None, _error(400, "URL_TOO_LONG",
                            "That link is too long (max 2048 characters).")
    try:
        platform = detect_platform(raw_url)
    except ValueError as exc:
        return None, _error(400, "INVALID_URL", str(exc))
    if platform is None:
        return None, _error(
            400, "UNSUPPORTED_PLATFORM",
            "That link is not from a supported platform. "
            "KRYPT supports YouTube, TikTok, Instagram, Facebook, X, "
            "Pinterest, Reddit, Snapchat, Vimeo and Dailymotion.",
        )
    if platform["status"] == "unavailable":
        return None, _error(
            422, "PLATFORM_UNAVAILABLE",
            f"{platform['label']} can't be fetched right now — its "
            "integration is not working, so it is listed as unavailable "
            "rather than showing a fake result.",
        )
    return platform, None


# ---------------------------------------------------------------------------
# Ping + health
# ---------------------------------------------------------------------------

_DOCS_DIR = Path(__file__).resolve().parent.parent / "static"
_DOCS_INDEX = _DOCS_DIR / "index.html"


@app.get("/")
def docs_index():
    """API documentation + testing interface (static/index.html).

    Single self-contained file (inline CSS + JS, no external
    assets): live status, auth, every endpoint with real
    request/response examples, an interactive tester, copyable
    code examples, the error reference and the usage limits.
    The root previously returned 404; it now serves the docs UI.
    No API behaviour changes."""
    return FileResponse(_DOCS_INDEX, media_type="text/html")


@app.get("/ping")
def ping() -> dict:
    """Minimal liveness probe. Open, no auth, no yt-dlp/disk
    checks — it must answer in milliseconds. Render's health
    check (healthCheckPath: /ping) and the self-ping task hit
    this endpoint."""
    return {"status": "ok"}


@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "app": "krypt-media-api",
        "version": __version__,
        "engine": f"yt-dlp {yt_dlp.version.__version__}",
        "ffmpeg": ffmpeg_info(),
        "maxDownloadMB": MAX_BYTES // (1024 * 1024),
        "uptimeSeconds": int(time.time() - STARTED_AT),
        "tempFreeMB": temp_free_mb(),
        "activeDownloads": _active_downloads,
        "maxConcurrentDownloads": config.KRYPT_MAX_CONCURRENT_DOWNLOADS,
        "jobs": jobs.job_counts(),
        "platforms": len(PLATFORMS),
        "env": config.KRYPT_ENV,
        # Metadata only: whether API-key auth is on (it always is —
        # the app refuses to start without a key). Never the key.
        "authEnabled": True,
    }


@app.get("/api/health/live")
def health_live() -> dict:
    """Liveness: 200 while the process responds at all."""
    return {"live": True}


@app.get("/api/health/ready")
def health_ready():
    """Readiness: 200 only when this worker can actually serve
    downloads. Docker HEALTHCHECK hits this endpoint; Render's
    health check uses the cheaper /ping instead."""
    checks = {
        "yt-dlp": True,  # imported at module load; unreachable otherwise
        "ffmpeg": ffmpeg_path() is not None,
        "tempWritable": temp_dir_writable(),
        "diskSpace": temp_free_mb() >= config.KRYPT_MIN_FREE_MB,
    }
    if all(checks.values()):
        return {"ready": True, "checks": checks}
    failed = [k for k, v in checks.items() if not v]
    return JSONResponse(
        status_code=503,
        content={"ready": False,
                 "reason": "not ready: " + ", ".join(failed),
                 "checks": checks},
    )


@app.get("/api/platforms")
def platforms(request: Request) -> dict:
    _require_api_key(request)
    return {"platforms": public_platforms()}


# ---------------------------------------------------------------------------
# Extract
# ---------------------------------------------------------------------------

@app.post("/api/extract")
async def extract(payload: ExtractRequest, request: Request):
    _check_rate(request, "extract", config.KRYPT_RATE_LIMIT_EXTRACT_PER_MIN)
    _require_api_key(request)
    _, err = _validate_url(payload.url)
    if err is not None:
        return err

    async def _extract_with_limit(url: str):
        # Semaphore + timeout bound the whole wait (queue + work),
        # so a burst of extractions cannot exhaust threads or hang.
        async with _extract_semaphore:
            return await asyncio.to_thread(extract_info, url)

    try:
        info = await asyncio.wait_for(
            _extract_with_limit(payload.url.strip()),
            timeout=config.KRYPT_EXTRACT_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return _error(504, "EXTRACT_TIMEOUT",
                       "The platform took too long to respond. Try again.")
    except ExtractionError as exc:
        return _error(502, exc.code, exc.message)
    try:
        platform = detect_platform(payload.url.strip())
        return normalise(payload.url.strip(), platform["id"], info)
    except ExtractionError as exc:
        return _error(502, exc.code, exc.message)


# ---------------------------------------------------------------------------
# Synchronous download (legacy path — kept working unchanged)
# ---------------------------------------------------------------------------

@app.get("/api/download")
async def download(
    background: BackgroundTasks,
    request: Request,
    url: str = Query(...),
    formatId: str = Query("best"),
    mode: str = Query("download"),
    title: str = Query(""),
):
    _check_rate(request, "download", config.KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN)
    _require_api_key(request)
    _, err = _validate_url(url)
    if err is not None:
        return err
    err = _validate_format_id(formatId) or _validate_title(title)
    if err is not None:
        return err
    if not _acquire_slot():
        return _busy_response()
    try:
        _check_disk_space()
    except HTTPException as exc:
        _release_slot()
        raise exc
    try:
        path, filename, mime, _size = await asyncio.wait_for(
            asyncio.to_thread(download_media, url, formatId, title),
            timeout=config.KRYPT_DOWNLOAD_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return _error(504, "DOWNLOAD_TIMEOUT",
                       "The download took too long. Try a lower quality, "
                       "or a shorter video.")
    except ExtractionError as exc:
        return _error(502, exc.code, exc.message)
    except HTTPException:
        raise
    finally:
        _release_slot()

    background.add_task(cleanup_file, path)
    disposition = "inline" if mode == "preview" else "attachment"
    return FileResponse(
        path,
        media_type=mime,
        filename=filename,
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Background jobs
# ---------------------------------------------------------------------------

def _progress_hook(job_id: str):
    """yt-dlp progress hook -> job progress (0-100). Percent is
    downloaded/total when the total is known; never goes
    backwards within a job (merged formats report per file)."""
    def hook(d: dict) -> None:
        job = jobs.get_job(job_id)
        if job is None or job.get("status") != "working":
            return  # job already errored/timed out — don't revive it
        status = d.get("status")
        if status == "downloading":
            jobs.update_job(job_id, stage="downloading")
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            downloaded = d.get("downloaded_bytes") or 0
            if total:
                pct = int(downloaded * 100 / total)
                pct = max(job.get("progress", 0), min(100, pct))
                jobs.update_job(job_id, progress=pct)
        elif status == "finished":
            jobs.update_job(job_id, progress=100)

    return hook


async def _run_job(job_id: str, url: str, format_id: str, title: str) -> None:
    """Background worker for one job. Runs in its own asyncio task;
    the blocking yt-dlp call runs in a thread. The download slot is
    released exactly once, in the finally — including when the task
    is cancelled or the download times out, so a stuck job can
    never hold a slot forever."""
    try:
        try:
            _check_disk_space()
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            jobs.update_job(job_id, status="error",
                            error=detail.get("message", "Server is busy."),
                            errorCode=detail.get("code", "DISK_FULL"))
            return
        jobs.update_job(job_id, status="working", stage="extracting", progress=0)
        try:
            path, filename, _mime, _size = await asyncio.wait_for(
                asyncio.to_thread(
                    download_media, url, format_id, title,
                    on_progress=_progress_hook(job_id),
                ),
                timeout=config.KRYPT_DOWNLOAD_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            jobs.update_job(job_id, status="error",
                            error="The download took too long. Try a lower "
                                  "quality, or a shorter video.",
                            errorCode="DOWNLOAD_TIMEOUT")
            return
        except ExtractionError as exc:
            jobs.update_job(job_id, status="error",
                            error=exc.message, errorCode=exc.code)
            return
        except Exception:  # noqa: BLE001 - job must never hang
            jobs.update_job(job_id, status="error",
                            error="The download failed unexpectedly. Try again.",
                            errorCode="DOWNLOAD_FAILED")
            return
        # Hand the file to the job store: it now owns cleanup (expiry
        # or after serving) and the temp janitor must not delete it early.
        unregister_temp_dir(path.parent)
        jobs.set_file(job_id, path, filename)
        jobs.update_job(
            job_id, status="done", progress=100,
            title=title or filename.rsplit(".", 1)[0],
        )
    finally:
        _release_slot()


@app.post("/api/jobs", status_code=202)
async def create_job(payload: JobRequest, request: Request):
    _check_rate(request, "download", config.KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN)
    _require_api_key(request)
    _, err = _validate_url(payload.url)
    if err is not None:
        return err
    err = _validate_format_id(payload.formatId) or _validate_title(payload.title)
    if err is not None:
        return err
    if not _acquire_slot():
        return _busy_response()
    job = jobs.create_job(payload.url.strip(), payload.formatId,
                          payload.title or "")
    task = asyncio.create_task(
        _run_job(job["jobId"], payload.url.strip(), payload.formatId,
                 payload.title or "")
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"jobId": job["jobId"], "status": "queued"}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str, request: Request):
    # Polling is a cheap dict lookup, but it is still bounded so a
    # tight loop cannot hammer the process. 180/min leaves room
    # for the frontend's 1/s poll plus extra tabs.
    _check_rate(request, "job_status",
                config.KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN)
    _require_api_key(request)
    job = jobs.get_job(job_id)
    if job is None:
        return _error(404, "JOB_NOT_FOUND",
                       "That download job doesn't exist or has expired.")
    return jobs.public_job(job)


@app.get("/api/jobs/{job_id}/download")
async def download_job(background: BackgroundTasks, job_id: str,
                       request: Request):
    _require_api_key(request)
    job = jobs.get_job(job_id)
    if job is None:
        return _error(404, "JOB_NOT_FOUND",
                       "That download job doesn't exist or has expired.")
    if job["status"] == "error":
        return _error(502, job.get("errorCode") or "DOWNLOAD_FAILED",
                       job.get("error") or "The download failed.")
    if job["status"] != "done" or not job.get("file"):
        return _error(409, "JOB_NOT_READY",
                       "This download isn't finished yet.")
    path: Path = job["file"]
    if not path.exists():
        jobs.remove_job(job_id)
        return _error(410, "JOB_EXPIRED",
                       "The downloaded file has expired. Start a new download.")
    filename = job.get("filename") or path.name

    def _after_served() -> None:
        # File deleted after serving; the job record is removed too
        # (a later status check answers 404 JOB_NOT_FOUND).
        jobs.delete_job_file(job_id)
        jobs.remove_job(job_id)

    background.add_task(_after_served)
    return FileResponse(
        path,
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
