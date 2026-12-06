"""Unit tests for the OmegaTech fallback provider (krypt/omegatech.py)
and its integration in the API (extract fallback, /api/media proxy,
download fallback).

No network access: every OmegaTech payload here is an inline
sample in the exact shapes the live resolvers return (verified
6 Dec 2026). The HTTP layer is monkeypatched where the
orchestration is tested — the live endpoints are never called
from this suite.
"""

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from krypt.extractor import ExtractionError  # noqa: E402
from krypt.omegatech import (  # noqa: E402
    _normalize_alt,
    _normalize_universal,
    _payload_usable,
    resolve,
)

FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00" + b"\x00" * 100

# ---------------------------------------------------------------------------
# Inline sample payloads (shapes verified against the live resolvers)
# ---------------------------------------------------------------------------

UNIVERSAL_YOUTUBE = {
    "statusCode": 200, "success": True, "source": "Omegatech",
    "data": {
        "engine": "ytdownloader", "platform": "YouTube",
        "title": "Ranking the funniest ishowspeed moments "
                 "#shorts #ishowspeed #ranking",
        "author": "Ranksify",
        "thumbnail": "https://i.ytimg.com/vi/gavijLs2Dcw/hq2.jpg",
        "duration": 55,
        "sourceUrl": "https://youtube.com/shorts/gavijLs2Dcw",
        "video": [{
            "type": "video",
            "url": "https://ytdownloader.tech/api/file?token=AAA",
            "quality": "1080", "label": "1080p",
            "size": "14800000", "extension": "mp4",
        }],
        "image": [],
        "audio": [{
            "type": "audio",
            "url": "https://ytdownloader.tech/api/file?token=BBB",
            "quality": "128", "label": "m4a",
            "size": "500000", "extension": "m4a",
        }],
        "medias": [
            {"type": "video",
             "url": "https://ytdownloader.tech/api/file?token=AAA",
             "quality": "1080", "label": "1080p",
             "size": "14800000", "extension": "mp4"},
            {"type": "audio",
             "url": "https://ytdownloader.tech/api/file?token=BBB",
             "quality": "128", "label": "m4a",
             "size": "500000", "extension": "m4a"},
        ],
        "total": 2,
    },
    "timestamp": 1700000000, "attribution": "@Omegatech-01",
}

UNIVERSAL_TIKTOK = {
    "statusCode": 200, "success": True, "source": "Omegatech",
    "data": {
        "engine": "freeapi", "platform": "TikTok",
        "title": "Sunday FUNday, enjoy this cute video",
        "author": None,
        "thumbnail": "https://example.com/thumb.jpg",
        "duration": None,
        "sourceUrl": "https://www.tiktok.com/@x/video/1",
        "video": [{
            "type": "video",
            "url": "https://v16m.tiktokcdn-us.com/abc/video/tos/xyz",
            "quality": None, "label": None, "size": None,
            "extension": None,
        }],
        "image": [],
        "audio": [{
            "type": "audio",
            "url": "https://v16-ies-music.tiktokcdn-us.com/abc",
            "quality": None, "label": None, "size": None,
            "extension": None,
        }],
        "medias": [],
        "total": 2,
    },
}

ALT_X = {
    "statusCode": 200, "success": True, "source": "Omegatech",
    "data": {
        "platform": "Twitter", "title": "Earthshine",
        "author": "NASAArtemis",
        "thumbnail": "https://pbs.twimg.com/thumb.jpg",
        "duration": None, "description": None,
        "videoUrl": "https://video.twimg.com/abc/HD.mp4",
        "audioUrl": "https://video.twimg.com/abc/audio.mp3",
        "qualities": [
            {"label": "HD 720x1280",
             "url": "https://video.twimg.com/abc/HD.mp4",
             "size": 2000000},
            {"label": "SD 480x852",
             "url": "https://video.twimg.com/abc/SD.mp4",
             "size": 900000},
        ],
        "sourceUrl": "https://twitter.com/NASAArtemis/status/1",
    },
}

