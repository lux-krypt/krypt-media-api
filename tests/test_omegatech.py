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
import tempfile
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
    assert set(by_id) == {"omega-1080p", "omega-audio"}
    best = by_id["omega-1080p"]
    assert best["type"] == "video" and best["ext"] == "mp4"
    assert best["label"] == "1080p" and best["height"] == 1080
    assert best["quality"] == "1080"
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
    assert set(by_id) == {"omega-HD-720x1280",
                          "omega-SD-480x852", "omega-audio"}
    # The best video is the first (highest-quality) entry, not
    # a separate generic id.
    assert out["formats"][0]["id"] == "omega-HD-720x1280"
    best = by_id["omega-HD-720x1280"]
    assert best["type"] == "video" and best["ext"] == "mp4"
    assert best["width"] == 720 and best["height"] == 1280
    assert best["filesize"] == 2000000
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
    """Fake omegatech.download_format: writes a fake MP4 and
    returns (path, actual_format), mirroring the real return.
    The actual format id matches the requested omega- id (no
    substitution), or "omega-1080p" for the generic "best"."""
    dest = Path(dest_path)
    if not dest.suffix:
        dest = dest.with_suffix(".mp4")
    dest.write_bytes(FAKE_MP4)
    if format_id in ("audio", "omega-audio"):
        actual = {"id": "omega-audio", "label": "Audio (128 kbps)",
                  "ext": "m4a", "type": "audio", "quality": "128",
                  "width": None, "height": None,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
    elif format_id.startswith("omega-"):
        actual = {"id": format_id, "label": format_id[len("omega-"):],
                  "ext": "mp4", "type": "video",
                  "quality": format_id[len("omega-"):],
                  "width": None, "height": 1080,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
    else:
        actual = {"id": "omega-1080p", "label": "1080p",
                  "ext": "mp4", "type": "video", "quality": "1080",
                  "width": None, "height": 1080,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
    return str(dest), actual


def test_download_format_picks_exact_quality(monkeypatch, tmp_path):
    """download_format re-resolves and downloads the exact
    requested quality (monkeypatched resolve + httpx stream
    would be needed for the real download, so the picking is
    covered here through _pick_format + the fake download)."""
    from krypt.omegatech import _pick_format

    out = _normalize_alt(ALT_X["data"])
    assert _pick_format(out["formats"], "omega-SD-480x852")["label"] == \
        "SD 480x852"
    # "best" is the highest quality (the first video entry).
    assert _pick_format(out["formats"], "best")["id"] == \
        "omega-HD-720x1280"
    assert _pick_format(out["formats"], "best")["height"] == 1280
    assert _pick_format(out["formats"], "omega-best")["id"] == \
        "omega-HD-720x1280"
    assert _pick_format(out["formats"], "audio")["type"] == "audio"
    # Unknown id falls back to the best video.
    assert _pick_format(out["formats"], "137")["id"] == \
        "omega-HD-720x1280"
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
    """Native extraction fails on a native-first platform
    (Instagram) -> the extract response is the OmegaTech result,
    with provider "omegatech", a /api/media/ downloadUrl per
    format, and NO provider URL anywhere in the response."""
    import krypt.app
    import krypt.omegatech as ot

    async def _failing_native(url):
        raise ExtractionError("Could not read this link.")

    async def _fake_resolve(url, timeout=60.0):
        return _omega_result()

    monkeypatch.setattr(krypt.app, "extract_info", _failing_native)
    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    r = _client().post(
        "/api/extract",
        json={"url": "https://www.instagram.com/reel/DXnnbbxk_hO/"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["provider"] == "omegatech"
    assert d["platform"] == "instagram" and d["platformLabel"] == "Instagram"
    assert d["mediaType"] == "video"
    formats = d["items"][0]["formats"]
    assert {f["id"] for f in formats} == {"omega-1080p", "omega-audio"}
    for f in formats:
        assert f["downloadUrl"].startswith("/api/media/")
        assert len(f["downloadUrl"].split("/")[-1]) == 32
    assert "provider_url" not in r.text
    assert "ytdownloader.tech" not in r.text
    assert "token=" not in r.text


def test_extract_omegatech_first_for_youtube(monkeypatch):
    """YouTube is omegatech-first: a working resolve returns
    provider "omegatech" and native extraction is never called
    (no 25 s native hang before the 1.25 s resolve)."""
    import krypt.app
    import krypt.omegatech as ot

    native_calls = []

    async def _recording_native(url):
        native_calls.append(url)
        from tests.test_unit import FAKE_VIDEO_INFO
        return FAKE_VIDEO_INFO

    async def _fake_resolve(url, timeout=60.0):
        return _omega_result()

    monkeypatch.setattr(krypt.app, "extract_info", _recording_native)
    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    r = _client().post("/api/extract", json={"url": YOUTUBE_SHORTS})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "omegatech"
    assert native_calls == [], \
        "native must not be called when omegatech works first"


def test_extract_youtube_falls_back_to_native(monkeypatch):
    """YouTube with a failing resolve falls back to native and
    returns provider "native" — the other provider is always
    tried, only the order changed."""
    import krypt.app
    import krypt.omegatech as ot
    from tests.test_unit import FAKE_VIDEO_INFO

    async def _working_native(url):
        return FAKE_VIDEO_INFO

    async def _failing_resolve(url, timeout=60.0):
        return None

    monkeypatch.setattr(krypt.app, "extract_info", _working_native)
    monkeypatch.setattr(ot, "resolve", _failing_resolve)
    r = _client().post("/api/extract", json={"url": YOUTUBE_SHORTS})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "native"


def test_extract_omegatech_first_timeout_falls_back_fast(monkeypatch):
    """The OmegaTech-first resolve is bounded at 20 s: a resolve
    that hangs is abandoned promptly and native is tried. (The
    timeout is patched small here so the test runs in ~1 s.)"""
    import krypt.app
    import krypt.omegatech as ot
    from tests.test_unit import FAKE_VIDEO_INFO

    async def _hanging_resolve(url, timeout=60.0):
        await asyncio.sleep(30)

    async def _working_native(url):
        return FAKE_VIDEO_INFO

    monkeypatch.setattr(krypt.app, "extract_info", _working_native)
    monkeypatch.setattr(ot, "resolve", _hanging_resolve)
    monkeypatch.setattr(krypt.app, "_OMEGATECH_FIRST_TIMEOUT_S", 0.2)
    started = time.monotonic()
    r = _client().post("/api/extract", json={"url": YOUTUBE_SHORTS})
    elapsed = time.monotonic() - started
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "native"
    assert elapsed < 10, f"fallback took {elapsed:.1f}s"


def test_extract_caches_native_urls_without_leaking(monkeypatch):
    """A native extract caches the formats' direct URLs
    server-side for the job flow — and the response still
    contains no direct media URL."""
    import krypt.app
    import krypt.downloader as dl
    from tests.test_unit import FAKE_VIDEO_INFO

    dl._native_urls.clear()
    info = dict(FAKE_VIDEO_INFO)
    info["formats"] = [
        {**f, "url": f"https://cdn.example.com/{f['format_id']}.mp4"}
        for f in FAKE_VIDEO_INFO["formats"]
    ]
    info["formats"][3] = {**info["formats"][3],
                          "url": "https://cdn.example.com/140.m4a"}

    async def _working_native(url):
        return info

    monkeypatch.setattr(krypt.app, "extract_info", _working_native)
    url = "https://www.instagram.com/reel/DXnnbbxk_hO/"
    r = _client().post("/api/extract", json={"url": url})
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == "native"
    assert "cdn.example.com" not in r.text
    assert dl._native_url_get(url, "22") is not None
    assert dl._native_url_get(url, "audio") is not None
    dl._native_urls.clear()


def test_extract_native_preferred_when_it_works(monkeypatch):
    """Native extraction succeeding on a native-first platform
    (Instagram) -> provider "native" and the OmegaTech resolver
    is never called."""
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
        json={"url": "https://www.instagram.com/reel/DXnnbbxk_hO/"})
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
    path, filename, mime, size, actual = asyncio.run(download_media(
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
    path, filename, mime, size, actual = asyncio.run(download_media(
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
    path, filename, mime, size, actual = asyncio.run(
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


# ---------------------------------------------------------------------------
# Fix 2 — quality consistency
# ---------------------------------------------------------------------------

def test_pick_format_exact_vs_fallback_and_substitution_note():
    """_pick_format: an exact omega-<quality> id returns that
    format (no substitution); a missing quality falls back to
    the best video and quality_note() reports it; an audio
    request with no audio returns None (never video)."""
    from krypt.omegatech import _pick_format, quality_note

    out = _normalize_alt(ALT_X["data"])
    formats = out["formats"]
    # Exact match: no substitution.
    sd = _pick_format(formats, "omega-SD-480x852")
    assert sd is not None and sd["id"] == "omega-SD-480x852"
    assert quality_note("omega-SD-480x852", sd) is None
    # Missing quality: falls back to best video, note reports it.
    gone = _pick_format(formats, "omega-1080p")
    assert gone is not None and gone["id"] == "omega-HD-720x1280"
    note = quality_note("omega-1080p", gone)
    assert note is not None
    assert "1080p" in note and "HD 720x1280" in note
    # Aliases: best/omega-best -> best video, no note.
    assert quality_note("best", _pick_format(formats, "best")) is None
    assert quality_note("omega-best",
                        _pick_format(formats, "omega-best")) is None
    # Audio alias: no note when audio is present.
    assert quality_note("omega-audio",
                        _pick_format(formats, "omega-audio")) is None
    # Audio request with no audio -> None (never video).
    video_only = [f for f in formats if f["type"] == "video"]
    assert _pick_format(video_only, "omega-audio") is None
    assert _pick_format(video_only, "audio") is None


def test_download_format_returns_path_and_actual_format(monkeypatch,
                                                        tmp_path):
    """download_format returns (path, actual_format): the file
    plus the public-safe format that was ACTUALLY downloaded.
    The SSRF guard is exercised here too (the provider URL is
    a normal https host)."""
    import krypt.omegatech as ot

    async def _fake_resolve(url, timeout=60.0):
        return _omega_result()

    class _FakeResp:
        status_code = 200
        headers = {"content-length": str(len(FAKE_MP4))}

        async def aiter_bytes(self, n):
            yield FAKE_MP4

    class _FakeStream:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a):
            return False

    class _FakeClient:
        def stream(self, *a, **k):
            return _FakeStream()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    monkeypatch.setattr(ot, "_httpx_client", lambda: _FakeClient())
    path, actual = asyncio.run(ot.download_format(
        YOUTUBE_SHORTS, "omega-1080p", str(tmp_path / "media")))
    assert Path(path).read_bytes() == FAKE_MP4
    assert actual is not None
    assert actual["id"] == "omega-1080p"
    assert actual["label"] == "1080p" and actual["ext"] == "mp4"
    assert actual["type"] == "video" and actual["quality"] == "1080"
    assert "provider_url" not in actual


def _two_quality_result():
    """Resolve result with two video qualities (1080p + 360p),
    mirroring the live Big Buck Bunny case: the resolver still
    advertises 1080p, but the provider cannot serve that file."""
    return {
        "provider": "omegatech", "engine": "universal",
        "platform": "YouTube", "title": "Big Buck Bunny",
        "author": None, "thumbnail": None, "duration": 597,
        "formats": [
            {"id": "omega-1080p", "label": "1080p", "ext": "mp4",
             "type": "video", "quality": "1080", "width": None,
             "height": 1080, "filesize": 125600000,
             "filesizeLabel": None,
             "provider_url":
                 "https://ytdownloader.tech/api/file?token=hd1080"},
            {"id": "omega-360p", "label": "360p", "ext": "mp4",
             "type": "video", "quality": "360", "width": None,
             "height": 360, "filesize": 25326200,
             "filesizeLabel": None,
             "provider_url":
                 "https://ytdownloader.tech/api/file?token=sd360"},
        ],
    }


def _status_client(by_url):
    """Fake httpx client whose stream returns the (status, body)
    mapped for each provider URL."""
    class _FakeResp:
        def __init__(self, status, body):
            self.status_code = status
            self.headers = {"content-length": str(len(body))}
            self._body = body

        async def aiter_bytes(self, n):
            yield self._body

    class _FakeStream:
        def __init__(self, resp):
            self._resp = resp

        async def __aenter__(self):
            return self._resp

        async def __aexit__(self, *a):
            return False

    class _FakeClient:
        def stream(self, method, url, **kwargs):
            status, body = by_url[url]
            return _FakeStream(_FakeResp(status, body))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    return _FakeClient()


def test_download_format_falls_back_when_selected_file_is_422(
        monkeypatch, tmp_path):
    """download_format: the selected 1080p file answers 422
    (provider cannot serve it) -> the best alternative video
    (360p) is downloaded once, and the returned actual format
    is the alternative's — so the caller reports the
    substitution. Mirrors the live Big Buck Bunny case."""
    import krypt.omegatech as ot
    from krypt.omegatech import quality_note

    async def _fake_resolve(url, timeout=60.0):
        return _two_quality_result()

    by_url = {
        "https://ytdownloader.tech/api/file?token=hd1080": (422, b""),
        "https://ytdownloader.tech/api/file?token=sd360":
            (200, FAKE_MP4),
    }
    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    monkeypatch.setattr(ot, "_httpx_client",
                        lambda: _status_client(by_url))
    path, actual = asyncio.run(ot.download_format(
        YOUTUBE_SHORTS, "omega-1080p", str(tmp_path / "media")))
    assert Path(path).read_bytes() == FAKE_MP4
    assert actual is not None
    assert actual["id"] == "omega-360p"
    assert actual["label"] == "360p" and actual["quality"] == "360"
    assert "provider_url" not in actual
    # The substitution is reportable via quality_note.
    note = quality_note("omega-1080p", actual)
    assert note is not None and "1080p" in note and "360p" in note


def test_download_format_fallback_failure_raises_original_error(
        monkeypatch, tmp_path):
    """download_format: the selected 1080p file answers 422 AND
    the 360p fallback also fails (404) -> the error raised is
    the ORIGINAL one for the requested 1080p format (status
    422), not the fallback's (404)."""
    import krypt.omegatech as ot

    async def _fake_resolve(url, timeout=60.0):
        return _two_quality_result()

    by_url = {
        "https://ytdownloader.tech/api/file?token=hd1080": (422, b""),
        "https://ytdownloader.tech/api/file?token=sd360": (404, b""),
    }
    monkeypatch.setattr(ot, "resolve", _fake_resolve)
    monkeypatch.setattr(ot, "_httpx_client",
                        lambda: _status_client(by_url))
    with pytest.raises(ExtractionError) as excinfo:
        asyncio.run(ot.download_format(
            YOUTUBE_SHORTS, "omega-1080p", str(tmp_path / "media")))
    assert excinfo.value.code == "FORMAT_UNAVAILABLE"
    assert getattr(excinfo.value, "status", None) == 422


def test_media_proxy_single_use_and_quality_headers(monkeypatch):
    """A media token works exactly once: the first GET streams
    the file (with X-Krypt-Format / X-Krypt-Quality headers),
    the second GET with the same token gets 404."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)
    token = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "omega-1080p", "Ranking the funniest moments",
        "mp4")
    client = _client()
    r = client.get(f"/api/media/{token}")
    assert r.status_code == 200, r.text
    assert r.content[4:8] == b"ftyp"
    assert r.headers.get("x-krypt-format") == "omega-1080p"
    assert r.headers.get("x-krypt-quality") == "1080p"
    assert "x-krypt-quality-note" not in r.headers
    # Second use of the same token: gone.
    again = client.get(f"/api/media/{token}")
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "MEDIA_NOT_FOUND"


def test_media_proxy_quality_note_header_on_substitution(monkeypatch):
    """When the requested quality is gone on re-resolve, the
    proxy downloads the best available video AND reports the
    substitution in X-Krypt-Quality-Note."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)

    async def _substituting_download(source_url, format_id, dest_path):
        # The requested omega-1080p is gone; the provider's
        # best is now 360p. Return that (with its own id).
        dest = Path(dest_path)
        if not dest.suffix:
            dest = dest.with_suffix(".mp4")
        dest.write_bytes(FAKE_MP4)
        actual = {"id": "omega-360p", "label": "360p", "ext": "mp4",
                  "type": "video", "quality": "360",
                  "width": None, "height": 360,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
        return str(dest), actual

    monkeypatch.setattr(ot, "download_format", _substituting_download)
    token = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "omega-1080p", "Ranking the funniest moments",
        "mp4")
    r = _client().get(f"/api/media/{token}")
    assert r.status_code == 200, r.text
    assert r.headers.get("x-krypt-format") == "omega-360p"
    assert r.headers.get("x-krypt-quality") == "360p"
    note = r.headers.get("x-krypt-quality-note", "")
    assert "1080p" in note and "360p" in note


def test_media_proxy_range_request(monkeypatch):
    """GET /api/media/<token> with a Range header returns 206
    + Content-Range (Starlette FileResponse Range support)."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(ot, "download_format", _fake_omega_download)
    token = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "omega-1080p", "Ranking the funniest moments",
        "mp4")
    r = _client().get(f"/api/media/{token}",
                      headers={"Range": "bytes=0-99"})
    assert r.status_code == 206, r.text
    assert r.headers.get("content-range", "").startswith("bytes 0-99/")
    assert len(r.content) == 100


def test_media_proxy_rate_limited(monkeypatch):
    """Rapid repeated proxy hits (invalid tokens) hit the
    download rate limit: after the per-minute allowance the
    proxy answers 429 instead of 404 (the rate check runs
    before the token lookup, so brute force is throttled)."""
    import krypt.app
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    monkeypatch.setattr(config, "KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN", 5)
    client = _client()
    statuses = [client.get("/api/media/" + "0" * 32).status_code
                for _ in range(7)]
    assert statuses[:5] == [404] * 5
    assert 429 in statuses[5:], statuses


def test_job_status_reports_actual_quality(monkeypatch):
    """A job created with omega-1080p whose download falls
    back to 360p reports requestedFormatId, downloadedFormat,
    and qualityNote in GET /api/jobs/{id}."""
    import time

    import krypt.app
    import krypt.omegatech as ot
    from krypt import config
    from krypt.downloader import download_media

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)

    async def _substituting_media(url, format_id, title_hint="",
                                  on_progress=None):
        # Pretend the provider's best is now 360p.
        tmp = Path(tempfile.mkdtemp(prefix="krypt-dl-"))
        path = tmp / "media.mp4"
        path.write_bytes(FAKE_MP4)
        actual = {"id": "omega-360p", "label": "360p", "ext": "mp4",
                  "type": "video", "quality": "360",
                  "width": None, "height": 360,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
        return path, "media.mp4", "video/mp4", len(FAKE_MP4), actual

    monkeypatch.setattr(krypt.app, "download_media", _substituting_media)
    client = _client()
    r = client.post("/api/jobs", json={
        "url": YOUTUBE_SHORTS, "formatId": "omega-1080p", "title": ""})
    assert r.status_code == 202, r.text
    job_id = r.json()["jobId"]
    status = None
    for _ in range(50):
        time.sleep(0.1)
        s = client.get(f"/api/jobs/{job_id}")
        status = s.json()
        if status.get("status") in ("done", "error"):
            break
    assert status is not None and status["status"] == "done", status
    assert status["requestedFormatId"] == "omega-1080p"
    assert status["downloadedFormat"] is not None
    assert status["downloadedFormat"]["id"] == "omega-360p"
    assert status["downloadedFormat"]["label"] == "360p"
    assert status.get("qualityNote") is not None
    assert "1080p" in status["qualityNote"]
    assert "360p" in status["qualityNote"]


# ---------------------------------------------------------------------------
# Fix 3 — security audit (SSRF guard, no-leak, mime)
# ---------------------------------------------------------------------------

def test_ssrf_guard_rejects_internal_provider_urls():
    """_validate_provider_url refuses loopback / private /
    link-local / reserved IP literals, localhost, private
    suffixes, and non-http(s) schemes — before any fetch."""
    import pytest

    from krypt.extractor import ExtractionError
    from krypt.omegatech import _validate_provider_url

    bad = [
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.169.254/",
        "http://localhost:8000/x.mp4",
        "http://localhost/x.mp4",
        "http://127.0.0.1/x.mp4",
        "http://10.0.0.5/x.mp4",
        "http://172.16.0.1/x.mp4",
        "http://192.168.1.1/x.mp4",
        "http://[::1]/x.mp4",
        "http://[fe80::1]/x.mp4",
        "http://example.local/x.mp4",
        "http://foo.internal/x.mp4",
        "http://bar.lan/x.mp4",
        "ftp://example.com/x.mp4",
        "file:///etc/passwd",
        "https://",
    ]
    for url in bad:
        with pytest.raises(ExtractionError):
            _validate_provider_url(url)
    # Real provider hosts pass.
    _validate_provider_url(
        "https://ytdownloader.tech/api/file?token=<redacted>")
    _validate_provider_url("https://video.twimg.com/abc/HD.mp4")
    _validate_provider_url(
        "https://v16m.tiktokcdn-us.com/abc/video.mp4?a=1")


def test_download_format_refuses_ssrf_provider_url(monkeypatch, tmp_path):
    """download_format never fetches a provider URL pointing
    at an internal address: the SSRF guard raises before the
    HTTP client is built."""
    import krypt.omegatech as ot

    async def _evil_resolve(url, timeout=60.0):
        return {
            "provider": "omegatech", "engine": "universal",
            "platform": "YouTube", "title": "Evil", "author": None,
            "thumbnail": None, "duration": None,
            "formats": [{
                "id": "omega-1080p", "label": "1080p", "ext": "mp4",
                "type": "video", "quality": "1080",
                "width": None, "height": 1080, "filesize": None,
                "filesizeLabel": None,
                "provider_url":
                    "http://169.254.169.254/latest/meta-data/",
            }],
        }

    def _must_not_build():
        raise AssertionError("HTTP client must not be built for SSRF")

    monkeypatch.setattr(ot, "resolve", _evil_resolve)
    monkeypatch.setattr(ot, "_httpx_client", _must_not_build)
    with pytest.raises(ExtractionError):
        asyncio.run(ot.download_format(
            YOUTUBE_SHORTS, "omega-1080p", str(tmp_path / "media")))


def test_extract_response_has_no_provider_internals(monkeypatch):
    """The extract JSON contains no provider_url, no token=,
    no omegatech.app host, and no ytdownloader host."""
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
    assert "provider_url" not in r.text
    assert "token=" not in r.text
    assert "omegatech.app" not in r.text
    assert "ytdownloader.tech" not in r.text
    assert "ytsdownloader.com" not in r.text


def test_mime_map_covers_served_extensions():
    """mime_for_ext: audio is audio/mp4 (not
    application/octet-stream), video/image types are exact,
    unknown extensions fall back to octet-stream."""
    from krypt.downloader import mime_for_ext

    assert mime_for_ext("mp4") == "video/mp4"
    assert mime_for_ext("m4a") == "audio/mp4"
    assert mime_for_ext("mp3") == "audio/mpeg"
    assert mime_for_ext("webm") == "video/webm"
    assert mime_for_ext("mkv") == "video/x-matroska"
    assert mime_for_ext("mov") == "video/quicktime"
    assert mime_for_ext("jpg") == "image/jpeg"
    assert mime_for_ext("jpeg") == "image/jpeg"
    assert mime_for_ext("png") == "image/png"
    assert mime_for_ext("gif") == "image/gif"
    assert mime_for_ext("webp") == "image/webp"
    assert mime_for_ext("xyz") == "application/octet-stream"
    assert mime_for_ext(".m4a") == "audio/mp4"


def test_proxy_audio_uses_audio_mime(monkeypatch):
    """A proxied m4a comes back as audio/mp4 (the old
    mimetypes.guess_type returned None -> octet-stream)."""
    import krypt.app
    import krypt.omegatech as ot
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)

    async def _fake_audio(source_url, format_id, dest_path):
        dest = Path(dest_path)
        if not dest.suffix:
            dest = dest.with_suffix(".m4a")
        dest.write_bytes(FAKE_MP4)
        actual = {"id": "omega-audio", "label": "Audio (128 kbps)",
                  "ext": "m4a", "type": "audio", "quality": "128",
                  "width": None, "height": None,
                  "filesize": len(FAKE_MP4), "filesizeLabel": None}
        return str(dest), actual

    monkeypatch.setattr(ot, "download_format", _fake_audio)
    token = krypt.app._issue_media_token(
        YOUTUBE_SHORTS, "omega-audio", "Ranking the funniest moments",
        "m4a")
    r = _client().get(f"/api/media/{token}")
    assert r.status_code == 200, r.text
    assert r.headers.get("content-type", "").startswith("audio/mp4")
    assert r.headers.get("x-krypt-format") == "omega-audio"
