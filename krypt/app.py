"""KRYPT MEDIA DOWNLOADER API — standalone FastAPI service.

Public API: no API key, no login, no registration — anyone may
call it directly. Copy the base URL (e.g.
https://krypt-media-api.onrender.com) and send requests from
any website; CORS allows all origins by default (see
krypt/config.py CORS_ORIGINS to narrow it).

Deployed on Render (see README.md and render.yaml): the native
Python environment runs `uvicorn krypt.app:app --host 0.0.0.0
--port $PORT`, with /ping as the health-check path.

  GET  /ping                  — minimal liveness probe; Render's
                                 health check and the self-ping
                                 task hit this
  GET  /                        — Lux Media API landing page
                                 (static/index.html); the root
                                 serves the landing page, not JSON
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
  GET  /api/media/{token}     — serves one OmegaTech fallback format
                                 through this API's own domain (token
                                 issued at extract time; re-resolves
                                 for a fresh provider token each hit)
  POST /api/jobs              — {url, formatId?, title?} -> queued job
  GET  /api/jobs/{id}         — job status + progress
  GET  /api/jobs/{id}/download — streams the finished job's file once

Extraction providers: per-platform order (see
krypt/platforms.py PREFERRED_PROVIDER, chosen by measured
live timings): OmegaTech first for YouTube, TikTok and X,
native yt-dlp first for the rest. The other provider is always
tried when the first fails, times out, or returns no usable
formats. The extract response carries "provider": "native" |
"omegatech". OmegaTech media URLs are tokenized and expiring,
so they are never returned to users — OmegaTech formats carry
a /api/media/<token> downloadUrl instead, and downloads
re-resolve for a fresh provider token each time. A native
extract also caches its formats' direct media URLs server-side
for 5 minutes (see krypt/downloader.py store_native_urls), so
a job for a native format can download without re-running
yt-dlp; those URLs never appear in any API response.

All limits come from krypt/config.py (environment variables).
Abuse is bounded by the rate limits, request-size limits,
size/timeout limits and the concurrent-download cap — not by
credentials (see README.md "Security"). CORS is a browser
convenience only, NOT a security boundary — it cannot stop
direct calls (curl, scripts, other servers).

Render free tier: the service spins down after ~15 minutes
without inbound traffic. A background self-ping task (see
krypt/selfping.py) hits /ping every 14 minutes while
RENDER_EXTERNAL_URL is set, so the service stays warm.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import yt_dlp
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import __version__, config, jobs, omegatech
from .downloader import (
    MAX_BYTES,
    cleanup_file,
    download_media,
    mime_for_ext,
    prune_native_urls,
    sanitize_filename,
    store_native_urls,
)

# Make the app's own INFO logs visible. Uvicorn's logging config
# leaves the root logger without a handler, so INFO from our
# modules — including the self-ping "Auto-ping enabled" line —
# would otherwise be swallowed and never reach Render's logs.
# basicConfig is a no-op when a handler already exists (e.g.
# under pytest), so this is safe in tests.
logging.basicConfig(level=logging.INFO)

from .extractor import (
    ExtractionError,
    extract_info,
    ffmpeg_info,
    ffmpeg_path,
    normalise,
)
from .platforms import (
    PLATFORMS,
    detect_platform,
    preferred_provider,
    public_platforms,
)
from .selfping import start_self_ping
from .tempstore import (
    purge_temp_dirs,
    register_temp_dir,
    temp_dir_writable,
    temp_free_mb,
    unregister_temp_dir,
)

logger = logging.getLogger(__name__)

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
# CORS — public by default: CORS_ORIGINS is ["*"] when unset, so
# any website may call the API directly from a browser. Set
# CORS_ORIGINS to narrow it to specific origins. In development
# the local origins are also allowed. CORS is a browser
# convenience, NOT a security boundary: it cannot stop direct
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

# ---------------------------------------------------------------------------
# OmegaTech media tokens (GET /api/media/{token}).
#
# OmegaTech's media URLs are tokenized and may expire, so they
# are never returned to users and never stored. At extract time,
# each OmegaTech format gets a short-lived random token that
# maps server-side to the (already validated) source URL +
# format id + title/ext for the filename. The proxy endpoint
# takes ONLY the token — it accepts no URL parameter, so it
# cannot be used as an open proxy / SSRF vector. Tokens live
# KRYPT_TEMP_TTL_SECONDS (900 s, same as temp files) and are
# pruned by the janitor. Tokens are SINGLE-USE: the token is
# deleted from the store as soon as a request for it is
# validated, before any download starts, so a second request
# with the same token gets 404 MEDIA_NOT_FOUND. An interrupted
# download does not restore the token — the user re-extracts
# for a fresh link.
# ---------------------------------------------------------------------------
_media_tokens: dict[str, dict] = {}


def _issue_media_token(source_url: str, format_id: str, title: str,
                       ext: str) -> str:
    """Mint a 32-char hex token for one OmegaTech format."""
    token = secrets.token_hex(16)
    _media_tokens[token] = {
        "source_url": source_url,
        "format_id": format_id,
        "title": title or "",
        "ext": (ext or "mp4").lstrip(".").lower(),
        "expires_at": time.monotonic() + config.KRYPT_TEMP_TTL_SECONDS,
    }
    return token


def _prune_media_tokens() -> None:
    now = time.monotonic()
    expired = [t for t, rec in _media_tokens.items()
               if rec["expires_at"] <= now]
    for t in expired:
        _media_tokens.pop(t, None)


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
        try:
            _prune_media_tokens()
        except Exception:
            pass
        try:
            prune_native_urls()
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
# Client IP for rate limiting. Always the direct peer IP — the
# X-Forwarded-For header is never trusted, because there is no
# credential to authenticate a proxy now: trusting it would let
# anyone spoof a fresh IP per request and bypass the rate limits.
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    """The client IP for rate limiting: the direct peer IP only.
    X-Forwarded-For is ignored entirely."""
    return request.client.host if request.client else "unknown"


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


def _quality_headers(requested_id: str,
                     actual_format: dict | None) -> dict:
    """X-Krypt-* response headers reporting the quality that
    was ACTUALLY downloaded (used by the proxy, the legacy
    download, and the job download). X-Krypt-Format is the
    actual format id, X-Krypt-Quality its display label, and
    X-Krypt-Quality-Note is present only when the requested
    quality was substituted (see omegatech.quality_note)."""
    headers: dict[str, str] = {}
    if actual_format is not None:
        headers["X-Krypt-Format"] = str(actual_format.get("id") or "")
        headers["X-Krypt-Quality"] = str(
            actual_format.get("label") or "")
        note = omegatech.quality_note(requested_id, actual_format)
        if note:
            headers["X-Krypt-Quality-Note"] = note
    return headers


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
    """Lux Media API landing page (static/index.html).

    Minimal single-page interface (inline CSS + JS, no external
    assets): the base endpoint, short how-to-use steps, and an
    interactive tester that calls the real API. The root serves
    the landing page, not JSON. No API behaviour changes."""
    return FileResponse(_DOCS_INDEX, media_type="text/html")


@app.get("/ping")
def ping() -> dict:
    """Minimal liveness probe. No yt-dlp/disk checks — it must
    answer in milliseconds. Render's health check
    (healthCheckPath: /ping) and the self-ping task hit this
    endpoint."""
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
    return {"platforms": public_platforms()}


# ---------------------------------------------------------------------------
# Extract
# ---------------------------------------------------------------------------

def _omegatech_response(source_url: str, platform_id: str,
                        result: dict) -> dict:
    """Build the standard extract response from a normalized
    OmegaTech result. Same shape as the native normalise()
    output (platform, platformLabel, url, title, uploader,
    duration, thumbnail, mediaType, items), plus "provider":
    "omegatech". Each format carries a "downloadUrl" pointing
    at this API's own /api/media/<token> proxy — the provider's
    tokenized URL never appears (it is stripped here, and the
    raw provider JSON is never returned). One item (the media
    itself) with the provider's formats."""
    platform = PLATFORMS[platform_id]
    formats: list[dict] = []
    for fmt in result["formats"]:
        public = {k: fmt.get(k) for k in (
            "id", "label", "ext", "type", "quality", "width", "height",
            "filesize", "filesizeLabel")}
        token = _issue_media_token(
            source_url, fmt["id"], result.get("title") or "",
            fmt.get("ext") or "mp4")
        public["downloadUrl"] = f"/api/media/{token}"
        formats.append(public)
    if any(f["type"] == "video" for f in formats):
        media_type = "video"
    elif any(f["type"] == "audio" for f in formats):
        media_type = "audio"
    else:
        media_type = "image"
    title = result.get("title") or "Untitled media"
    return {
        "platform": platform_id,
        "platformLabel": platform["label"],
        "url": source_url,
        "title": title,
        "uploader": result.get("author"),
        "duration": result.get("duration"),
        "thumbnail": result.get("thumbnail"),
        "mediaType": media_type,
        "items": [{
            "id": "0",
            "title": title,
            "thumbnail": result.get("thumbnail"),
            "duration": result.get("duration"),
            "mediaType": media_type,
            "formats": formats,
        }],
        "provider": "omegatech",
    }