ALT_SINGLE = {
    "statusCode": 200, "success": True, "source": "Omegatech",
    "data": {
        "platform": "YouTube", "title": "A short video",
        "author": "Someone",
        "thumbnail": "https://i.ytimg.com/vi/x/hq2.jpg",
        "duration": None, "description": None,
        "videoUrl": "https://example.com/v.mp4",
        "audioUrl": "https://example.com/a.mp3",
        "qualities": [],
        "sourceUrl": "https://youtube.com/shorts/x",
    },
}

UNIVERSAL_PINTEREST_IMAGE = {
    "statusCode": 200, "success": True, "source": "Omegatech",
    "data": {
        "engine": "freeapi", "platform": "Pinterest",
        "title": "Galaxy jar DIY", "author": None,
        "thumbnail": "https://i.pinimg.com/thumb.jpg",
        "duration": None,
        "video": [], "audio": [],
        "image": [{
            "type": "image",
            "url": "https://i.pinimg.com/originals/abc.jpg",
            "quality": None, "label": None, "size": 400000,
            "extension": "jpg",
        }],
        "medias": [],
        "total": 1,
    },
}

FAILURE_PAYLOAD = {
    "statusCode": 500, "success": False, "source": "Omegatech",
    "data": None, "timestamp": 1700000000,
}


# ---------------------------------------------------------------------------
# Normalizer — universal
# ---------------------------------------------------------------------------

def test_universal_youtube_shape():
    """YouTube universal payload: quality/size present as
    strings; one video + one audio -> best + audio."""
    out = _normalize_universal(UNIVERSAL_YOUTUBE["data"])
    assert out is not None
    assert out["provider"] == "omegatech"
    assert out["engine"] == "ytdownloader"
    assert out["platform"] == "YouTube"
    assert out["title"].startswith("Ranking the funniest")
    assert out["author"] == "Ranksify"
    assert out["duration"] == 55
    by_id = {f["id"]: f for f in out["formats"]}
    assert set(by_id) == {"omega-best", "omega-audio"}
    best = by_id["omega-best"]
    assert best["type"] == "video" and best["ext"] == "mp4"
    assert best["label"] == "1080p" and best["height"] == 1080
    assert best["filesize"] == 14800000  # string size coerced to int
    assert best["filesizeLabel"] == "14.1 MB"
    assert best["provider_url"].startswith("https://ytdownloader.tech/")
    audio = by_id["omega-audio"]
    assert audio["type"] == "audio" and audio["ext"] == "m4a"
    assert audio["label"] == "Audio (128 kbps)"  # label "m4a" is just the ext
    assert audio["filesize"] == 500000


def test_universal_tiktok_null_quality():
    """TikTok universal payload: quality/label/size/extension
    all null — the extension is inferred from the URL (none
    present, so the per-type default) and the label is the
    generic "Best quality"."""
    out = _normalize_universal(UNIVERSAL_TIKTOK["data"])
    assert out is not None
    assert out["engine"] == "freeapi"
    assert out["platform"] == "TikTok"
    assert out["author"] is None and out["duration"] is None
    by_id = {f["id"]: f for f in out["formats"]}
    assert set(by_id) == {"omega-best", "omega-audio"}
    best = by_id["omega-best"]
    assert best["type"] == "video" and best["ext"] == "mp4"
    assert best["label"] == "Best quality"
    assert best["width"] is None and best["height"] is None
    assert best["filesize"] is None and best["filesizeLabel"] is None
    assert "tiktokcdn" in best["provider_url"]
    audio = by_id["omega-audio"]
    assert audio["type"] == "audio" and audio["ext"] == "mp3"
    assert audio["label"] == "Audio only (MP3)"


def test_universal_image_only():
    """Pinterest universal payload with an image and no video:
    one image format, id "omega-best", type image."""
    out = _normalize_universal(UNIVERSAL_PINTEREST_IMAGE["data"])
    assert out is not None
    assert out["platform"] == "Pinterest"
    assert len(out["formats"]) == 1
    fmt = out["formats"][0]
    assert fmt["id"] == "omega-best" and fmt["type"] == "image"
    assert fmt["ext"] == "jpg" and fmt["label"] == "Original quality"
    assert fmt["filesize"] == 400000


