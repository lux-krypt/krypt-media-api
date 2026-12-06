"""Background download jobs (in-memory).

POST /api/jobs creates a job; a background asyncio task runs the
download (via krypt.downloader.download_media, in a thread) and
the frontend polls GET /api/jobs/{id} until the job is done, then
fetches GET /api/jobs/{id}/download.

Job store: plain dict, capped at MAX_JOBS (oldest evicted first,
its file deleted). Jobs expire after KRYPT_JOB_TTL_SECONDS; the
janitor purges expired jobs and deletes their files. A job's file
is also deleted after it has been served once — whichever comes
first. Double-deletion is guarded with exists-checks.

Statuses: queued | working | done | error.
Stages (while working): extracting | downloading.
"""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path

from . import config

_LOCK = threading.Lock()
_JOBS: dict[str, dict] = {}


def _now() -> float:
    return time.time()


def create_job(url: str, format_id: str, title: str) -> dict:
    """Create a queued job, evicting the oldest if at capacity."""
    # Full uuid4 hex (122 bits of entropy) — job IDs must be
    # unguessable; there is no list endpoint and no auth, so the
    # random ID is the only thing stopping job enumeration.
    job_id = uuid.uuid4().hex
    job = {
        "jobId": job_id,
        "status": "queued",
        "stage": "extracting",
        "progress": 0,
        "title": title or "",
        "url": url,
        "formatId": format_id,
        # Quality reporting (Fix 2): the format id the job was
        # created with, the format that was ACTUALLY downloaded
        # (public-safe dict, or None while not done), and a
        # human-readable note when they differ. Set by the job
        # worker when the download completes.
        "requestedFormatId": format_id,
        "downloadedFormat": None,
        "qualityNote": None,
        "error": None,
        "errorCode": None,
        "downloadUrl": None,
        "filename": None,
        "file": None,          # Path to the downloaded file (internal)
        "createdAt": _now(),
        "updatedAt": _now(),
    }
    with _LOCK:
        while len(_JOBS) >= config.MAX_JOBS:
            oldest = min(_JOBS.values(), key=lambda j: j["createdAt"])
            _remove_job_locked(oldest["jobId"])
        _JOBS[job_id] = job
    return job


def get_job(job_id: str) -> dict | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job is not None else None


def update_job(job_id: str, **fields) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        job.update(fields)
        job["updatedAt"] = _now()


def set_file(job_id: str, path: Path, filename: str) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        job["file"] = path
        job["filename"] = filename
        job["downloadUrl"] = f"/api/jobs/{job_id}/download"
        job["updatedAt"] = _now()


def _delete_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
        parent = path.parent
        if parent.name.startswith("krypt-dl-") and parent.exists():
            try:
                parent.rmdir()
            except OSError:
                pass
    except OSError:
        pass


def _remove_job_locked(job_id: str) -> None:
    job = _JOBS.pop(job_id, None)
    if job is not None:
        _delete_file(job.get("file"))


def remove_job(job_id: str) -> bool:
    """Delete a job and its file. True if the job existed."""
    with _LOCK:
        if job_id not in _JOBS:
            return False
        _remove_job_locked(job_id)
        return True


def delete_job_file(job_id: str) -> bool:
    """Delete a job's file (after serving) but keep the record.
    True if a file was deleted."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is None or job.get("file") is None:
            return False
        _delete_file(job["file"])
        job["file"] = None
        job["downloadUrl"] = None
        return True


def job_counts() -> dict:
    with _LOCK:
        counts = {"total": len(_JOBS), "queued": 0, "working": 0,
                  "done": 0, "error": 0}
        for job in _JOBS.values():
            if job["status"] in counts:
                counts[job["status"]] += 1
        return counts


def purge_expired_jobs(ttl_seconds: int) -> int:
    """Delete jobs older than ttl_seconds (with their files).
    Jobs still 'working' are never purged — a download can
    outlast a short TTL, and purging it mid-flight would 404 a
    download that is still running (observed in testing when a
    short TTL raced a slow download). Once a job reaches a
    terminal state (done/error) the TTL applies from creation.
    Returns the number purged."""
    now = _now()
    purged = 0
    with _LOCK:
        expired = [jid for jid, job in _JOBS.items()
                   if job["status"] != "working"
                   and now - job["createdAt"] > ttl_seconds]
        for jid in expired:
            _remove_job_locked(jid)
            purged += 1
    return purged


def public_job(job: dict) -> dict:
    """The JSON view served by GET /api/jobs/{id} — no file paths.
    Includes the requested format id and, once done, the format
    that was actually downloaded (plus a quality note when the
    two differ, so a substitution is never silent)."""
    out = {
        "jobId": job["jobId"],
        "status": job["status"],
        "progress": job.get("progress", 0),
        "title": job.get("title") or "",
        "error": job.get("error"),
        "requestedFormatId": job.get("requestedFormatId")
                              or job.get("formatId"),
        "downloadedFormat": job.get("downloadedFormat"),
    }
    if job.get("qualityNote"):
        out["qualityNote"] = job["qualityNote"]
    if job["status"] == "working":
        out["stage"] = job.get("stage", "downloading")
    if job.get("downloadUrl"):
        out["downloadUrl"] = job["downloadUrl"]
    return out
