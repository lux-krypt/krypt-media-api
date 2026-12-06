"""Extraction engine for KRYPT MEDIA DOWNLOADER.

Uses the yt-dlp CLI (the same engine the user's Termux bot uses
via its `download_video()` subprocess) to read public media
metadata — title, thumbnail, available formats — without
downloading anything yet. The CLI is run as an async subprocess
(`asyncio.create_subprocess_exec`) and its `--dump-json` output
is parsed into the same raw info dict the old Python-library
code returned, so `normalise()` and the rest of the API keep
working unchanged.

Only public content is ever fetched. No credentials are used, no
login is attempted, and no DRM or private-content restriction is
bypassed: when a platform refuses, yt-dlp exits non-zero and the
caller receives an honest error instead of a fabricated result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import sys
import time
from functools import lru_cache

from .platforms import PLATFORMS

logger = logging.getLogger(__name__)

# Formats we never offer as downloads.
_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}
_VIDEO_EXTS = {"mp4", "webm", "mov", "mkv"}
_AUDIO_EXTS = {"m4a", "mp3", "opus", "ogg", "wav"}


class ExtractionError(Exception):
    """Raised when a real extraction fails. Message is user-facing."""

    def __init__(self, message: str, code: str = "EXTRACTION_FAILED"):
        super().__init__(message)
        self.code = code
        self.message = message


def ffmpeg_path() -> str | None:
    """Prefer a system ffmpeg, fall back to imageio-ffmpeg's static one."""
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def ffmpeg_source() -> str:
    """Where the ffmpeg binary comes from: "system", "imageio" or "none"."""
    if shutil.which("ffmpeg"):
        return "system"
    try:
        import imageio_ffmpeg

        if imageio_ffmpeg.get_ffmpeg_exe():
            return "imageio"
    except Exception:
        pass
    return "none"


@lru_cache(maxsize=1)
def ffmpeg_version() -> str | None:
    """ffmpeg version string (e.g. "8.1.2"), cached — it cannot
    change while the process runs. None when no ffmpeg is found."""
    path = ffmpeg_path()
    if not path:
        return None
    try:
        out = subprocess.run(
            [path, "-version"], capture_output=True, text=True, timeout=10
        ).stdout.splitlines()
        if out:
            # "ffmpeg version 8.1.2 Copyright ..."
            parts = out[0].split()
            if len(parts) >= 3 and parts[1] == "version":
                return parts[2]
            return out[0]
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def ffmpeg_info() -> dict:
    """ffmpeg status for /api/health: presence, source, version."""
    return {
        "present": ffmpeg_path() is not None,
        "source": ffmpeg_source(),
        "version": ffmpeg_version(),
    }