def test_universal_no_media_returns_none():
    assert _normalize_universal({"platform": "X", "video": [],
                                 "audio": [], "image": [],
                                 "medias": []}) is None
    assert _normalize_universal({}) is None
    assert _normalize_universal(None) is None


def test_universal_medias_union_not_duplicated():
    """The universal "medias" list duplicates video+audio: it
    must not produce duplicate formats when the separate lists
    are present."""
    out = _normalize_universal(UNIVERSAL_YOUTUBE["data"])
    assert out is not None
    urls = [f["provider_url"] for f in out["formats"]]
    assert len(urls) == len(set(urls)), "medias must not duplicate formats"
    assert len(out["formats"]) == 2


# ---------------------------------------------------------------------------
# Normalizer — alt
# ---------------------------------------------------------------------------

def test_alt_x_qualities():
    """Alt payload with a qualities list: best + one
    omega-<quality> per quality + audio. The single videoUrl
    (same as the HD quality) must not duplicate a format."""
    out = _normalize_alt(ALT_X["data"])
    assert out is not None
    assert out["engine"] == "alt" and out["platform"] == "Twitter"
    by_id = {f["id"]: f for f in out["formats"]}
    assert set(by_id) == {"omega-best", "omega-HD-720x1280",
                          "omega-SD-480x852", "omega-audio"}
    best = by_id["omega-best"]
    assert best["type"] == "video" and best["ext"] == "mp4"
    assert best["width"] == 720 and best["height"] == 1280
    assert best["filesize"] == 2000000
    hd = by_id["omega-HD-720x1280"]
    assert hd["provider_url"] == best["provider_url"]
    sd = by_id["omega-SD-480x852"]
    assert sd["width"] == 480 and sd["height"] == 852
    assert sd["filesize"] == 900000
    audio = by_id["omega-audio"]
    assert audio["type"] == "audio" and audio["ext"] == "mp3"


def test_alt_single_video():
    """Alt payload with no qualities list: one videoUrl ->
    just best + audio."""
    out = _normalize_alt(ALT_SINGLE["data"])
    assert out is not None
    by_id = {f["id"]: f for f in out["formats"]}
    assert set(by_id) == {"omega-best", "omega-audio"}
    assert by_id["omega-best"]["label"] == "Best quality"
    assert by_id["omega-best"]["provider_url"] == "https://example.com/v.mp4"
    assert by_id["omega-audio"]["provider_url"] == "https://example.com/a.mp3"


def test_alt_no_media_returns_none():
    assert _normalize_alt({"platform": "X", "videoUrl": None,
                           "audioUrl": None, "qualities": []}) is None
    assert _normalize_alt(None) is None


def test_failure_payload_is_not_usable():
    assert _payload_usable(FAILURE_PAYLOAD) is None
    assert _payload_usable(None) is None
    assert _payload_usable({"success": True, "data": None}) is None
    assert _payload_usable(
        {"success": True, "data": UNIVERSAL_YOUTUBE["data"]}) is not None


# ---------------------------------------------------------------------------
# resolve() orchestration (HTTP layer monkeypatched — no network)
# ---------------------------------------------------------------------------

def _fake_fetch(responses, calls):
    """_fetch_json stand-in. `responses` maps "universal"/"alt"
    to a payload (or None for a transport failure). Records
    which resolvers were called, in order."""
    async def _fake(base_url, params, timeout):
        if "All-downloader-v2" in base_url:
            calls.append("alt")
            return responses.get("alt")
        calls.append("universal")
        return responses.get("universal")
    return _fake


def test_resolve_universal_success_skips_alt(monkeypatch):
    import krypt.omegatech as ot

    calls = []
    monkeypatch.setattr(
        ot, "_fetch_json",
        _fake_fetch({"universal": UNIVERSAL_YOUTUBE}, calls))
    out = asyncio.run(resolve("https://youtube.com/shorts/gavijLs2Dcw"))
    assert out is not None and out["engine"] == "ytdownloader"
    assert calls == ["universal"], "alt must not be called on success"


