"""Downloading for KRYPT MEDIA DOWNLOADER.

Downloads the chosen format to a temporary file with the yt-dlp
CLI (and FFmpeg for merging/converting), streams it to the user,
then deletes it. Nothing is kept on disk after the response
finishes.

The download strategy is the user's Termux reference
(`download_video`) verbatim: the yt-dlp CLI run as an async
subprocess (`asyncio.create_subprocess_exec`), a chain of format
fallbacks tried in order until one produces a file, FFmpeg MP4
merging, a per-job temp directory, and the newest generated MP4
selected by mtime. The reference used the CLI directly; this
module does the same (the previous Python-library version has
been replaced), which keeps the sandbox TLS handling
(`--compat-options no-certifi`) and avoids subprocess path
issues on serverless.

Limits (honest, documented in README.md):
  - MAX_BYTES (KRYPT_MAX_DOWNLOAD_MB, default 400 MB) — enforced
    with yt-dlp's --max-filesize (aborts early) and a
    post-download size check.
  - DOWNLOAD_TIMEOUT (KRYPT_DOWNLOAD_TIMEOUT_S, default 600 s) —
    serverless cannot run large downloads; the Docker worker can.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path

from . import config, omegatech
from .extractor import (
    ExtractionError,
    _base_cli_args,
    _friendly_message,
    _kill_proc,
    _yt_dlp_cmd,
    ffmpeg_path,
)
from .tempstore import register_temp_dir, unregister_temp_dir

logger = logging.getLogger(__name__)

MAX_BYTES = config.MAX_BYTES
DOWNLOAD_TIMEOUT = config.KRYPT_DOWNLOAD_TIMEOUT_S  # seconds, worker deployments

# Native-download stuck threshold (seconds). A native download
# reports progress (yt-dlp "[download] …%" lines) as soon as the
# file starts arriving; extraction is metadata and takes seconds
# when it works. If NO progress has been seen after this long,
# the native attempt is hung in extraction (e.g. YouTube from
# Render's datacenter IP) — abandon it and fall back to
# OmegaTech instead of burning the caller's whole 600 s budget
# on a download that will never start. Once progress HAS been
# seen the download is genuinely running, so it is waited out
# (the caller still bounds it at KRYPT_DOWNLOAD_TIMEOUT_S).
_NATIVE_STUCK_S = 120.0

# The reference format fallback chain from the user's Termux script
# (download_video), verbatim and in order. Each string is tried
# until one produces a file.
FALLBACK_FORMATS = [
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    "best[ext=mp4]/best",
    "bestvideo+bestaudio/best",
    "best",
]

def sanitize_filename(name: str, ext: str) -> str:
    """A safe, human-readable filename from a media title."""
    base = re.sub(r"[^\w\s\-\.]", "", name or "", flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip(" .")[:80] or "krypt-media"
    ext = (ext or "mp4").lstrip(".").lower()
    if not base.lower().endswith("." + ext):
        base = f"{base}.{ext}"
    return base


# Explicit MIME map for the extensions this API serves. Used
# by every endpoint that streams a file (legacy download, job
# download, media proxy) and by the downloaders that report a
# mime type. mimetypes.guess_type is NOT used: it returns None
# for .m4a on this platform, so audio came back as
# application/octet-stream. Unknown extensions fall back to
# application/octet-stream.
_MIME_FOR_EXT = {
    "mp4": "video/mp4",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
    "mov": "video/quicktime",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


def mime_for_ext(ext: str) -> str:
    """MIME type for a file extension (no leading dot)."""
    return _MIME_FOR_EXT.get((ext or "").lstrip(".").lower(),
                             "application/octet-stream")


def _native_actual_format(format_id: str, ext: str,
                          size: int) -> dict:
    """Best-effort actual-format record for a native yt-dlp
    download. yt-dlp does not report which format in the chain
    produced the file, so the quality is NOT invented: the
    record carries the requested format id, the known label
    for the special ids, the file's extension and size, and
    quality None. Callers compare the requested id to this
    record's id to detect a substitution (for native they
    always match, so no quality note is produced)."""
    if format_id == "best":
        label, kind = "Best quality", "video"
    elif format_id == "audio":
        label, kind = "Audio only (MP3)", "audio"
    else:
        label, kind = format_id, "video"
    if ext.lower() in ("mp3", "m4a", "opus", "ogg", "wav", "aac"):
        kind = "audio"
    return {
        "id": format_id,
        "label": label,
        "ext": ext.lower(),
        "type": kind,
        "quality": None,
        "width": None,
        "height": None,
        "filesize": size,
        "filesizeLabel": None,
    }


def build_format_chain(format_id: str) -> list[tuple[str, list[str]]]:
    """Build the ordered (format string, extra CLI args) attempts
    for a download, following the Termux reference's fallback chain.

    - "best"   -> exactly the reference's four format strings,
      each with `--merge-output-format mp4`.
    - "audio"  -> best audio, converted to MP3
      (`--extract-audio --audio-format mp3 --audio-quality 192K`).
    - concrete -> "<id>+ba/b", "<id>", then the four fallbacks, so
      a stale or unavailable quality falls back to a real download
      instead of failing outright.
    """
    merge = ["--merge-output-format", "mp4"]
    audio = ["--extract-audio", "--audio-format", "mp3",
             "--audio-quality", "192K"]
    if format_id == "best":
        return [(fmt, list(merge)) for fmt in FALLBACK_FORMATS]
    if format_id == "audio":
        return [
            ("ba/b", list(audio)),
            ("bestaudio/best", list(audio)),
        ]
    chain: list[tuple[str, list[str]]] = [
        (f"{format_id}+ba/b", list(merge)),
        (f"{format_id}", list(merge)),
    ]
    chain.extend((fmt, list(merge)) for fmt in FALLBACK_FORMATS)
    return chain


# A format id reaches yt-dlp's format selector, so it is
# whitelisted here as well as at the API layer: yt-dlp format ids
# are alphanumerics, dash, underscore and plus; "best" and "audio"
# are the special values.
FORMAT_ID_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,64}$")


def _download_cli_args(tmpdir: Path) -> list[str]:
    """CLI flags for a download, on top of _base_cli_args() (TLS
    + YouTube player-client fallback). Mirrors the old library
    options: socket timeout, generous retries, --check-formats
    (skip DRM formats), --max-filesize (abort early over the
    cap), --ffmpeg-location (system ffmpeg preferred, imageio
    fallback), and the bot's output template
    `%(title).80s-%(id)s.%(ext)s`. --newline makes progress
    line-based so it can be parsed for the job progress hook."""
    args = [
        "--socket-timeout", "30",
        "--retries", "10",
        "--fragment-retries", "10",
        "--check-formats",
        "--max-filesize", str(MAX_BYTES),
        "--newline",
        "-o", str(tmpdir / "%(title).80s-%(id)s.%(ext)s"),
    ]
    ffmpeg = ffmpeg_path()
    if ffmpeg:
        args += ["--ffmpeg-location", ffmpeg]
    return args


_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3,
               "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3,
               "TIB": 1024 ** 4}
_PROGRESS_RE = re.compile(
    r"\[download\]\s+([\d.]+)% of\s+~?\s*([\d.]+)\s*([KMGT]?i?B)",
    re.IGNORECASE)


def _parse_progress_line(line: str, on_progress) -> None:
    """Feed one yt-dlp progress line to the job progress hook.
    A line looks like:
        [download]  45.2% of 10.00MiB at  1.23MiB/s ETA 00:04
    The hook gets the same dict shape the yt-dlp library used
    (status / downloaded_bytes / total_bytes), so the job
    progress reporting in krypt/app.py is unchanged."""
    if on_progress is None:
        return
    m = _PROGRESS_RE.search(line)
    if not m:
        return
    try:
        pct = float(m.group(1))
        total = float(m.group(2)) * _SIZE_UNITS[m.group(3).upper()]
    except (ValueError, KeyError):
        return
    downloaded = int(pct / 100.0 * total)
    on_progress({
        "status": "downloading",
        "downloaded_bytes": downloaded,
        "total_bytes": int(total),
        "total_bytes_estimate": int(total),
    })


async def _run_ytdlp_cli(cmd: list[str], on_progress=None) -> tuple[int, str]:
    """Run one yt-dlp CLI invocation as an async subprocess and
    return (returncode, stderr text). Progress lines on stderr
    are parsed live for the job progress hook; the rest of
    stderr is accumulated (capped) for the error message when
    the command fails. Stdout is drained so a chatty command
    cannot block on a full pipe. On cancellation (timeout) the
    subprocess is killed before the error propagates."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stderr_lines: list[str] = []

    async def _drain_stdout() -> None:
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
        except (asyncio.CancelledError, ValueError):
            pass

    async def _read_stderr() -> None:
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode(errors="ignore")
                if len(stderr_lines) < 200:
                    stderr_lines.append(text)
                _parse_progress_line(text, on_progress)
        except (asyncio.CancelledError, ValueError):
            pass

    try:
        await asyncio.gather(
            _drain_stdout(), _read_stderr(), proc.wait())
    except asyncio.CancelledError:
        _kill_proc(proc)
        raise
    return proc.returncode or 0, "".join(stderr_lines)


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


