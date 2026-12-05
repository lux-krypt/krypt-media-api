"""Extraction engine for KRYPT MEDIA DOWNLOADER.

Uses yt-dlp as a Python library (the same engine the Termux sample
uses via its CLI) to read public media metadata — title, thumbnail,
available formats — without downloading anything yet.

Only public content is ever fetched. No credentials are used, no
login is attempted, and no DRM or private-content restriction is
bypassed: when a platform refuses, yt-dlp raises and the caller
receives an honest error instead of a fabricated result.
"""

from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache

import yt_dlp

from .platforms import PLATFORMS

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


def _ydl_opts() -> dict:
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "retries": 3,
        "ffmpeg_location": ffmpeg_path(),
        # Never attempt logins or cookies; public content only.
        "cookiesfrombrowser": None,
        # Verify TLS against the OS trust store (which honours
        # SSL_CERT_FILE) instead of certifi's bundled CAs, so
        # environments with a local TLS-intercepting proxy (this
        # sandbox's egress CA) verify correctly. Verification stays
        # on — a bad cert still fails, honestly.
        "compat_opts": {"no-certifi"},
        # YouTube sometimes returns no usable player response to
        # the web client from datacenter IPs (Render), failing with
        # "Failed to extract any player response" / "No video
        # formats found". Try web first (full format set), then
        # fall back to the mobile clients, which are far less
        # likely to be blocked. Scoped to YouTube only; other
        # platforms are unaffected.
        "extractor_args": {"youtube": {"player_client": ["web", "android", "ios"]}},
    }
    return opts


def extract_info(url: str) -> dict:
    """Run yt-dlp and return the raw info dict for a URL."""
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
    try:
        with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
            return ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise ExtractionError(_friendly_message(str(exc))) from exc
    except Exception as exc:  # noqa: BLE001 - surface as honest error
        raise ExtractionError(_friendly_message(str(exc))) from exc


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