async def _extract_with_limit(url: str):
    """Native extraction bounded by the extract semaphore (so a
    burst of extractions cannot exhaust threads/CPU).
    extract_info is async (yt-dlp CLI subprocess), so it is
    awaited directly — no thread needed."""
    async with _extract_semaphore:
        return await extract_info(url)


class _HardExtractError(Exception):
    """A definitive extraction failure: the attempt produced a
    result that must be returned as an error immediately instead
    of trying the other provider (today: a native normalise
    error other than NO_MEDIA_FOUND)."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# OmegaTech resolve budgets (seconds) in the extract endpoint.
# First provider: 30 s — the resolver normally answers in 1–3 s
# (YouTube 1.25 s, TikTok 2.7 s, X 2.9 s measured live), but it
# has been observed taking 19 s once and timing out at 20 s twice
# (zoo + BBB, 6 Dec 2026 — both succeeded on immediate retry in
# under 2 s), so 30 s gives a slow resolve room to finish while
# a genuinely hung resolve still falls back to native promptly.
# Fallback provider: 70 s (unchanged) — after native already
# spent its budget, the fallback gets a generous window.
_OMEGATECH_FIRST_TIMEOUT_S = 30.0
_OMEGATECH_FALLBACK_TIMEOUT_S = 70.0


async def _extract_native(url: str, platform: dict,
                          short_url: str) -> dict | None:
    """One native yt-dlp attempt. Returns the normalised result
    (with provider "native") on success, or None when the other
    provider should be tried (failure, timeout, or no usable
    formats). Raises _HardExtractError for a definitive failure.
    On success the formats' direct media URLs are cached
    server-side for the job flow (see
    downloader.store_native_urls)."""
    try:
        info = await asyncio.wait_for(
            _extract_with_limit(url),
            timeout=config.KRYPT_EXTRACT_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.info("extract provider=native url=%s outcome=timeout",
                    short_url)
        return None
    except ExtractionError as exc:
        logger.info("extract provider=native url=%s outcome=failed "
                    "code=%s", short_url, exc.code)
        return None
    try:
        result = normalise(url, platform["id"], info)
    except ExtractionError as exc:
        if exc.code != "NO_MEDIA_FOUND":
            raise _HardExtractError(502, exc.code, exc.message)
        logger.info("extract provider=native url=%s outcome=no-media",
                    short_url)
        return None
    result["provider"] = "native"
    logger.info("extract provider=native url=%s outcome=ok "
                "formats=%d", short_url,
                sum(len(i["formats"]) for i in result["items"]))
    store_native_urls(url, info)
    return result


async def _extract_omegatech(url: str, platform: dict, timeout: float,
                             short_url: str) -> dict | None:
    """One OmegaTech attempt. Returns the response dict on
    success, or None when the other provider should be tried
    (failure, timeout, or no usable formats)."""
    try:
        omega = await asyncio.wait_for(
            omegatech.resolve(url), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("extract provider=omegatech url=%s outcome=timeout",
                       short_url)
        return None
    if omega and omega.get("formats"):
        logger.info("extract provider=omegatech url=%s outcome=ok "
                    "engine=%s formats=%d", short_url,
                    omega.get("engine"), len(omega["formats"]))
        return _omegatech_response(url, platform["id"], omega)
    return None


@app.post("/api/extract")
async def extract(payload: ExtractRequest, request: Request):
    _check_rate(request, "extract", config.KRYPT_RATE_LIMIT_EXTRACT_PER_MIN)
    _, err = _validate_url(payload.url)
    if err is not None:
        return err
    url = payload.url.strip()
    platform = detect_platform(url)
    short_url = url if len(url) <= 150 else url[:147] + "..."

    # Provider order is per-platform (see
    # platforms.PREFERRED_PROVIDER, chosen by measured live
    # timings): the first provider is tried, then the other on
    # failure/timeout/no usable formats. The response is
    # returned as soon as the first provider succeeds with
    # usable formats — the other provider is never run after
    # that, and no background checks run after the response.
    first = preferred_provider(platform["id"])
    try:
        if first == "omegatech":
            result = await _extract_omegatech(
                url, platform, _OMEGATECH_FIRST_TIMEOUT_S, short_url)
            if result is not None:
                return result
            result = await _extract_native(url, platform, short_url)
            if result is not None:
                return result
        else:
            result = await _extract_native(url, platform, short_url)
            if result is not None:
                return result
            result = await _extract_omegatech(
                url, platform, _OMEGATECH_FALLBACK_TIMEOUT_S, short_url)
            if result is not None:
                return result
    except _HardExtractError as exc:
        return _error(exc.status, exc.code, exc.message)
    # Both providers failed: one honest error, no provider
    # internals exposed.
    return _error(502, "EXTRACTION_FAILED",
                   "Extraction is unavailable for this link right now. "
                   "Both providers failed — try again later.")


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
        path, filename, mime, _size, actual_format = await asyncio.wait_for(
            download_media(url, formatId, title),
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
    headers = {"Content-Disposition":
               f'{disposition}; filename="{filename}"'}
    headers.update(_quality_headers(formatId, actual_format))
    return FileResponse(
        path,
        media_type=mime,
        filename=filename,
        headers=headers,
    )


# ---------------------------------------------------------------------------
# OmegaTech media proxy — GET /api/media/{token}
#
# Serves one OmegaTech format through this API's own domain.
# The token (issued at extract time) is the ONLY input: it maps
# server-side to a source URL + format id that were already
# validated at extract time. No raw provider URL and no source
# URL is ever accepted here, so this cannot be used as an open
# proxy. Each hit re-resolves the source URL (fresh provider
# token — provider URLs expire) and streams the file, then
# deletes the temp file after serving.
# ---------------------------------------------------------------------------

@app.get("/api/media/{token}")
async def download_media_token(background: BackgroundTasks, token: str,
                               request: Request):
    # Rate limit FIRST, before the token lookup, so brute-forcing
    # tokens is rate-limited (5/min per IP on the download bucket).
    _check_rate(request, "download", config.KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN)
    rec = _media_tokens.get(token)
    if rec is None or rec["expires_at"] <= time.monotonic():
        if rec is not None:
            _media_tokens.pop(token, None)
        logger.info("media proxy token=%s outcome=miss (unknown/expired)",
                    token[:12])
        return _error(404, "MEDIA_NOT_FOUND",
                       "That download link has expired. Extract the video "
                       "again to get a fresh link.")
    # Single-use: delete the token NOW, before any download
    # starts, so a second request with the same token gets 404.
    # An interrupted download does not restore it.
    _media_tokens.pop(token, None)
    if not _acquire_slot():
        return _busy_response()
    try:
        _check_disk_space()
    except HTTPException as exc:
        _release_slot()
        raise exc
    tmpdir = Path(tempfile.mkdtemp(prefix="krypt-dl-"))
    register_temp_dir(tmpdir)

    def _drop_tmpdir() -> None:
        unregister_temp_dir(tmpdir)
        shutil.rmtree(tmpdir, ignore_errors=True)

    try:
        try:
            actual_path, actual_format = await asyncio.wait_for(
                omegatech.download_format(
                    rec["source_url"], rec["format_id"],
                    str(tmpdir / "media")),
                timeout=config.KRYPT_DOWNLOAD_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            _drop_tmpdir()
            return _error(504, "DOWNLOAD_TIMEOUT",
                           "The download took too long. Try a lower quality, "
                           "or a shorter video.")
        except ExtractionError as exc:
            _drop_tmpdir()
            return _error(502, exc.code, exc.message)
        path = Path(actual_path)
        size = path.stat().st_size
        filename = sanitize_filename(
            rec["title"], path.suffix.lstrip(".") or rec["ext"])
        mime = mime_for_ext(path.suffix.lstrip(".") or rec["ext"])
        logger.info("media proxy token=%s outcome=ok format=%s bytes=%d",
                    token[:12], rec["format_id"], size)
        background.add_task(cleanup_file, path)
        headers = {"Content-Disposition":
                   f'attachment; filename="{filename}"'}
        headers.update(_quality_headers(rec["format_id"], actual_format))
        return FileResponse(
            path,
            media_type=mime,
            filename=filename,
            headers=headers,
        )
    except BaseException:
        # Unexpected failure after the download started: never
        # leave the temp dir behind.
        _drop_tmpdir()
        raise
    finally:
        _release_slot()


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
            path, filename, _mime, _size, actual_format = await asyncio.wait_for(
                download_media(url, format_id, title,
                               on_progress=_progress_hook(job_id)),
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
        # Record the ACTUAL downloaded format (and a quality note
        # when it differs from the requested id) so the status
        # endpoint reports the real quality, never a silent
        # substitution.
        unregister_temp_dir(path.parent)
        jobs.set_file(job_id, path, filename)
        jobs.update_job(
            job_id, status="done", progress=100,
            title=title or filename.rsplit(".", 1)[0],
            downloadedFormat=omegatech.public_format(actual_format),
            qualityNote=omegatech.quality_note(format_id, actual_format),
        )
    finally:
        _release_slot()


@app.post("/api/jobs", status_code=202)
async def create_job(payload: JobRequest, request: Request):
    _check_rate(request, "download", config.KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN)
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
    job = jobs.get_job(job_id)
    if job is None:
        return _error(404, "JOB_NOT_FOUND",
                       "That download job doesn't exist or has expired.")
    return jobs.public_job(job)


@app.get("/api/jobs/{job_id}/download")
async def download_job(background: BackgroundTasks, job_id: str,
                       request: Request):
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
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    headers.update(_quality_headers(
        job.get("requestedFormatId") or job.get("formatId") or "best",
        job.get("downloadedFormat")))
    return FileResponse(
        path,
        media_type=mime_for_ext(path.suffix.lstrip(".")),
        filename=filename,
        headers=headers,
    )