async def _download_native(
    url: str,
    format_id: str,
    title_hint: str = "",
    on_progress=None,
) -> tuple[Path, str, str, int, dict]:
    """The native yt-dlp download (the bot's `download_video()`
    shape, as an async subprocess). See download_media() for the
    full contract — this is the native attempt only; the
    OmegaTech fallback lives in download_media(). Returns
    (path, filename, mime_type, size_bytes, actual_format),
    where actual_format is the best-effort record from
    _native_actual_format (requested id + known label; the
    quality is not invented)."""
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
        last_error: str | None = None
        path: Path | None = None

        for selector, cli_args in chain:
            cmd = (
                _yt_dlp_cmd()
                + _base_cli_args()
                + ["-f", selector]
                + cli_args
                + _download_cli_args(tmpdir)
                + [url]
            )
            try:
                returncode, stderr = await _run_ytdlp_cli(
                    cmd, on_progress=on_progress)
            except asyncio.CancelledError:
                # Timeout / job cancelled: the subprocess is
                # already killed by _run_ytdlp_cli; propagate so
                # the caller maps it to DOWNLOAD_TIMEOUT.
                raise
            if returncode != 0:
                last_error = stderr
                continue
            path = _newest_file(tmpdir)
            if path is not None:
                break
            # yt-dlp exited 0 but produced no file — treat this
            # attempt as failed and try the next format.
            last_error = "The download produced no file."

        if path is None:
            if last_error:
                raise ExtractionError(_friendly_message(last_error))
            raise ExtractionError("The download produced no file.",
                                  code="DOWNLOAD_EMPTY")

        size = path.stat().st_size
        if size > MAX_BYTES:
            raise ExtractionError(
                "This file is too large to download through the server "
                f"(over {MAX_BYTES // (1024 * 1024)} MB).",
                code="TOO_LARGE",
            )
        if size == 0:
            raise ExtractionError("The download produced an empty file.",
                                  code="DOWNLOAD_EMPTY")

        if on_progress is not None:
            on_progress({"status": "finished"})
        title = title_hint or path.stem or "krypt-media"
        ext = path.suffix.lstrip(".") or "mp4"
        filename = sanitize_filename(title, ext)
        mime = mime_for_ext(ext)
        return (path, filename, mime, size,
                _native_actual_format(format_id, ext, size))
    except BaseException:
        # Any failure — chain exhausted, too large, empty, or an
        # unexpected error (including an interrupted request) —
        # removes the temp dir before the error propagates.
        _cleanup_dir(tmpdir)
        unregister_temp_dir(tmpdir)
        raise