def test_resolve_universal_failure_falls_to_alt(monkeypatch):
    import krypt.omegatech as ot

    calls = []
    monkeypatch.setattr(
        ot, "_fetch_json",
        _fake_fetch({"universal": FAILURE_PAYLOAD, "alt": ALT_SINGLE},
                    calls))
    out = asyncio.run(resolve("https://youtube.com/shorts/x"))
    assert out is not None and out["engine"] == "alt"
    assert calls == ["universal", "alt"]


def test_resolve_both_fail_returns_none(monkeypatch):
    import krypt.omegatech as ot

    calls = []
    monkeypatch.setattr(
        ot, "_fetch_json",
        _fake_fetch({"universal": FAILURE_PAYLOAD, "alt": None}, calls))
    assert asyncio.run(resolve("https://vimeo.com/123")) is None
    assert calls == ["universal", "alt"]


def test_resolve_image_only_falls_through_to_alt_video(monkeypatch):
    """Universal returns only an image (Pinterest video pin):
    alt is tried for a video; when alt has one, the video wins."""
    import krypt.omegatech as ot

    calls = []
    monkeypatch.setattr(
        ot, "_fetch_json",
        _fake_fetch({"universal": UNIVERSAL_PINTEREST_IMAGE,
                     "alt": ALT_SINGLE}, calls))
    out = asyncio.run(resolve("https://www.pinterest.com/pin/1/"))
    assert out is not None and out["engine"] == "alt"
    assert any(f["type"] == "video" for f in out["formats"])
    assert calls == ["universal", "alt"]


def test_resolve_image_only_kept_when_alt_fails(monkeypatch):
    """Universal image-only + alt failing: the image result is
    used rather than returning nothing (a genuine image pin)."""
    import krypt.omegatech as ot

    calls = []
    monkeypatch.setattr(
        ot, "_fetch_json",
        _fake_fetch({"universal": UNIVERSAL_PINTEREST_IMAGE,
                     "alt": FAILURE_PAYLOAD}, calls))
    out = asyncio.run(resolve("https://www.pinterest.com/pin/1/"))
    assert out is not None and out["engine"] == "freeapi"
    assert out["formats"][0]["type"] == "image"
    assert calls == ["universal", "alt"]


# ---------------------------------------------------------------------------
# download_format picking (resolve monkeypatched — no network)
# ---------------------------------------------------------------------------

async def _fake_omega_download(source_url, format_id, dest_path):
    dest = Path(dest_path)
    if not dest.suffix:
        dest = dest.with_suffix(".mp4")
    dest.write_bytes(FAKE_MP4)
    return str(dest)


def test_download_format_picks_exact_quality(monkeypatch, tmp_path):
    """download_format re-resolves and downloads the exact
    requested quality (monkeypatched resolve + httpx stream
    would be needed for the real download, so the picking is
    covered here through _pick_format + the fake download)."""
    from krypt.omegatech import _pick_format

    out = _normalize_alt(ALT_X["data"])
    assert _pick_format(out["formats"], "omega-SD-480x852")["label"] == \
        "SD 480x852"
    # "best" is the highest quality, labelled "Best quality";
    # the quality label lives on the omega- entry.
    assert _pick_format(out["formats"], "best")["label"] == "Best quality"
    assert _pick_format(out["formats"], "best")["height"] == 1280
    assert _pick_format(out["formats"], "audio")["type"] == "audio"
    # Unknown id falls back to the best video.
    assert _pick_format(out["formats"], "137")["id"] == "omega-best"
    # "audio" with no audio available returns None.
    video_only = [f for f in out["formats"] if f["type"] == "video"]
    assert _pick_format(video_only, "audio") is None


# ---------------------------------------------------------------------------
# API integration — extract fallback + /api/media proxy (TestClient)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clear_rate_buckets():
    import krypt.app

    krypt.app._rate.clear()


def _client():
    from fastapi.testclient import TestClient

    from krypt.app import app

    return TestClient(app)


YOUTUBE_SHORTS = "https://youtube.com/shorts/gavijLs2Dcw"


def _omega_result():
    return _normalize_universal(UNIVERSAL_YOUTUBE["data"])


