"""Live extraction tests for KRYPT MEDIA DOWNLOADER.

Run with:  RUN_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_live.py -v
Skipped by default (needs network + real platform access).

Each case asserts the real behaviour: a working platform returns
real media; a failing platform must fail with an honest error, never
a fabricated result. Update krypt/platforms.py `status` from the
outcomes recorded here.
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest

# The sandbox /tmp is only 512 MB, below the default 1024 MB disk
# guard (KRYPT_MIN_FREE_MB) — downloads would answer 507 there.
# Lower the guard for live tests unless the operator set it
# explicitly. Must run before any krypt.* import (config reads
# the environment at import time).
os.environ.setdefault("KRYPT_MIN_FREE_MB", "100")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


RUN_LIVE = os.environ.get("RUN_LIVE_TESTS") == "1"

pytestmark = pytest.mark.skipif(not RUN_LIVE, reason="live tests off")

from krypt.extractor import ExtractionError, extract_info, normalise  # noqa: E402
from krypt.platforms import detect_platform  # noqa: E402

# Public sample URLs — only ones verified to exist. The other
# platforms (X, Reddit, Instagram, Facebook, Pinterest, Snapchat)
# need a real public post URL to test; add one here when available
# instead of inventing an ID.
#
# Dailymotion is deliberately NOT in CASES: its extractor needs
# browser impersonation (curl-cffi is installed), but the connection
# is closed from this sandbox even with certificate verification
# disabled, so it cannot be verified here. Do not add it back
# without a real successful extraction.
CASES = [
    ("youtube", "https://www.youtube.com/watch?v=jNQXAC9IVRw", "video"),
    ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "video"),
    ("vimeo", "https://vimeo.com/76979871", "video"),
]

# Platforms whose extraction is expected to fail honestly in this
# sandbox (e.g. TikTok blocks this datacenter IP). The test passes
# only when the failure is a real ExtractionError with a clear
# message — never a fabricated result.
EXPECTED_FAIL = [
    ("tiktok", "https://www.tiktok.com/@charlidamelio/video/7199302654904862978",
     "blocked the server's IP address"),
]


@pytest.mark.parametrize("platform_id,url,media", CASES)
def test_live_extract(platform_id, url, media):
    entry = detect_platform(url)
    assert entry is not None and entry["id"] == platform_id
    try:
        info = asyncio.run(extract_info(url))
    except ExtractionError as exc:
        pytest.fail(f"{platform_id}: extraction failed honestly — {exc.message}")
    out = normalise(url, platform_id, info)
    assert out["platform"] == platform_id
    assert out["items"], f"{platform_id}: no items"
    assert out["items"][0]["formats"], f"{platform_id}: no formats"
    print(f"\n[{platform_id}] OK title={out['title'][:60]!r} "
          f"media={out['mediaType']} formats={len(out['items'][0]['formats'])}")


@pytest.mark.parametrize("platform_id,url,needle", EXPECTED_FAIL)
def test_live_extract_fails_honestly(platform_id, url, needle):
    entry = detect_platform(url)
    assert entry is not None and entry["id"] == platform_id
    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(extract_info(url))
    assert needle in excinfo.value.message, excinfo.value.message
    print(f"\n[{platform_id}] honest failure: {excinfo.value.message}")


def test_live_download_best_uses_fallback_chain():
    """'Me at the zoo' (19 s) via the Termux-style fallback chain:
    the first format string must produce a real MP4, and the temp
    dir must be cleaned up afterwards."""
    from krypt.downloader import cleanup_file, download_media

    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    path, filename, mime, size = asyncio.run(
        download_media(url, "best", "Me at the zoo"))
    try:
        assert path.suffix.lower() == ".mp4", path
        assert mime == "video/mp4", mime
        assert size > 10_000, size
        with open(path, "rb") as fh:
            assert fh.read(12)[4:8] == b"ftyp", "not an MP4 (missing ftyp box)"
        print(f"\n[youtube download] OK {filename} {size} bytes")
    finally:
        cleanup_file(path)
        assert not path.exists()
        assert not path.parent.exists(), "temp dir not cleaned"


def test_live_download_stale_format_falls_back():
    """A format id that does not exist for the video must fall back
    through the chain to a real download — or fail honestly if every
    attempt fails."""
    from krypt.downloader import cleanup_file, download_media

    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    try:
        path, filename, mime, size = asyncio.run(
            download_media(url, "99999", "Me at the zoo"))
    except ExtractionError as exc:
        print(f"\n[stale format] honest failure after chain exhausted: {exc.message}")
        return
    try:
        assert path.suffix.lower() == ".mp4", path
        assert size > 10_000, size
        print(f"\n[stale format] fell back OK {filename} {size} bytes")
    finally:
        cleanup_file(path)
        assert not path.exists()


def test_live_download_quality_lowest():
    """Quality selection: pick the lowest concrete video quality
    from the extract output and download it through the API — a
    valid MP4, temp cleaned afterwards. The concrete height
    varies with the player client YouTube serves (web returns
    the full set including 144p; the android fallback returns
    only 240p for this video), so the test takes the lowest
    available height instead of hardcoding 144p. What it proves
    is unchanged: a specific format id can be selected and
    downloaded, not just "best"."""
    import tempfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    from krypt.app import app

    url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    with TestClient(app) as client:
        ex = client.post("/api/extract", json={"url": url})
        assert ex.status_code == 200, ex.text
        formats = ex.json()["items"][0]["formats"]
        concrete = [f for f in formats
                    if f["type"] == "video" and f["id"] not in ("best",)]
        assert concrete, f"no concrete video formats in {formats}"
        lowest = min(concrete, key=lambda f: f["height"] or 0)
        before = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
        r = client.get("/api/download", params={
            "url": url, "formatId": lowest["id"], "title": "Me at the zoo",
        })
        assert r.status_code == 200, r.text
        assert len(r.content) > 10_000, len(r.content)
        assert r.content[4:8] == b"ftyp", "not an MP4 (missing ftyp box)"
        print(f"\n[quality {lowest['label']}] OK format {lowest['id']} "
              f"{len(r.content)} bytes")
        after = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
        assert after <= before, f"temp dirs leaked: {after - before}"


def test_live_failed_download_cleans_temp():
    """A download whose format chain is exhausted (nonexistent
    video) must fail honestly AND leave no temp dir behind."""
    import tempfile
    from pathlib import Path

    from fastapi.testclient import TestClient

    from krypt.app import app

    before = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
    with TestClient(app) as client:
        r = client.get("/api/download", params={
            "url": "https://www.youtube.com/watch?v=xxxxxxxxxxx",
            "formatId": "best",
            "title": "does not exist",
        })
        assert r.status_code == 502, r.text
        print(f"\n[failed download] honest error: "
              f"{r.json()['error']['message']}")
    after = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
    assert after <= before, f"temp dirs leaked: {after - before}"


def test_live_unsupported_url():
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    r = client.post("/api/extract",
                    json={"url": "https://example.com/video/1"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNSUPPORTED_PLATFORM"


def test_live_job_flow_end_to_end():
    """Full job flow over HTTP: POST /api/jobs -> poll
    GET /api/jobs/{id} until done -> GET /api/jobs/{id}/download
    returns a valid MP4, and the job is gone afterwards (file
    deleted after serving). Uses the 19 s 'Me at the zoo' clip."""
    import time

    from fastapi.testclient import TestClient

    from krypt.app import app

    with TestClient(app) as client:
        r = client.post("/api/jobs", json={
            "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            "formatId": "best",
            "title": "Me at the zoo",
        })
        assert r.status_code == 202, r.text
        job_id = r.json()["jobId"]
        assert r.json()["status"] == "queued"

        deadline = time.time() + 420
        status = None
        last = None
        while time.time() < deadline:
            s = client.get(f"/api/jobs/{job_id}")
            assert s.status_code == 200, s.text
            last = s.json()
            status = last["status"]
            if status in ("done", "error"):
                break
            assert status in ("queued", "working"), last
            time.sleep(5)
        assert status == "done", f"job ended {status}: {last}"

        d = client.get(f"/api/jobs/{job_id}/download")
        assert d.status_code == 200, d.text
        assert len(d.content) > 10_000, len(d.content)
        assert d.content[4:8] == b"ftyp", "not an MP4 (missing ftyp box)"
        print(f"\n[job flow] OK {job_id} {len(d.content)} bytes")

        # After serving, the file is deleted and the job is gone.
        for _ in range(10):
            gone = client.get(f"/api/jobs/{job_id}")
            if gone.status_code == 404:
                break
            time.sleep(1)
        assert gone.status_code == 404, gone.text


def test_live_legacy_download_endpoint():
    """The synchronous GET /api/download path still works (audio
    is the smallest file, so this is the fastest honest check)."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    with TestClient(app) as client:
        r = client.get("/api/download", params={
            "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            "formatId": "audio",
            "title": "Me at the zoo",
        })
        assert r.status_code == 200, r.text
        assert len(r.content) > 10_000, len(r.content)
        assert r.content[:3] == b"ID3" or r.content[0:2] == b"\xff\xfb", \
            "not an MP3"
        print(f"\n[legacy download] OK {len(r.content)} bytes")