async def _download_via_omegatech(
    url: str,
    format_id: str,
    title_hint: str = "",
    on_progress=None,
) -> tuple[Path, str, str, int, dict | None]:
    """Download one format through the OmegaTech fallback
    provider (omegatech.download_format re-resolves the source
    URL for a fresh provider token, then streams the file).
    Same return contract as _download_native: (path, filename,
    mime_type, size_bytes, actual_format), where actual_format
    is the format that was ACTUALLY downloaded (from
    download_format's return). The caller owns cleanup; on ANY
    exception the temp dir is removed here before re-raising."""
    tmpdir = Path(tempfile.mkdtemp(prefix="krypt-dl-"))
    register_temp_dir(tmpdir)
    try:
        actual_path, actual_format = await omegatech.download_format(
            url, format_id, str(tmpdir / "media"))
        path = Path(actual_path)
        size = path.stat().st_size
        if size > MAX_BYTES:
            raise ExtractionError(
                "This file is too large to download through the server "
                f"(over {MAX_BYTES // (1024 * 1024)} MB).",
                code="TOO_LARGE",
            )
        if size == 0:
            raise ExtractionError("The download produced an empty file.",
                                  code="DOWNLOAD_EMPTY")
        if on_progress is not None:
            on_progress({"status": "finished"})
        title = title_hint or path.stem or "krypt-media"
        ext = path.suffix.lstrip(".") or "mp4"
        filename = sanitize_filename(title, ext)
        mime = mime_for_ext(ext)
        return path, filename, mime, size, actual_format
    except BaseException:
        _cleanup_dir(tmpdir)
        unregister_temp_dir(tmpdir)
        raise