def test_extract_falls_back_to_omegatech(monkeypatch):
    """Native extraction fails -> the extract response is the
    OmegaTech result, with provider "omegatech", a /api/media/
    downloadUrl per format, and NO provider URL anywhere in
    the response."""
    import krypt.app
    import krypt.omegatech as ot

    async def _failing_native(url):
        raise ExtractionError("Could not read this link.")

    async def _fake_resolve(url, timeout=60.0):
        return _omega_result()

    monkeypatch.setattr(krypt.app, "extract_info", _failing_native)
    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    r = _client().post("/api/extract", json={"url": YOUTUBE_SHORTS})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["provider"] == "omegatech"
    assert d["platform"] == "youtube" and d["platformLabel"] == "YouTube"
    assert d["title"].startswith("Ranking the funniest")
    assert d["uploader"] == "Ranksify" and d["duration"] == 55
    assert d["mediaType"] == "video"
    formats = d["items"][0]["formats"]
    assert {f["id"] for f in formats} == {"omega-best", "omega-audio"}
    for f in formats:
        assert f["downloadUrl"].startswith("/api/media/")
        assert len(f["downloadUrl"].split("/")[-1]) == 32
    assert "provider_url" not in r.text
    assert "ytdownloader.tech" not in r.text
    assert "token=" not in r.text


def test_extract_native_preferred_when_it_works(monkeypatch):
    """Native extraction succeeding -> provider "native" and
    the OmegaTech resolver is never called."""
    import krypt.app
    import krypt.omegatech as ot
    from tests.test_unit import FAKE_VIDEO_INFO

    async def _working_native(url):
        return FAKE_VIDEO_INFO

    calls = []

    async def _recording_resolve(url, timeout=60.0):
        calls.append(url)
        return _omega_result()

    monkeypatch.setattr(krypt.app, "extract_info", _working_native)
    monkeypatch.setattr(ot, "resolve", _recording_resolve)
    r = _client().post(
        "/api/extract",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "native"
    assert calls == [], "omegatech must not be called when native works"


def test_extract_both_providers_fail(monkeypatch):
    """Native fails AND OmegaTech returns nothing -> the
    existing 502 EXTRACTION_FAILED error, no provider
    internals in the message."""
    import krypt.app
    import krypt.omegatech as ot

    async def _failing_native(url):
        raise ExtractionError("Could not read this link.")

    async def _failing_resolve(url, timeout=60.0):
        return None

    monkeypatch.setattr(krypt.app, "extract_info", _failing_native)
    monkeypatch.setattr(ot, "resolve", _failing_resolve)
    r = _client().post("/api/extract", json={"url": YOUTUBE_SHORTS})
    assert r.status_code == 502, r.text
    err = r.json()["error"]
    assert err["code"] == "EXTRACTION_FAILED"
    assert "omegatech" not in err["message"].lower()
    assert "OmegaTech" not in err["message"]


def test_media_proxy_serves_file_and_rejects_bad_tokens(monkeypatch):
    """GET /api/media/<token>: a valid token streams the file
    (fake MP4 with a real ftyp box); unknown and expired tokens
    get 404 MEDIA_NOT_FOUND."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)

    token = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "best", "Ranking the funniest moments", "mp4")
    client = _client()
    r = client.get(f"/api/media/{token}")
    assert r.status_code == 200, r.text
    assert r.headers.get("content-type", "").startswith("video/mp4")
    assert r.content[4:8] == b"ftyp"
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "Ranking-the-funniest-moments" in r.headers.get(
        "content-disposition", "").replace(" ", "-") or \
        "Ranking" in r.headers.get("content-disposition", "")

    bad = client.get("/api/media/" + "0" * 32)
    assert bad.status_code == 404
    assert bad.json()["error"]["code"] == "MEDIA_NOT_FOUND"

    expired = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "best", "Old video", "mp4")
    krypt.app._media_tokens[expired]["expires_at"] = time.monotonic() - 1
    gone = client.get(f"/api/media/{expired}")
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "MEDIA_NOT_FOUND"


def test_media_proxy_token_is_not_a_url_param(monkeypatch):
    """The proxy takes ONLY the token — a source URL passed as
    a query parameter must not be fetched (it is ignored; the
    token lookup is what matters)."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)

    async def _must_not_run(*args, **kwargs):
        raise AssertionError("download_format must not be called")

    monkeypatch.setattr(ot, "download_format", _must_not_run)
    r = _client().get("/api/media/" + "0" * 32,
                      params={"url": "https://example.com/evil.mp4"})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Downloader fallback (download_media)
# ---------------------------------------------------------------------------

def test_download_falls_back_to_omegatech(monkeypatch):
    """Native CLI fails on every format -> download_media
    retries through OmegaTech and returns the OmegaTech file."""
    import asyncio

    import krypt.omegatech as ot
    from krypt.downloader import download_media

    async def _failing_cli(cmd, on_progress=None):
        return 1, "ERROR: [youtube] x: Failed to extract any player response"

    monkeypatch.setattr("krypt.downloader._run_ytdlp_cli", _failing_cli)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)
    path, filename, mime, size = asyncio.run(download_media(
        YOUTUBE_SHORTS, "best"))
    try:
        assert path.exists()
        assert path.read_bytes() == FAKE_MP4
        assert size == len(FAKE_MP4)
        assert mime == "video/mp4"
        assert filename.endswith(".mp4")
    finally:
        from krypt.downloader import cleanup_file

        cleanup_file(path)