def _yt_dlp_cmd() -> list[str]:
    """The yt-dlp CLI invocation. The pip package installs a
    `yt-dlp` console script on PATH (venv and the Docker image);
    if it is not on PATH, fall back to running the module with
    the current interpreter — same package, same version."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    return [sys.executable, "-m", "yt_dlp"]


# Chars of a failed CLI run's stderr kept in the app log. The
# tail is the useful part (yt-dlp prints the ERROR line last);
# the full stderr is never logged, so a huge response cannot
# flood the logs.
_STDERR_LOG_MAX = 2000


def _key_error_line(stderr_text: str) -> str:
    """The most informative line from yt-dlp's stderr: the last
    line starting with 'ERROR:' if present, else the last
    non-empty line, truncated to 300 chars. '' when stderr is
    empty. Used in the one-line per-attempt log summary."""
    lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
    if not lines:
        return ""
    for ln in reversed(lines):
        if ln.startswith("ERROR:"):
            return ln[:300]
    return lines[-1][:300]


@lru_cache(maxsize=1)
def _curl_cffi_available() -> bool:
    """Whether curl_cffi is importable. yt-dlp's --impersonate
    needs it; when it is absent we must NOT pass --impersonate
    (yt-dlp would fail every extraction). Cached — the answer
    cannot change while the process runs."""
    import importlib.util

    return importlib.util.find_spec("curl_cffi") is not None


def _base_cli_args(player_clients: str | None = "web,android,ios",
                   socket_timeout: int | None = None,
                   retries: int | None = None,
                   impersonate: str | None = None) -> list[str]:
    """CLI flags shared by extraction and download (the bot's
    `download_video()` used the same engine via the CLI).

    --compat-options no-certifi: verify TLS against the OS trust
    store (which honours SSL_CERT_FILE) instead of certifi's
    bundled CAs, so environments with a local TLS-intercepting
    proxy (this sandbox's egress CA) verify correctly.
    Verification stays on — a bad cert still fails, honestly.
    --force-ipv4: datacenter IPv6 is sometimes the blocked or
    slow path to YouTube; forcing IPv4 is harmless where IPv6
    works and can unblock where it does not. Applies to both
    extraction and download.
    --extractor-args youtube:player_client=...: YouTube sometimes
    returns no usable player response to the web client from
    datacenter IPs (Render), failing with "Failed to extract any
    player response" / "No video formats found". Try web first
    (full format set), then fall back to the mobile clients,
    which are far less likely to be blocked. Scoped to YouTube
    only; other platforms are unaffected. Pass None to omit the
    extractor-args entirely.
    --socket-timeout / --retries: only set by the extractor
    (fail-fast — see _extract_once). The downloader sets its own
    values in _download_cli_args() (longer timeout, more
    retries) because a large file download legitimately needs
    them; extraction is a quick metadata fetch and must fail
    fast instead of hanging. Pass None to omit (yt-dlp default).
    --impersonate <browser>: makes the request present as a real
    browser (Chrome's TLS fingerprint via curl-cffi) instead of
    Python's default HTTP client, which datacenter IPs are
    sometimes blocked on. Only set by the extractor for YouTube
    (see extract_info); the downloader and other platforms do
    not pass it. Silently omitted when curl_cffi is not
    installed, so a missing optional dependency can never break
    extraction. Pass None to omit.
    """
    args = ["--compat-options", "no-certifi", "--force-ipv4"]
    if socket_timeout is not None:
        args += ["--socket-timeout", str(socket_timeout)]
    if retries is not None:
        args += ["--retries", str(retries)]
    if impersonate is not None and _curl_cffi_available():
        args += ["--impersonate", impersonate]
    if player_clients is not None:
        args += ["--extractor-args",
                 f"youtube:player_client={player_clients}"]
    args += ["--no-playlist", "--no-warnings"]
    return args


def _kill_proc(proc: asyncio.subprocess.Process) -> None:
    """Best-effort kill of a still-running subprocess (timeout or
    cancellation). The event loop reaps the child; the shielded
    wait avoids a second CancelledError while cleaning up."""
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        return

    async def _wait() -> None:
        try:
            await asyncio.shield(proc.wait())
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_wait())


async def _extract_once(url: str, player_clients: str | None,
                        timeout: float,
                        impersonate: str | None = None) -> dict:
    """One `yt-dlp --dump-json` attempt. Returns the raw info dict
    (same shape the yt-dlp Python library returned). Raises
    ExtractionError when the CLI exits non-zero or prints no
    valid JSON, and asyncio.TimeoutError when the attempt runs
    past `timeout` (the subprocess is killed).

    Fail-fast flags (YouTube only in practice, but harmless for
    other platforms): --socket-timeout 10 caps any single hung
    socket operation at 10 s, and --retries 0 means a hung or
    refused request is NOT retried — the multi-client fallback
    chain in extract_info() provides the redundancy instead.
    Without these, yt-dlp's defaults (20 s socket timeout × 10
    retries) let ONE blocked client hang for ~3 minutes: measured
    locally, the web_music client took 178.4 s to fail with
    defaults, and 3.8 s with these flags. A hung client must fail
    fast so the next client in the chain gets its chance inside
    the 90 s budget.

    Logging (diagnostic only — the API response, error codes and
    timeouts are unchanged): every attempt logs exactly one
    summary line (client, duration, outcome, and the key error
    line on failure) at INFO on success and WARNING on
    failure/timeout. On failure the CLI's stderr tail (last
    ~2000 chars) is logged as a second WARNING line, so the
    underlying yt-dlp error is visible in the service logs —
    previously the stderr was swallowed and Render's logs showed
    only the API's 502/504 with no cause. On timeout no stderr
    exists (the process was killed mid-flight), so the summary
    line notes that.
    """
    started = time.monotonic()
    label = player_clients or "default"
    short_url = url if len(url) <= 150 else url[:147] + "..."
    args = _base_cli_args(player_clients, socket_timeout=10, retries=0,
                          impersonate=impersonate)
    cmd = _yt_dlp_cmd() + args + ["--dump-json", url]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        _kill_proc(proc)
        logger.warning(
            "yt-dlp extract timeout: client=%s duration=%.1fs url=%s "
            "(no stderr captured — process killed)",
            label, time.monotonic() - started, short_url)
        raise
    elapsed = time.monotonic() - started
    err_text = stderr.decode(errors="ignore")
    if proc.returncode != 0:
        logger.warning(
            "yt-dlp extract failed: client=%s duration=%.1fs url=%s "
            "error=%s",
            label, elapsed, short_url, _key_error_line(err_text))
        if err_text.strip():
            logger.warning(
                "yt-dlp extract stderr (client=%s, last %d chars): %s",
                label, _STDERR_LOG_MAX, err_text[-_STDERR_LOG_MAX:])
        raise ExtractionError(
            _friendly_message(err_text))
    text = stdout.decode(errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            info = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(info, dict):
            logger.info(
                "yt-dlp extract ok: client=%s duration=%.1fs url=%s "
                "title=%s",
                label, elapsed, short_url,
                str(info.get("title") or "")[:80])
            return info
    logger.warning(
        "yt-dlp extract failed (no JSON): client=%s duration=%.1fs "
        "url=%s error=%s",
        label, elapsed, short_url, _key_error_line(err_text))
    if err_text.strip():
        logger.warning(
            "yt-dlp extract stderr (client=%s, last %d chars): %s",
            label, _STDERR_LOG_MAX, err_text[-_STDERR_LOG_MAX:])
    raise ExtractionError(
        _friendly_message(err_text))


async def extract_info(url: str) -> dict:
    """Run `yt-dlp --dump-json` and return the raw info dict.

    The CLI prints the video's info as one JSON object on stdout
    (with --no-playlist there is exactly one, even for a playlist
    URL — only the first video is extracted). That dict is the
    same shape the yt-dlp Python library returned, so normalise()
    and the API keep working unchanged.

    YouTube's web client is flaky from datacenter IPs: it
    sometimes returns a degraded response that makes format
    selection fail ("Requested format is not available") even
    though the video exists, and from Render's IP the connection
    can hang instead of failing — with yt-dlp's default retries
    that one hung client consumed the whole 90 s budget, so the
    fallback never ran and the API returned 504 EXTRACT_TIMEOUT.
    So for YouTube the extraction is tried as a SEQUENTIAL
    per-client chain, each attempt bounded by its own timeout
    (enforced by asyncio.wait_for, which kills the subprocess)
    so a hung client is abandoned quickly and the next client
    gets its chance. The chain is deliberately SHORT — two
    attempts, 25 s total:

      1. "web,android,ios" (combined, 15 s) — the fast path:
         yt-dlp falls through the three clients internally and
         usually succeeds in ~4 s.
      2. "android" (10 s) — the most reliable single client
         locally (succeeded for both test videos in ~2 s).

    Rationale: on Render every YouTube client hangs with no
    output, so trying eight clients wasted ~65 s before the
    OmegaTech fallback ever ran. Locally a working client
    succeeds in 3–5 s and android succeeds in 2–3 s when web
    is blocked, so these two attempts cover every case that
    has ever worked. The later clients (ios, tv, web_embedded,
    web_safari, mweb, tv_embedded) have never succeeded on
    Render and are rarely needed locally — dropping them
    shortens a YouTube extract from ~90–110 s to ~27–40 s
    (native 25 s + OmegaTech resolve) without losing any
    working path. "web_music" is NOT in the chain: it never
    succeeded locally and was the slowest client (178 s to
    fail with yt-dlp defaults). Each attempt also carries the
    fail-fast flags (--socket-timeout 10, --retries 0,
    --force-ipv4 — see _extract_once), so a blocked client
    fails in seconds rather than hanging. Every YouTube
    attempt also carries --impersonate chrome (curl-cffi), so the
    request presents as a real Chrome browser instead of
    Python's default HTTP client — YouTube may be blocking on
    the TLS fingerprint. A timeout kills
    the subprocess and the next client is tried; if the budget
    is exhausted, asyncio.TimeoutError propagates (the API layer
    maps that to 504 EXTRACT_TIMEOUT). A cancellation (e.g. the
    API's own wait_for) also kills it.
    """
    from .config import KRYPT_EXTRACT_TIMEOUT_S
    from .platforms import detect_platform, rewrite_url

    # Defence in depth: the API layer validates the URL against
    # the platform registry first, but this function must never
    # hand yt-dlp an unvalidated URL even if called directly.
    try:
        platform = detect_platform(url)
    except ValueError as exc:
        raise ExtractionError("That link does not look valid.",
                              code="INVALID_URL") from exc
    if platform is None:
        raise ExtractionError(
            "That link is not from a supported platform.",
            code="UNSUPPORTED_PLATFORM")
    url = rewrite_url(platform["id"], url)

    # Player-client attempts (YouTube only — the extractor-args
    # are ignored by other extractors, so they get one attempt).
    # Each entry is (player_clients, per-attempt timeout in s).
    # YouTube gets two attempts (25 s total); see the docstring
    # for why the longer chain was dropped.
    attempts: list[tuple[str | None, float]] = (
        [("web,android,ios", 15.0), ("android", 10.0)]
        if platform["id"] == "youtube"
        else [(None, float(KRYPT_EXTRACT_TIMEOUT_S))]
    )
    deadline = time.monotonic() + KRYPT_EXTRACT_TIMEOUT_S
    last_error: ExtractionError | None = None
    for clients, cap in attempts:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            # Budget exhausted — report a timeout, not a stale
            # error from an earlier attempt.
            raise ExtractionError(
                "The platform took too long to respond. Try again.",
                code="EXTRACT_TIMEOUT")
        try:
            return await _extract_once(
                url, clients, timeout=min(cap, remaining),
                impersonate=("chrome" if platform["id"] == "youtube"
                             else None))
        except ExtractionError as exc:
            last_error = exc
            continue
        except asyncio.TimeoutError:
            # This client hung past its per-attempt cap. The
            # subprocess is already killed by _extract_once; try
            # the next client (the deadline check above stops the
            # chain when the budget is spent).
            continue
    if last_error is not None:
        if len(attempts) > 1:
            logger.warning(
                "extract chain exhausted: platform=%s attempts=%d "
                "last=%s",
                platform["id"], len(attempts), last_error.code)
        raise last_error
    if len(attempts) > 1:
        logger.warning(
            "extract chain exhausted (all timeouts): platform=%s "
            "attempts=%d",
            platform["id"], len(attempts))
    raise ExtractionError(
        "The platform took too long to respond. Try again.",
        code="EXTRACT_TIMEOUT")


def _friendly_message(raw: str) -> str:
    low = raw.lower()
    if "private" in low:
        return "This media is private. Only public content can be downloaded."
    if "login" in low or "log in" in low or "logged-in" in low or "sign in" in low:
        return "This platform requires a login for this link, so it can't be fetched."
    if "requested format is not available" in low:
        return "That quality is no longer available for this media. Try another quality."
    if "drm" in low:
        return "This video uses DRM protection and can't be downloaded. Try another video."
    if "ip address is blocked" in low or "ip blocked" in low:
        return "This platform blocked the server's IP address. It often blocks datacenter IPs — a different network may work."
    if "not available" in low or "unavailable" in low:
        return "This media is not available — it may have been removed."
    if "unsupported url" in low:
        return "This link isn't supported by the extractor."
    if "timed out" in low or "timeout" in low:
        return "The platform took too long to respond. Try again."
    if "certificate verify failed" in low or "ssl" in low and "certificate" in low:
        return "The secure connection to the platform could not be verified. Check your network and try again."
    if "404" in low:
        return "Nothing was found at this link (404)."
    if "age" in low and ("confirm your age" in low or "age gate" in low or "age-restricted" in low or "age restricted" in low):
        return "This video is age-restricted and can't be fetched without a login."
    return "Could not read this link. Check the URL and try again."


# ---------------------------------------------------------------------------
# Normalisation — raw yt-dlp info -> the structured JSON the frontend uses
# ---------------------------------------------------------------------------

def _human_size(n: int | None) -> str | None:
    if not n:
        return None
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _best_thumbnail(info: dict) -> str | None:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    if thumbs:
        # Largest by width, prefer https.
        best = max(thumbs, key=lambda t: t.get("width") or 0)
        return best.get("url")
    return None


def _is_image_format(f: dict) -> bool:
    return (
        not f.get("has_drm")
        and f.get("ext") in _IMAGE_EXTS
        and (f.get("vcodec") in (None, "none"))
        and (f.get("acodec") in (None, "none"))
    )


def _is_video_format(f: dict) -> bool:
    return (
        not f.get("has_drm")
        and f.get("vcodec") not in (None, "none")
        and f.get("ext") in _VIDEO_EXTS
    )


def _video_formats(info: dict) -> list[dict]:
    """Curated video quality options from a raw format list.

    Keeps one combined (audio+video) MP4 per height plus a
    "Best quality" merged option, instead of dumping dozens of
    near-identical raw formats on the user.
    """
    formats = [f for f in (info.get("formats") or []) if _is_video_format(f)]
    if not formats:
        return []
    by_height: dict[int, dict] = {}
    for f in formats:
        height = f.get("height")
        if not height:
            continue
        # Prefer combined mp4 (has audio) over video-only at same height.
        current = by_height.get(height)
        if current is None:
            by_height[height] = f
        elif current.get("acodec") in (None, "none") and f.get("acodec") not in (None, "none"):
            by_height[height] = f
        elif f.get("ext") == "mp4" and current.get("ext") != "mp4":
            by_height[height] = f

    out: list[dict] = []
    for height in sorted(by_height, reverse=True):
        f = by_height[height]
        size = f.get("filesize") or f.get("filesize_approx")
        out.append({
            "id": f["format_id"],
            "label": f"{height}p",
            "ext": "mp4",
            "type": "video",
            "width": f.get("width"),
            "height": height,
            "filesize": size,
            "filesizeLabel": _human_size(size),
        })

    # "Best quality" — merged best video + best audio, as MP4.
    out.insert(0, {
        "id": "best",
        "label": "Best quality",
        "ext": "mp4",
        "type": "video",
        "width": None,
        "height": None,
        "filesize": None,
        "filesizeLabel": None,
    })

    # Audio-only option.
    audio = [f for f in (info.get("formats") or [])
             if f.get("vcodec") in (None, "none")
             and f.get("acodec") not in (None, "none")]
    if audio:
        best_audio = max(audio, key=lambda f: f.get("abr") or 0)
        size = best_audio.get("filesize") or best_audio.get("filesize_approx")
        out.append({
            "id": "audio",
            "label": "Audio only (MP3)",
            "ext": "mp3",
            "type": "audio",
            "width": None,
            "height": None,
            "filesize": size,
            "filesizeLabel": _human_size(size),
        })
    return out


def _image_formats(info: dict) -> list[dict]:
    formats = [f for f in (info.get("formats") or []) if _is_image_format(f)]
    seen: dict[int, dict] = {}
    for f in formats:
        width = f.get("width") or 0
        if width not in seen:
            seen[width] = f
    out: list[dict] = []
    for width in sorted(seen, reverse=True):
        f = seen[width]
        size = f.get("filesize") or f.get("filesize_approx")
        out.append({
            "id": f["format_id"],
            "label": f"{width}×{f.get('height')}" if f.get("height") else "Original",
            "ext": f.get("ext", "jpg"),
            "type": "image",
            "width": width,
            "height": f.get("height"),
            "filesize": size,
            "filesizeLabel": _human_size(size),
        })
    if out:
        out[0]["label"] = "Original quality"
        return out
    # Direct image URL: yt-dlp's generic extractor returns a single
    # top-level media entry and NO "formats" list (ext + direct url,
    # no codecs). Without this fallback such an image is reported
    # as having no media at all.
    if (
        info.get("ext") in _IMAGE_EXTS
        and info.get("vcodec") in (None, "none")
        and info.get("acodec") in (None, "none")
        and info.get("url")
    ):
        size = info.get("filesize") or info.get("filesize_approx")
        out.append({
            "id": info.get("format_id") or "0",
            "label": "Original quality",
            "ext": info.get("ext", "jpg"),
            "type": "image",
            "width": info.get("width"),
            "height": info.get("height"),
            "filesize": size,
            "filesizeLabel": _human_size(size),
        })
    return out


def _normalise_item(info: dict) -> dict:
    video_formats = _video_formats(info)
    image_formats = _image_formats(info)
    if video_formats and image_formats:
        media_type = "mixed"
    elif video_formats:
        media_type = "video"
    elif image_formats:
        media_type = "image"
    else:
        # No usable formats at all — e.g. a text-only post.
        media_type = "none"
    return {
        "id": info.get("id") or "0",
        "title": info.get("title") or "Untitled media",
        "thumbnail": _best_thumbnail(info),
        "duration": info.get("duration"),
        "mediaType": media_type,
        "formats": video_formats + image_formats,
    }


def normalise(url: str, platform_id: str, info: dict) -> dict:
    """Turn raw yt-dlp info into the structured API response."""
    platform = PLATFORMS[platform_id]
    entries = info.get("entries")
    if info.get("_type") == "playlist" and entries:
        items = [_normalise_item(e) for e in entries if isinstance(e, dict)]
        items = [i for i in items if i["formats"]]
    else:
        items = [_normalise_item(info)]

    items = [i for i in items if i["formats"]]
    if not items:
        raise ExtractionError(
            "No downloadable media was found at this link.",
            code="NO_MEDIA_FOUND",
        )

    media_types = {i["mediaType"] for i in items}
    media_type = "mixed" if len(media_types) > 1 else items[0]["mediaType"]
    return {
        "platform": platform_id,
        "platformLabel": platform["label"],
        "url": url,
        "title": info.get("title") or items[0]["title"],
        "uploader": info.get("uploader"),
        "duration": info.get("duration"),
        "thumbnail": _best_thumbnail(info) or items[0]["thumbnail"],
        "mediaType": media_type,
        "items": items,
    }