async def download_media(
    url: str,
    format_id: str,
    title_hint: str = "",
    on_progress=None,
) -> tuple[Path, str, str, int, dict | None]:
    """Download one format to a temp file.

    Provider selection: native yt-dlp first, OmegaTech fallback
    second. A format id starting with "omega-" names an
    OmegaTech quality explicitly and goes straight to the
    fallback (native has no such id). Any other id ("best",
    "audio", or a concrete yt-dlp id) tries the native download
    first; when native fails — or hangs in extraction with no
    progress for _NATIVE_STUCK_S — the download is retried
    through OmegaTech, which re-resolves the URL for a fresh
    provider token. When both fail, the ORIGINAL native error
    is raised (already a user-facing message; no provider
    internals leak). The selected quality is honoured: the
    fallback downloads the exact requested OmegaTech format,
    falling back to the provider's best video only when that
    exact quality is gone on re-resolve (logged in
    omegatech.download_format; the caller can detect it by
    comparing the requested id to the returned actual format).

    Returns (path, filename, mime_type, size_bytes,
    actual_format), where actual_format is the format that was
    ACTUALLY downloaded (public-safe dict: id, label, ext,
    type, quality, filesize, ...). For native it is the
    best-effort record from _native_actual_format (requested
    id + known label; quality is not invented). The caller
    owns cleanup: delete the file (and its temp dir) after
    serving it. The temp dir is registered with the janitor as
    a backstop; on ANY exception the dir is removed here before
    re-raising, so a failed or interrupted download never
    leaves a temp dir.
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

    # An explicit OmegaTech quality never touches native.
    if format_id.startswith("omega-"):
        logger.info("download provider=omegatech url=%s format=%s "
                    "(explicit omega id)", url[:150], format_id)
        return await _download_via_omegatech(
            url, format_id, title_hint, on_progress)

    # Native first, with a stuck watchdog. The progress hook
    # records whether yt-dlp has started downloading; extraction
    # produces no progress lines, so "no progress for
    # _NATIVE_STUCK_S" means the native attempt is hung.
    state = {"saw_progress": False}

    def _hook(d: dict) -> None:
        state["saw_progress"] = True
        if on_progress is not None:
            on_progress(d)

    task = asyncio.create_task(
        _download_native(url, format_id, title_hint, _hook))
    native_error: ExtractionError | None = None
    try:
        return await asyncio.wait_for(
            asyncio.shield(task), timeout=_NATIVE_STUCK_S)
    except asyncio.TimeoutError:
        if state["saw_progress"]:
            # Genuinely downloading — wait it out (the caller
            # still bounds the whole download at
            # KRYPT_DOWNLOAD_TIMEOUT_S).
            try:
                return await task
            except ExtractionError as exc:
                native_error = exc
        else:
            task.cancel()
            with suppress(asyncio.CancelledError, ExtractionError):
                await task
            native_error = ExtractionError(
                "The platform took too long to respond. Try again.",
                code="EXTRACT_TIMEOUT")
    except asyncio.CancelledError:
        task.cancel()
        raise
    except ExtractionError as exc:
        native_error = exc

    # Native failed or hung: fall back to OmegaTech.
    logger.info(
        "download provider=native url=%s format=%s outcome=failed "
        "(%s) — falling back to omegatech",
        url[:150], format_id,
        native_error.code if native_error else "unknown")
    try:
        return await _download_via_omegatech(
            url, format_id, title_hint, on_progress)
    except ExtractionError:
        # Both failed: the native error is the user-facing one
        # (no provider internals).
        raise native_error from None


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
