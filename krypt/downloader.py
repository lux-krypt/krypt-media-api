"""Downloading for KRYPT MEDIA DOWNLOADER.

Downloads the chosen format to a temporary file with yt-dlp (and
FFmpeg for merging/converting), streams it to the user, then deletes
it. Nothing is kept on disk after the response finishes.

The download strategy follows the user's Termux reference
(`download_video`): a chain of format fallbacks, tried in order
until one produces a file. The reference used the yt-dlp CLI; this
module uses yt-dlp's Python library instead (same engine, same
format strings), which keeps the sandbox TLS fix (`no-certifi`)
and avoids subprocess path issues on serverless.

Limits (honest, documented in README.md):
  - MAX_BYTES (KRYPT_MAX_DOWNLOAD_MB, default 400 MB) — enforced
    with yt-dlp's max_filesize (aborts early) and a post-download
    size check.
  - DOWNLOAD_TIMEOUT (KRYPT_DOWNLOAD_TIMEOUT_S, default 600 s) —
    serverless cannot run large downloads; the Docker worker can.
"""

from __future__ import annotations

import mimetypes
import os
import re
import tempfile
from pathlib import Path

import yt_dlp

from . import config
from .extractor import ExtractionError, _friendly_message, ffmpeg_path
from .tempstore import register_temp_dir, unregister_temp_dir

MAX_BYTES = config.MAX_BYTES
DOWNLOAD_TIMEOUT = config.KRYPT_DOWNLOAD_TIMEOUT_S  # seconds, worker deployments

# The reference format fallback chain from the user's Termux script
# (download_video), verbatim and in order. Each string is tried
# until one produces a file.
FALLBACK_FORMATS = [
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    "best[ext=mp4]/best",
    "bestvideo+bestaudio/best",
    "best",
]

_AUDIO_POSTPROCESSORS = [{
    "key": "FFmpegExtractAudio",
    "preferredcodec": "mp3",
    "preferredquality": "192",
}]


def sanitize_filename(name: str, ext: str) -> str:
    """A safe, human-readable filename from a media title."""
    base = re.sub(r"[^\w\s\-\.]", "", name or "", flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip(" .")[:80] or "krypt-media"
    ext = (ext or "mp4").lstrip(".").lower()
    if not base.lower().endswith("." + ext):
        base = f"{base}.{ext}"
    return base


def build_format_chain(format_id: str) -> list[tuple[str, dict]]:
    """Build the ordered (format string, extra opts) attempts for a
    download, following the Termux reference's fallback chain.

    - "best"   -> exactly the reference's four format strings.
    - "audio"  -> best audio, converted to MP3.
    - concrete -> "<id>+ba/b", "<id>", then the four fallbacks, so
      a stale or unavailable quality falls back to a real download
      instead of failing outright.
    """
    if format_id == "best":
        return [(fmt, {"merge_output_format": "mp4"})
                for fmt in FALLBACK_FORMATS]
    if format_id == "audio":
        return [
            ("ba/b", {"postprocessors": _AUDIO_POSTPROCESSORS}),
            ("bestaudio/best", {"postprocessors": _AUDIO_POSTPROCESSORS}),
        ]
    chain: list[tuple[str, dict]] = [
        (f"{format_id}+ba/b", {"merge_output_format": "mp4"}),
        (f"{format_id}", {"merge_output_format": "mp4"}),
    ]
    chain.extend((fmt, {"merge_output_format": "mp4"})
                 for fmt in FALLBACK_FORMATS)
    return chain


# A format id reaches yt-dlp's format selector, so it is
# whitelisted here as well as at the API layer: yt-dlp format ids
# are alphanumerics, dash, underscore and plus; "best" and "audio"
# are the special values.
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,64}$")


def _base_opts(tmpdir: Path, on_progress=None) -> dict:
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        # Slow/flaky networks stall fragments; retry generously
        # instead of failing a download that is mostly done.
        "retries": 10,
        "fragment_retries": 10,
        "noprogress": True,
        # Skip DRM-protected formats and fall back to the next best.
        "check_formats": True,
        # Abort a single file that would exceed the size cap, rather
        # than downloading it fully and rejecting it afterwards.
        "max_filesize": MAX_BYTES,
        "outtmpl": str(tmpdir / "%(id)s.%(ext)s"),
        "ffmpeg_location": ffmpeg_path(),
        "restrictfilenames": False,
        # Verify TLS against the OS trust store (see extractor).
        "compat_opts": {"no-certifi"},
        # Same YouTube player-client fallback as the extractor:
        # the download re-extracts the video, so it needs the same
        # resilient clients or it fails the same way on Render.
        "extractor_args": {"youtube": {"player_client": ["web", "android", "ios"]}},
    }
    if on_progress is not None:
        opts["progress_hooks"] = [on_progress]
    return opts


