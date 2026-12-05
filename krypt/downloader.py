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
import mimetypes
import os
import re
import tempfile
from pathlib import Path

from . import config
from .extractor import (
    ExtractionError,
    _base_cli_args,
    _friendly_message,
    _kill_proc,
    _yt_dlp_cmd,
    ffmpeg_path,
)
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

def sanitize_filename(name: str, ext: str) -> str:
    """A safe, human-readable filename from a media title."""
    base = re.sub(r"[^\w\s\-\.]", "", name or "", flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip(" .")[:80] or "krypt-media"
    ext = (ext or "mp4").lstrip(".").lower()
    if not base.lower().endswith("." + ext):
        base = f"{base}.{ext}"
    return base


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


async def download_media(
    url: str,
    format_id: str,
    title_hint: str = "",
    on_progress=None,
) -> tuple[Path, str, str, int]:
    """Download one format to a temp file.

    The bot's `download_video()` shape, as an async subprocess:
    `yt-dlp -f <fmt> --merge-output-format mp4 --no-playlist
    --no-warnings -o <tmpdir>/%(title).80s-%(id)s.%(ext)s <url>`,
    trying the format chain from build_format_chain() in order
    until one returns exit code 0 AND produces a file, then
    returning the newest file in the temp dir (by mtime).

    on_progress (optional) is a progress-hook callable, called
    with a hook dict for each progress update — used by
    background jobs to report percent complete. It receives the
    same dict shape the yt-dlp library used.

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
