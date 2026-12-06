"""Unit tests for KRYPT MEDIA DOWNLOADER — detection + normalisation.

No network access. Live extraction tests live in test_live.py and
are skipped unless RUN_LIVE_TESTS=1.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent

from krypt.downloader import FALLBACK_FORMATS, build_format_chain  # noqa: E402
from krypt.extractor import _image_formats, _video_formats, normalise  # noqa: E402
from krypt.platforms import PLATFORMS, detect_platform, public_platforms  # noqa: E402

# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

DETECTION_CASES = {
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "youtube",
    "https://youtu.be/dQw4w9WgXcQ": "youtube",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ": "youtube",
    "https://www.tiktok.com/@user/video/1234567890123456789": "tiktok",
    "https://vt.tiktok.com/abcdef/": "tiktok",
    "https://www.facebook.com/watch/?v=123": "facebook",
    "https://fb.watch/abc123/": "facebook",
    "https://www.instagram.com/reel/ABC123/": "instagram",
    "https://www.instagram.com/p/ABC123/": "instagram",
    "https://x.com/user/status/1234567890": "x",
    "https://twitter.com/user/status/1234567890": "x",
    "https://www.snapchat.com/spotlight/abc": "snapchat",
    "https://www.reddit.com/r/videos/comments/abc/title/": "reddit",
    "https://redd.it/abc123": "reddit",
    "https://www.pinterest.com/pin/123456789/": "pinterest",
    "https://pin.it/abc123": "pinterest",
    "https://vimeo.com/76979871": "vimeo",
    "https://www.dailymotion.com/video/x8abc12": "dailymotion",
    "https://dai.ly/x8abc12": "dailymotion",
}


def test_detection_all_platforms():
    for url, expected in DETECTION_CASES.items():
        entry = detect_platform(url)
        assert entry is not None, f"no platform detected for {url}"
        assert entry["id"] == expected, f"{url}: got {entry['id']}, want {expected}"


def test_detection_unsupported():
    assert detect_platform("https://example.com/video/123") is None
    assert detect_platform("https://www.google.com/search?q=cat") is None


def test_detection_invalid():
    for bad in ["", "   ", "not a url", "https://", "ftp://"]:
        try:
            detect_platform(bad)
        except ValueError:
            continue
        assert False, f"expected ValueError for {bad!r}"


def test_detection_bare_host_gets_scheme():
    assert detect_platform("youtube.com/watch?v=dQw4w9WgXcQ")["id"] == "youtube"


def test_registry_has_ten_platforms():
    assert len(PLATFORMS) == 10
    assert len(public_platforms()) == 10
    for p in public_platforms():
        assert p["status"] in ("verified", "limited", "unavailable")


# ---------------------------------------------------------------------------
# Normalisation (fake yt-dlp info — no network)
# ---------------------------------------------------------------------------

FAKE_VIDEO_INFO = {
    "id": "dQw4w9WgXcQ",
    "title": "Rick Astley - Never Gonna Give You Up",
    "uploader": "Rick Astley",
    "duration": 213,
    "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
    "formats": [
        {"format_id": "137", "ext": "mp4", "vcodec": "avc1", "acodec": "none",
         "width": 1920, "height": 1080, "filesize": 50_000_000},
        {"format_id": "136", "ext": "mp4", "vcodec": "avc1", "acodec": "none",
         "width": 1280, "height": 720, "filesize": 25_000_000},
        {"format_id": "22", "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a",
         "width": 1280, "height": 720, "filesize": 28_000_000},
        {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a",
         "abr": 128, "filesize": 3_000_000},
    ],
}

FAKE_IMAGE_INFO = {
    "id": "123456789",
    "title": "A nice pin",
    "webpage_url": "https://www.pinterest.com/pin/123456789/",
    "thumbnail": "https://i.pinimg.com/236x/abc.jpg",
    "formats": [
        {"format_id": "0", "ext": "jpg", "vcodec": "none", "acodec": "none",
         "width": 1080, "height": 1350, "filesize": 400_000},
        {"format_id": "1", "ext": "jpg", "vcodec": "none", "acodec": "none",
         "width": 236, "height": 295, "filesize": 40_000},
    ],
}


def test_video_format_curation():
    fmts = _video_formats(FAKE_VIDEO_INFO)
    labels = [f["label"] for f in fmts]
    assert labels[0] == "Best quality"
    assert "1080p" in labels and "720p" in labels
    assert "Audio only (MP3)" in labels
    # One entry per height, no duplicates.
    assert labels.count("720p") == 1


def test_image_format_curation():
    fmts = _image_formats(FAKE_IMAGE_INFO)
    assert fmts[0]["label"] == "Original quality"
    assert fmts[0]["type"] == "image"
    assert len(fmts) == 2


def test_image_format_direct_url_no_formats_list():
    """yt-dlp's generic extractor returns a direct image as a
    single top-level entry with NO 'formats' list — that must
    still be recognised as one Original-quality image format."""
    info = {
        "id": "valid-xhtml10",
        "title": "valid-xhtml10",
        "ext": "png",
        "vcodec": None,
        "acodec": None,
        "url": "https://www.w3.org/Icons/valid-xhtml10.png",
        "format_id": "0",
    }
    fmts = _image_formats(info)
    assert len(fmts) == 1
    assert fmts[0]["label"] == "Original quality"
    assert fmts[0]["type"] == "image"
    assert fmts[0]["ext"] == "png"
    out = normalise("https://www.pinterest.com/pin/1", "pinterest", info)
    assert out["mediaType"] == "image"


def test_image_format_no_direct_url_stays_empty():
    """A dict with no formats and no direct image URL must not
    invent an image format."""
    assert _image_formats({"id": "1", "title": "text post"}) == []


def test_normalise_video():
    out = normalise("https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                    "youtube", FAKE_VIDEO_INFO)
    assert out["platform"] == "youtube"
    assert out["platformLabel"] == "YouTube"
    assert out["mediaType"] == "video"
    assert out["title"].startswith("Rick Astley")
    assert len(out["items"]) == 1
    assert out["items"][0]["formats"]


def test_normalise_image():
    out = normalise("https://www.pinterest.com/pin/123456789/",
                    "pinterest", FAKE_IMAGE_INFO)
    assert out["mediaType"] == "image"
    assert out["items"][0]["formats"][0]["type"] == "image"


def test_normalise_no_media_raises():
    from krypt.extractor import ExtractionError

    try:
        normalise("https://x.com/u/status/1", "x",
                  {"id": "1", "title": "text post", "formats": []})
    except ExtractionError as exc:
        assert exc.code == "NO_MEDIA_FOUND"
    else:
        raise AssertionError("expected ExtractionError for no-media info")


# ---------------------------------------------------------------------------
# Download format fallback chain (Termux reference — no network)
# ---------------------------------------------------------------------------

REFERENCE_CHAIN = [
    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    "best[ext=mp4]/best",
    "bestvideo+bestaudio/best",
    "best",
]


def test_format_chain_best_is_reference_verbatim():
    chain = build_format_chain("best")
    assert [fmt for fmt, _ in chain] == REFERENCE_CHAIN
    assert [fmt for fmt, _ in chain] == FALLBACK_FORMATS
    for _, args in chain:
        assert args == ["--merge-output-format", "mp4"]


def test_format_chain_concrete_prepends_then_falls_back():
    chain = build_format_chain("230")
    fmts = [fmt for fmt, _ in chain]
    assert fmts[0] == "230+ba/b"
    assert fmts[1] == "230"
    assert fmts[2:] == REFERENCE_CHAIN
    assert all(a == ["--merge-output-format", "mp4"] for _, a in chain)


def test_format_chain_audio():
    chain = build_format_chain("audio")
    assert chain[0][0] == "ba/b"
    assert chain[0][1] == ["--extract-audio", "--audio-format", "mp3",
                           "--audio-quality", "192K"]
    assert chain[1][0] == "bestaudio/best"
    assert chain[1][1] == ["--extract-audio", "--audio-format", "mp3",
                           "--audio-quality", "192K"]


# ---------------------------------------------------------------------------
# Configuration (env-based, krypt/config.py)
# ---------------------------------------------------------------------------

def test_config_defaults():
    import os
    from krypt import config

    # The test process sets none of these; defaults must apply.
    for var in ("KRYPT_MAX_DOWNLOAD_MB", "KRYPT_MAX_CONCURRENT_DOWNLOADS",
                "CORS_ORIGINS", "KRYPT_ENV"):
        assert var not in os.environ, var
    assert config.KRYPT_MAX_DOWNLOAD_MB == 400
    assert config.MAX_BYTES == 400 * 1024 * 1024
    assert config.KRYPT_EXTRACT_TIMEOUT_S == 90
    assert config.KRYPT_DOWNLOAD_TIMEOUT_S == 600
    assert config.KRYPT_MAX_CONCURRENT_DOWNLOADS == 2
    assert config.KRYPT_MAX_CONCURRENT_EXTRACTS == 4
    assert config.KRYPT_RATE_LIMIT_EXTRACT_PER_MIN == 20
    assert config.KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN == 5
    assert config.KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN == 180
    assert config.KRYPT_TEMP_TTL_SECONDS == 900
    assert config.KRYPT_JOB_TTL_SECONDS == 1800
    assert config.KRYPT_MIN_FREE_MB == 1024
    assert config.CORS_ORIGINS == ["*"]
    assert config.KRYPT_ENV == "production"


def test_config_env_override_subprocess():
    """Env vars change the values (checked in a fresh interpreter,
    since config reads the environment at import time)."""
    import json
    import subprocess
    import sys

    import os
    env = dict(os.environ)
    env.update({
        "KRYPT_MAX_DOWNLOAD_MB": "50",
        "KRYPT_MAX_CONCURRENT_DOWNLOADS": "3",
        "KRYPT_MIN_FREE_MB": "10",
        "CORS_ORIGINS": "https://a.example, https://b.example",
        "KRYPT_MAX_DOWNLOAD_MB_BAD": "x",
    })
    env["KRYPT_RATE_LIMIT_EXTRACT_PER_MIN"] = "abc"  # invalid -> default
    code = (
        "import json; from krypt import config; "
        "print(json.dumps({'mb': config.KRYPT_MAX_DOWNLOAD_MB, "
        "'bytes': config.MAX_BYTES, "
        "'conc': config.KRYPT_MAX_CONCURRENT_DOWNLOADS, "
        "'minfree': config.KRYPT_MIN_FREE_MB, "
        "'cors': config.CORS_ORIGINS, "
        "'extract_limit': config.KRYPT_RATE_LIMIT_EXTRACT_PER_MIN}))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, env=env, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got["mb"] == 50 and got["bytes"] == 50 * 1024 * 1024
    assert got["conc"] == 3 and got["minfree"] == 10
    assert got["cors"] == ["https://a.example", "https://b.example"]
    assert got["extract_limit"] == 20, "invalid int must fall back to default"


# ---------------------------------------------------------------------------
# ffmpeg resolution (system preferred, imageio fallback)
# ---------------------------------------------------------------------------

def test_ffmpeg_prefers_system():
    import shutil

    from krypt.extractor import ffmpeg_info, ffmpeg_path, ffmpeg_source

    system = shutil.which("ffmpeg")
    assert system is not None, "sandbox must have a system ffmpeg"
    assert ffmpeg_path() == system
    assert ffmpeg_source() == "system"
    info = ffmpeg_info()
    assert info["present"] is True
    assert info["source"] == "system"
    assert info["version"]  # e.g. "8.1.2"


# ---------------------------------------------------------------------------
# Temp registry + janitor (krypt/tempstore.py)
# ---------------------------------------------------------------------------

def test_temp_registry_purges_aged_dirs(tmp_path):
    import os
    import tempfile
    import time

    from krypt.tempstore import (
        purge_temp_dirs,
        register_temp_dir,
        registered_dirs,
    )

    tmp = Path(tempfile.gettempdir())
    aged = Path(tempfile.mkdtemp(prefix="krypt-dl-test-"))
    young = Path(tempfile.mkdtemp(prefix="krypt-dl-test-"))
    stray = Path(tempfile.mkdtemp(prefix="krypt-dl-test-"))
    try:
        register_temp_dir(aged)
        register_temp_dir(young)
        # Age the registry entry itself (purge uses the recorded
        # creation time, not the dir's mtime).
        import krypt.tempstore as tempstore

        tempstore._REGISTERED[str(aged)] = time.time() - 3600
        old = time.time() - 3600
        os.utime(stray, (old, old))  # unregistered: glob fallback uses mtime
        result = purge_temp_dirs(ttl_seconds=600)
        assert not aged.exists(), "aged registered dir must be purged"
        assert young.exists(), "young dir must survive"
        assert not stray.exists(), "aged unregistered dir must be purged"
        assert result["registered"] >= 1 and result["unregistered"] >= 1
        assert str(aged) not in registered_dirs()
    finally:
        for d in (aged, young, stray):
            if d.exists():
                for p in d.iterdir():
                    p.unlink()
                d.rmdir()


def test_temp_registry_keeps_young_dirs(tmp_path):
    import tempfile

    from krypt.tempstore import purge_temp_dirs, register_temp_dir

    d = Path(tempfile.mkdtemp(prefix="krypt-dl-test-"))
    try:
        register_temp_dir(d)
        assert purge_temp_dirs(ttl_seconds=600)["registered"] == 0
        assert d.exists()
    finally:
        for p in d.iterdir():
            p.unlink()
        d.rmdir()


# ---------------------------------------------------------------------------
# Job store (krypt/jobs.py)
# ---------------------------------------------------------------------------

def test_job_store_create_get_expire(tmp_path):
    import time

    from krypt import jobs

    job = jobs.create_job("https://www.youtube.com/watch?v=x", "best", "t")
    try:
        assert job["status"] == "queued"
        got = jobs.get_job(job["jobId"])
        assert got is not None and got["jobId"] == job["jobId"]
        assert "file" not in jobs.public_job(got), "no file paths leak"

        # Attach a file, then age the job past its TTL: purge must
        # delete the file and the record.
        d = tmp_path / "krypt-dl-jobtest"
        d.mkdir()
        f = d / "video.mp4"
        f.write_bytes(b"fake")
        jobs.set_file(job["jobId"], f, "video.mp4")
        assert jobs.get_job(job["jobId"])["downloadUrl"] == (
            f"/api/jobs/{job['jobId']}/download")
        jobs._JOBS[job["jobId"]]["createdAt"] = time.time() - 2000
        assert jobs.purge_expired_jobs(ttl_seconds=1800) == 1
        assert not f.exists() and not d.exists()
        assert jobs.get_job(job["jobId"]) is None
    finally:
        jobs.remove_job(job["jobId"])


def test_job_purge_skips_working_jobs(tmp_path):
    """A job still 'working' past its TTL must NOT be purged (a
    slow download can outlast a short TTL); once it is done, the
    same TTL purges it with its file."""
    import time

    from krypt import jobs

    job = jobs.create_job("https://www.youtube.com/watch?v=x", "best", "t")
    try:
        jobs._JOBS[job["jobId"]]["createdAt"] = time.time() - 2000
        jobs.update_job(job["jobId"], status="working")
        assert jobs.purge_expired_jobs(ttl_seconds=1800) == 0
        assert jobs.get_job(job["jobId"]) is not None

        d = tmp_path / "krypt-dl-purgetest"
        d.mkdir()
        f = d / "video.mp4"
        f.write_bytes(b"fake")
        jobs.set_file(job["jobId"], f, "video.mp4")
        jobs.update_job(job["jobId"], status="done")
        assert jobs.purge_expired_jobs(ttl_seconds=1800) == 1
        assert not f.exists() and not d.exists()
        assert jobs.get_job(job["jobId"]) is None
    finally:
        jobs.remove_job(job["jobId"])


def test_job_store_cap_evicts_oldest():
    from krypt import jobs

    created = []
    try:
        for i in range(105):
            created.append(jobs.create_job(f"https://x/{i}", "best", "")["jobId"])
        counts = jobs.job_counts()
        assert counts["total"] == 100, counts
        assert jobs.get_job(created[0]) is None, "oldest must be evicted"
        assert jobs.get_job(created[-1]) is not None
    finally:
        jobs.purge_expired_jobs(ttl_seconds=0)


# ---------------------------------------------------------------------------
# Failed download leaves no temp dir (krypt/downloader.py)
# ---------------------------------------------------------------------------

def test_failed_download_leaves_no_temp_dir(monkeypatch):
    """Every CLI attempt fails (non-zero exit): download_media
    must raise ExtractionError AND leave no temp dir behind.
    The OmegaTech fallback is stubbed to fail instantly so the
    test stays offline (it would otherwise make a real
    resolver call for the fake URL)."""
    import asyncio
    import tempfile

    import krypt.omegatech as ot
    from krypt.downloader import download_media
    from krypt.extractor import ExtractionError

    async def _failing_cli(cmd, on_progress=None):
        return 1, "ERROR: [youtube] x: boom: no such video"

    async def _failing_omega(source_url, format_id, dest_path):
        raise ExtractionError("omega unavailable")

    monkeypatch.setattr("krypt.downloader._run_ytdlp_cli", _failing_cli)
    monkeypatch.setattr(ot, "download_format", _failing_omega)
    before = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
    try:
        asyncio.run(download_media(
            "https://www.youtube.com/watch?v=doesnotexist", "best"))
    except ExtractionError:
        pass
    else:
        raise AssertionError("expected ExtractionError when every attempt fails")
    after = set(Path(tempfile.gettempdir()).glob("krypt-dl-*"))
    assert after <= before, f"temp dirs leaked: {after - before}"


# ---------------------------------------------------------------------------
# Health + CORS (via TestClient; no network)
# ---------------------------------------------------------------------------

def test_health_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    from krypt import config
    from krypt.app import app

    # The sandbox /tmp is only 512 MB, below the 1024 MB default —
    # lower the guard for this check (the endpoint reads it live).
    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert "yt-dlp" in d["engine"]
    assert d["ffmpeg"]["present"] is True
    assert d["ffmpeg"]["source"] == "system"
    assert d["maxDownloadMB"] == 400
    assert d["uptimeSeconds"] >= 0
    assert d["tempFreeMB"] > 100
    assert d["activeDownloads"] == 0
    assert d["jobs"]["total"] == 0
    assert d["platforms"] == 10
    assert "authEnabled" not in d

    assert client.get("/api/health/live").json() == {"live": True}

    ready = client.get("/api/health/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["ready"] is True


def test_health_ready_503_when_disk_low(monkeypatch):
    from fastapi.testclient import TestClient

    from krypt import config
    from krypt.app import app

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 10**9)
    r = TestClient(app).get("/api/health/ready")
    assert r.status_code == 503
    assert r.json()["ready"] is False
    assert "diskSpace" in r.json()["reason"]


def test_cors_default_allows_any_origin():
    """No CORS_ORIGINS configured: the public default is
    Access-Control-Allow-Origin: * for any origin."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    r = client.get("/api/platforms",
                   headers={"Origin": "https://example.com"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"


def test_cors_allowlisted_origin(monkeypatch):
    """With CORS_ORIGINS set, an allowlisted origin gets the header
    and any other origin does not. The app reads the allowlist at
    import, so the modules are reloaded with the env var set."""
    import importlib
    import os

    import krypt.app
    import krypt.config

    os.environ["CORS_ORIGINS"] = "https://allowed.example"
    os.environ["KRYPT_ENV"] = "production"
    try:
        importlib.reload(krypt.config)
        importlib.reload(krypt.app)
        from fastapi.testclient import TestClient

        client = TestClient(krypt.app.app)
        ok = client.get("/api/platforms",
                        headers={"Origin": "https://allowed.example"})
        assert ok.headers.get("access-control-allow-origin") == \
            "https://allowed.example"
        no = client.get("/api/platforms",
                        headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in no.headers
    finally:
        os.environ.pop("CORS_ORIGINS", None)
        os.environ.pop("KRYPT_ENV", None)
        importlib.reload(krypt.config)
        importlib.reload(krypt.app)


# ---------------------------------------------------------------------------
# Security audit fixes (Dec 2026) — input validation, body size,
# X-Forwarded-For trust, job IDs, slot release, rate-limit pruning
# ---------------------------------------------------------------------------

def test_format_id_whitelist():
    from krypt.app import _validate_format_id

    for good in ("best", "audio", "230", "137+140",
                 "hls-akfire_interconnect_quic-2644", "22"):
        assert _validate_format_id(good) is None, good
    for bad in ("", "bad id!", "../../etc", "a" * 65,
                "best;rm -rf", "137|140", "x" * 100):
        r = _validate_format_id(bad)
        assert r is not None and r.status_code == 400, bad
        assert r.body is not None


def test_download_rejects_bad_format_id_before_any_work():
    """A bad formatId gets 400 without touching yt-dlp or a slot."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    r = client.get("/api/download", params={
        "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        "formatId": "bad id!",
    })
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_FORMAT"


def test_title_too_long_rejected():
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    r = client.post("/api/jobs", json={
        "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
        "formatId": "best",
        "title": "x" * 200,
    })
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "TITLE_TOO_LONG"


def test_url_too_long_rejected():
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    r = client.post("/api/extract", json={
        "url": "https://www.youtube.com/watch?v=" + "x" * 3000,
    })
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "URL_TOO_LONG"


def test_body_too_large_rejected_413():
    from fastapi.testclient import TestClient

    from krypt.app import app

    client = TestClient(app)
    big = b'{"url": "' + b"x" * 70000 + b'"}'
    r = client.post("/api/extract", content=big,
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 413, r.status_code
    assert r.json()["error"]["code"] == "BODY_TOO_LARGE"


def _fake_request(peer: str, xff: str | None = None):
    from starlette.requests import Request

    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": "/api/extract", "query_string": b"",
        "headers": headers, "client": (peer, 1234),
        "server": ("testserver", 80),
    }
    return Request(scope)


def test_client_ip_always_uses_peer_ip():
    """X-Forwarded-For is never trusted — the limiter always
    uses the direct peer IP, whatever the header says (there is
    no credential to authenticate a proxy now)."""
    from krypt.app import _client_ip

    # XFF present: ignored.
    assert _client_ip(_fake_request("198.51.100.7", "1.2.3.4")) == \
        "198.51.100.7"
    # Garbage XFF: ignored, peer used.
    assert _client_ip(_fake_request("198.51.100.7", "not-an-ip")) == \
        "198.51.100.7"
    # No XFF: peer.
    assert _client_ip(_fake_request("198.51.100.7")) == "198.51.100.7"
    # Multi-value XFF: ignored, peer used.
    assert _client_ip(_fake_request("203.0.113.9",
                                    "1.2.3.4, 10.0.0.1")) == "203.0.113.9"


def test_rate_limit_ignores_spoofed_xff():
    """Spoofing a fresh X-Forwarded-For per request must NOT buy
    a fresh rate-limit bucket. The first 20 requests pass the
    rate check and fail validation (400, unsupported URL); the
    21st is rate-limited (429)."""
    from fastapi.testclient import TestClient

    import krypt.app
    from krypt.app import app

    krypt.app._rate.clear()
    client = TestClient(app)
    statuses = []
    for i in range(21):
        r = client.post(
            "/api/extract", json={"url": "https://example.com/x"},
            headers={"X-Forwarded-For": f"10.0.0.{i}"})
        statuses.append(r.status_code)
    assert statuses[:20] == [400] * 20, statuses
    assert statuses[20] == 429, "21st request must be rate-limited"
    assert client.post(
        "/api/extract", json={"url": "https://example.com/x"},
        headers={"X-Forwarded-For": "10.0.0.99"}).headers.get(
            "Retry-After") == "60"


def test_job_status_rate_limited(monkeypatch):
    from fastapi.testclient import TestClient

    from krypt import config
    from krypt.app import app

    monkeypatch.setattr(config, "KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN", 3)
    import krypt.app

    krypt.app._rate.clear()  # buckets persist across test files
    client = TestClient(app)
    # The first 3 polls get 404 (no such job); the 4th is
    # rate-limited (429).
    for _ in range(3):
        assert client.get("/api/jobs/doesnotexist").status_code == 404
    r = client.get("/api/jobs/doesnotexist")
    assert r.status_code == 429


def test_job_id_is_full_uuid4():
    import uuid

    from krypt import jobs

    job = jobs.create_job("https://www.youtube.com/watch?v=x", "best", "")
    try:
        assert len(job["jobId"]) == 32, job["jobId"]
        uuid.UUID(job["jobId"])  # parses as a uuid
    finally:
        jobs.remove_job(job["jobId"])


def test_rate_buckets_pruned():
    import time

    import krypt.app

    krypt.app._rate.clear()
    krypt.app._rate["extract:1.2.3.4"] = [time.time() - 120]
    krypt.app._rate["extract:5.6.7.8"] = [time.time()]
    krypt.app._prune_rate_buckets()
    assert "extract:1.2.3.4" not in krypt.app._rate
    assert "extract:5.6.7.8" in krypt.app._rate


def test_job_timeout_marks_error_and_releases_slot(monkeypatch):
    """A download that outruns KRYPT_DOWNLOAD_TIMEOUT_S must end
    the job as an error AND release its slot (no stuck slot)."""
    import asyncio
    import time

    import krypt.app
    from krypt import config, jobs
    from krypt.app import _acquire_slot, _run_job

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(config, "KRYPT_DOWNLOAD_TIMEOUT_S", 1)

    async def slow(*args, **kwargs):
        await asyncio.sleep(3)

    monkeypatch.setattr(krypt.app, "download_media", slow)
    job = jobs.create_job("https://www.youtube.com/watch?v=x", "best", "")
    assert _acquire_slot()
    try:
        asyncio.run(_run_job(job["jobId"],
                             "https://www.youtube.com/watch?v=x",
                             "best", ""))
        got = jobs.get_job(job["jobId"])
        assert got["status"] == "error", got
        assert got["errorCode"] == "DOWNLOAD_TIMEOUT", got
        assert krypt.app._active_downloads == 0, \
            "slot must be released after a timeout"
    finally:
        jobs.remove_job(job["jobId"])
        while krypt.app._active_downloads > 0:
            krypt.app._release_slot()


def test_job_cancel_releases_slot(monkeypatch):
    """Cancelling a running job task must release its slot."""
    import asyncio
    import time

    import krypt.app
    from krypt import config, jobs
    from krypt.app import _acquire_slot, _run_job

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(config, "KRYPT_DOWNLOAD_TIMEOUT_S", 600)

    async def slow(*args, **kwargs):
        await asyncio.sleep(2)

    monkeypatch.setattr(krypt.app, "download_media", slow)
    job = jobs.create_job("https://www.youtube.com/watch?v=x", "best", "")

    async def _scenario():
        assert _acquire_slot()
        task = asyncio.create_task(
            _run_job(job["jobId"], "https://www.youtube.com/watch?v=x",
                     "best", ""))
        await asyncio.sleep(0.2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(_scenario())
        assert krypt.app._active_downloads == 0, \
            "slot must be released after cancellation"
    finally:
        jobs.remove_job(job["jobId"])
        while krypt.app._active_downloads > 0:
            krypt.app._release_slot()


def test_downloader_rejects_unvalidated_url_and_bad_format():
    """The downloader/extractor refuse non-platform URLs and bad
    format ids, even when called directly without the API layer.
    Both are async now (CLI subprocess), so they are awaited."""
    import asyncio

    import pytest

    from krypt.downloader import download_media
    from krypt.extractor import ExtractionError, extract_info

    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(extract_info(
            "https://upload.wikimedia.org/wikipedia/commons/a.jpg"))
    assert excinfo.value.code == "UNSUPPORTED_PLATFORM"

    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(download_media(
            "https://www.youtube.com/watch?v=x", "bad id!"))
    assert excinfo.value.code == "INVALID_FORMAT"

    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(download_media("https://example.com/video/1", "best"))
    assert excinfo.value.code == "UNSUPPORTED_PLATFORM"


def test_youtube_native_chain_is_two_attempts(monkeypatch):
    """YouTube native extraction tries exactly two clients —
    ("web,android,ios", 15s) then ("android", 10s) — for a
    25s native budget, so a hanging native chain hands off to
    the OmegaTech fallback quickly instead of burning the
    full 90s on eight clients that never succeed on Render.
    Non-YouTube platforms still get a single attempt with
    the full budget (tested implicitly by the live suite)."""
    import asyncio

    import pytest

    import krypt.extractor as ex
    from krypt.extractor import ExtractionError, extract_info

    calls = []

    async def _failing_once(url, clients, timeout, impersonate=None):
        calls.append((clients, timeout))
        raise ExtractionError("Could not read this link.")

    monkeypatch.setattr(ex, "_extract_once", _failing_once)
    with pytest.raises(ExtractionError):
        asyncio.run(extract_info(
            "https://www.youtube.com/watch?v=jNQXAC9IVRw"))
    assert calls == [("web,android,ios", 15.0), ("android", 10.0)]


# ---------------------------------------------------------------------------
# Native direct-URL cache (krypt/downloader.py store_native_urls)
# ---------------------------------------------------------------------------

FAKE_MP4_BODY = (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00"
                 + b"\x00" * 100)

FAKE_INFO_WITH_URLS = {
    "id": "abc123",
    "title": "Test video",
    "uploader": "Tester",
    "duration": 60,
    "webpage_url": "https://www.instagram.com/reel/ABC123/",
    "thumbnail": "https://example.com/thumb.jpg",
    "formats": [
        {"format_id": "137", "ext": "mp4", "vcodec": "avc1",
         "acodec": "none", "width": 1920, "height": 1080,
         "filesize": 50_000_000,
         "url": "https://cdn.example.com/video-1080.mp4"},
        {"format_id": "22", "ext": "mp4", "vcodec": "avc1",
         "acodec": "mp4a", "width": 1280, "height": 720,
         "filesize": 28_000_000,
         "url": "https://cdn.example.com/video-720.mp4"},
        {"format_id": "140", "ext": "m4a", "vcodec": "none",
         "acodec": "mp4a", "abr": 128, "filesize": 3_000_000,
         "url": "https://cdn.example.com/audio-128.m4a"},
        # HLS manifest: a video format by codec, but its URL is a
        # playlist, not media — it must NOT be cached.
        {"format_id": "hls-720", "ext": "mp4", "vcodec": "avc1",
         "acodec": "mp4a", "width": 1280, "height": 720,
         "protocol": "m3u8",
         "url": "https://cdn.example.com/video-720.m3u8"},
    ],
}

INSTAGRAM_URL = "https://www.instagram.com/reel/ABC123/"


class _FakeHttpxResp:
    def __init__(self, status, body):
        self.status_code = status
        self.headers = {"content-length": str(len(body))}
        self._body = body

    async def aiter_bytes(self, n):
        yield self._body


class _FakeHttpxStream:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *a):
        return False


def _fake_httpx_client(by_url):
    """Fake httpx client whose stream returns the (status, body)
    mapped for each URL."""
    class _FakeClient:
        def stream(self, method, url, **kwargs):
            status, body = by_url[url]
            return _FakeHttpxStream(_FakeHttpxResp(status, body))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    return _FakeClient()


def test_store_native_urls_captures_direct_urls():
    """store_native_urls captures one entry per video/image
    format id plus "audio" for the best audio format; HLS
    manifests are skipped, and the merged "best" id (no single
    URL) is not cached."""
    import krypt.downloader as dl

    dl._native_urls.clear()
    n = dl.store_native_urls(INSTAGRAM_URL, FAKE_INFO_WITH_URLS)
    assert n == 3  # 137, 22, audio
    assert dl._native_url_get(INSTAGRAM_URL, "22")["url"] == \
        "https://cdn.example.com/video-720.mp4"
    assert dl._native_url_get(INSTAGRAM_URL, "137")["url"] == \
        "https://cdn.example.com/video-1080.mp4"
    assert dl._native_url_get(INSTAGRAM_URL, "audio")["url"] == \
        "https://cdn.example.com/audio-128.m4a"
    assert dl._native_url_get(INSTAGRAM_URL, "hls-720") is None
    assert dl._native_url_get(INSTAGRAM_URL, "best") is None
    dl._native_urls.clear()


def test_store_native_urls_skips_formats_without_url():
    """Formats with no direct URL (the existing FAKE_VIDEO_INFO)
    store nothing — the job then runs yt-dlp as before."""
    import krypt.downloader as dl

    dl._native_urls.clear()
    assert dl.store_native_urls(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        FAKE_VIDEO_INFO) == 0
    dl._native_urls.clear()


def test_native_url_cache_expiry(monkeypatch):
    """Entries past their TTL read as missing (and are removed
    on read) — a stale signed URL is never used."""
    import krypt.downloader as dl

    dl._native_urls.clear()
    monkeypatch.setattr(dl, "_NATIVE_URL_TTL_S", -1.0)
    assert dl.store_native_urls(INSTAGRAM_URL,
                                FAKE_INFO_WITH_URLS) == 3
    assert dl._native_url_get(INSTAGRAM_URL, "22") is None
    dl.prune_native_urls()
    assert dl._native_urls == {}
    dl._native_urls.clear()


def test_download_media_uses_cached_direct_url(monkeypatch):
    """A native job with a cached direct URL downloads straight
    from it — yt-dlp is never run."""
    import asyncio

    import krypt.downloader as dl
    import krypt.omegatech as ot

    dl._native_urls.clear()
    assert dl.store_native_urls(INSTAGRAM_URL,
                                FAKE_INFO_WITH_URLS) == 3
    by_url = {
        "https://cdn.example.com/video-720.mp4": (200, FAKE_MP4_BODY),
    }
    monkeypatch.setattr(ot, "_httpx_client",
                        lambda: _fake_httpx_client(by_url))

    async def _must_not_run(*a, **k):
        raise AssertionError(
            "yt-dlp must not run when the direct URL is cached")

    monkeypatch.setattr(dl, "_download_native", _must_not_run)
    path, filename, mime, size, actual = asyncio.run(
        dl.download_media(INSTAGRAM_URL, "22", "Test video"))
    try:
        assert Path(path).read_bytes() == FAKE_MP4_BODY
        assert mime == "video/mp4"
        assert actual["id"] == "22"
        assert size == len(FAKE_MP4_BODY)
    finally:
        dl.cleanup_file(path)
        dl._native_urls.clear()


def test_download_media_direct_failure_falls_back_to_ytdlp(monkeypatch):
    """A cached direct URL that answers 404 (expired/signed
    link) falls back to yt-dlp instead of failing."""
    import asyncio
    from pathlib import Path as _Path

    import krypt.downloader as dl
    import krypt.omegatech as ot

    dl._native_urls.clear()
    assert dl.store_native_urls(INSTAGRAM_URL,
                                FAKE_INFO_WITH_URLS) == 3
    by_url = {
        "https://cdn.example.com/video-720.mp4": (404, b""),
    }
    monkeypatch.setattr(ot, "_httpx_client",
                        lambda: _fake_httpx_client(by_url))

    async def _fake_native(url, format_id, title_hint="",
                           on_progress=None):
        return (_Path("/tmp/fake-native.mp4"), "native.mp4",
                "video/mp4", len(FAKE_MP4_BODY),
                {"id": format_id, "label": format_id, "ext": "mp4",
                 "type": "video", "quality": None, "width": None,
                 "height": None, "filesize": len(FAKE_MP4_BODY),
                 "filesizeLabel": None})

    monkeypatch.setattr(dl, "_download_native", _fake_native)
    path, filename, mime, size, actual = asyncio.run(
        dl.download_media(INSTAGRAM_URL, "22", "Test video"))
    assert str(path) == "/tmp/fake-native.mp4"
    assert actual["id"] == "22"
    dl._native_urls.clear()