def _newest_file(tmpdir: Path) -> Path | None:
    """Newest finished file in the temp dir, like the reference's
    glob of *.mp4 sorted by mtime — but any finished media file
    counts (images are .jpg/.png/.webp, audio is .mp3). Partial
    downloads (.part/.ytdl/.temp) are ignored."""
    files = [
        p for p in tmpdir.iterdir()
        if p.is_file() and p.suffix.lower() not in (".part", ".ytdl", ".temp")
    ]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def download_media(
    url: str,
    format_id: str,
    title_hint: str = "",
    on_progress=None,
) -> tuple[Path, str, str, int]:
    """Download one format to a temp file.

    Tries the format chain from build_format_chain() in order and
    returns the first file produced. If every attempt fails, raises
    ExtractionError with the last attempt's friendly message.

    on_progress (optional) is a yt-dlp progress-hook callable,
    called with the hook dict for each progress update — used by
    background jobs to report percent complete.

    Returns (path, filename, mime_type, size_bytes). The caller
    owns cleanup: delete the file (and its temp dir) after serving
    it. The temp dir is registered with the janitor as a backstop;
    on ANY exception the dir is removed here before re-raising,
    so a failed or interrupted download never leaves a temp dir.
    """
    from .platforms import detect_platform, rewrite_url

    # Defence in depth: the API layer validates the URL against
    # the platform registry first, but this function must never
    # hand yt-dlp an unvalidated URL even if called directly —
    # yt-dlp would otherwise fetch any host the caller names.
    if not FORMAT_ID_RE.match(format_id or ""):
        raise ExtractionError("That quality option is not valid.",
                              code="INVALID_FORMAT")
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

    chain = build_format_chain(format_id)
    tmpdir = Path(tempfile.mkdtemp(prefix="krypt-dl-"))
    register_temp_dir(tmpdir)
    try:
        last_error: Exception | None = None
        info: dict | None = None
        path: Path | None = None

        for selector, extras in chain:
            opts = _base_opts(tmpdir, on_progress=on_progress)
            opts["format"] = selector
            opts.update({k: v for k, v in extras.items() if v is not None})
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            except Exception as exc:  # noqa: BLE001 - try next fallback
                last_error = exc
                continue
            path = _newest_file(tmpdir)
            if path is not None:
                break
            # yt-dlp reported success but produced no file — treat this
            # attempt as failed and try the next format.
            last_error = Exception("The download produced no file.")

        if path is None:
            if last_error is not None:
                raise ExtractionError(_friendly_message(str(last_error))) from last_error
            raise ExtractionError("The download produced no file.", code="DOWNLOAD_EMPTY")

        size = path.stat().st_size
        if size > MAX_BYTES:
            raise ExtractionError(
                "This file is too large to download through the server "
                f"(over {MAX_BYTES // (1024 * 1024)} MB).",
                code="TOO_LARGE",
            )
        if size == 0:
            raise ExtractionError("The download produced an empty file.", code="DOWNLOAD_EMPTY")

        title = (info or {}).get("title") or title_hint or "krypt-media"
        ext = path.suffix.lstrip(".") or "mp4"
        filename = sanitize_filename(title, ext)
        mime, _ = mimetypes.guess_type(filename)
        return path, filename, mime or "application/octet-stream", size
    except BaseException:
        # Any failure — chain exhausted, too large, empty, or an
        # unexpected error (including an interrupted request) —
        # removes the temp dir before the error propagates.
        _cleanup_dir(tmpdir)
        unregister_temp_dir(tmpdir)
        raise


def cleanup_file(path: Path) -> None:
    """Delete a downloaded temp file and its temp directory."""
    try:
        if path and path.exists():
            path.unlink()
        parent = path.parent if path else None
        if parent and parent.name.startswith("krypt-dl-") and parent.exists():
            try:
                parent.rmdir()
            except OSError:
                pass
    except OSError:
        pass
    finally:
        if path is not None:
            unregister_temp_dir(path.parent)


def _cleanup_dir(path: Path) -> None:
    try:
        for p in path.iterdir():
            p.unlink()
        path.rmdir()
    except OSError:
        pass
