"""Central registry for download temp directories.

Every krypt-dl-* directory created by the downloader is
registered here at creation. The janitor (see krypt/app.py)
deletes registered dirs older than the temp TTL, and also
sweeps unregistered krypt-dl-* dirs (e.g. from before a
restart) as a fallback — so a temp dir is never orphaned
just because the request that created it died.

Ownership rules:
  - download_media registers its dir on creation.
  - On any exception it removes the dir itself (try/finally)
    and unregisters it.
  - On success the dir stays registered: the caller owns
    cleanup (BackgroundTask after serving) and the janitor
    is the backstop. cleanup_file() unregisters after deleting.
  - Job files are different: the job store takes ownership
    (unregister at handover) and deletes the file when the
    job expires or after it is served — so the temp janitor
    cannot delete a live job's file early.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()
_REGISTERED: dict[str, float] = {}  # path -> created epoch seconds


def register_temp_dir(path: Path) -> None:
    with _LOCK:
        _REGISTERED[str(path)] = time.time()


def unregister_temp_dir(path: Path) -> None:
    with _LOCK:
        _REGISTERED.pop(str(path), None)


def registered_dirs() -> list[str]:
    with _LOCK:
        return list(_REGISTERED)


def _remove_dir(path: Path) -> bool:
    """Delete a temp dir and everything in it. True if removed."""
    try:
        if not path.is_dir():
            return False
        shutil.rmtree(path, ignore_errors=True)
        return not path.exists()
    except OSError:
        return False


def purge_temp_dirs(ttl_seconds: int) -> dict[str, int]:
    """Delete registered dirs older than ttl_seconds, plus any
    unregistered krypt-dl-* dirs older than ttl_seconds (the
    glob fallback for dirs from before a restart). Returns
    counts: {"registered": n, "unregistered": n}."""
    now = time.time()
    removed_registered = 0
    removed_unregistered = 0

    with _LOCK:
        stale = [p for p, created in _REGISTERED.items()
                 if now - created > ttl_seconds]
        for p in stale:
            del _REGISTERED[p]
    for p in stale:
        if _remove_dir(Path(p)):
            removed_registered += 1

    tmp = Path(tempfile.gettempdir())
    try:
        candidates = list(tmp.glob("krypt-dl-*"))
    except OSError:
        candidates = []
    for d in candidates:
        if str(d) in _REGISTERED:
            continue  # young registered dir — janitor handles it later
        try:
            if d.is_dir() and now - d.stat().st_mtime > ttl_seconds:
                if _remove_dir(d):
                    removed_unregistered += 1
        except OSError:
            continue
    return {"registered": removed_registered,
            "unregistered": removed_unregistered}


def temp_free_mb() -> int:
    """Free space (MB) on the temp filesystem."""
    try:
        return shutil.disk_usage(tempfile.gettempdir()).free // (1024 * 1024)
    except OSError:
        return 0


def temp_dir_writable() -> bool:
    """True if a file can be created and deleted in the temp dir."""
    try:
        probe = Path(tempfile.mkdtemp(prefix="krypt-probe-"))
        probe.rmdir()
        return True
    except OSError:
        return False