def test_download_omega_id_skips_native(monkeypatch):
    """A format id starting with "omega-" goes straight to
    OmegaTech — the native CLI must never run."""
    import asyncio

    import krypt.omegatech as ot
    from krypt.downloader import download_media

    async def _must_not_run(cmd, on_progress=None):
        raise AssertionError("native CLI must not run for omega- ids")

    monkeypatch.setattr("krypt.downloader._run_ytdlp_cli", _must_not_run)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)
    path, filename, mime, size = asyncio.run(download_media(
        YOUTUBE_SHORTS, "omega-1080p"))
    try:
        assert path.exists() and size == len(FAKE_MP4)
    finally:
        from krypt.downloader import cleanup_file

        cleanup_file(path)


def test_download_both_fail_raises_native_error(monkeypatch):
    """Native fails AND OmegaTech fails -> the ORIGINAL native
    error is raised (no provider internals leak)."""
    import asyncio

    import pytest

    import krypt.omegatech as ot
    from krypt.downloader import download_media

    async def _failing_cli(cmd, on_progress=None):
        return 1, "ERROR: [youtube] x: boom"

    async def _failing_omega(source_url, format_id, dest_path):
        raise ExtractionError("omega is down")

    monkeypatch.setattr("krypt.downloader._run_ytdlp_cli", _failing_cli)
    monkeypatch.setattr(ot, "download_format", _failing_omega)
    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(download_media(YOUTUBE_SHORTS, "best"))
    assert "omega" not in str(excinfo.value).lower()
    assert excinfo.value.code == "EXTRACTION_FAILED"


def test_download_native_hang_falls_back_to_omegatech(monkeypatch):
    """A native download that hangs with NO progress (the
    YouTube-on-Render case: extraction hung, no file arriving)
    is abandoned after the stuck threshold and retried through
    OmegaTech, instead of burning the whole download budget.
    The threshold is shortened for the test."""
    import asyncio

    import krypt.downloader as dl
    import krypt.omegatech as ot
    from krypt.downloader import download_media

    monkeypatch.setattr(dl, "_NATIVE_STUCK_S", 0.5)

    async def _hanging_cli(cmd, on_progress=None):
        await asyncio.sleep(10)  # hangs, never reports progress
        return 0, ""

    monkeypatch.setattr("krypt.downloader._run_ytdlp_cli", _hanging_cli)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)
    import time

    started = time.monotonic()
    path, filename, mime, size = asyncio.run(
        download_media(YOUTUBE_SHORTS, "best"))
    elapsed = time.monotonic() - started
    try:
        assert path.exists() and size == len(FAKE_MP4)
        assert mime == "video/mp4"
        # Must have given up on the hung native attempt quickly
        # (0.5 s threshold), not waited out the 10 s hang.
        assert elapsed < 5, f"took {elapsed:.1f}s"
    finally:
        from krypt.downloader import cleanup_file

        cleanup_file(path)
