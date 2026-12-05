"""Authentication tests for KRYPT MEDIA DOWNLOADER.

The backend requires a valid API key (X-KRYPT-Api-Key) on every
non-health endpoint and refuses to start without one. Health
endpoints stay open. Rate limiting runs BEFORE the auth check,
so unauthenticated requests still consume rate-limit budget —
brute force is bounded — and X-Forwarded-For is trusted only
on requests carrying a valid key.

No network access (all failures are fast 400/401/404/429
responses from validation, auth, or the rate limiter).
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent

from conftest import AUTH_HEADERS, TEST_API_KEY, WRONG_KEY_HEADERS  # noqa: E402

YOUTUBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


@pytest.fixture(autouse=True)
def _clear_rate_buckets():
    import krypt.app

    krypt.app._rate.clear()


def _client():
    from fastapi.testclient import TestClient

    from krypt.app import app

    return TestClient(app)


def _fake_request(peer, xff=None, key=None):
    from starlette.requests import Request

    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    if key is not None:
        headers.append((b"x-krypt-api-key", key.encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": "/api/extract", "query_string": b"",
        "headers": headers, "client": (peer, 1234),
        "server": ("testserver", 80),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# 401 matrix — every protected endpoint, missing key and wrong key
# ---------------------------------------------------------------------------

def _protected_calls(client):
    """(label, callable) for every protected endpoint."""
    job_id = uuid.uuid4().hex
    return [
        ("GET /api/platforms",
         lambda h: client.get("/api/platforms", headers=h)),
        ("POST /api/extract",
         lambda h: client.post("/api/extract",
                               json={"url": YOUTUBE_URL}, headers=h)),
        ("POST /api/jobs",
         lambda h: client.post("/api/jobs",
                               json={"url": YOUTUBE_URL, "formatId": "best",
                                     "title": ""}, headers=h)),
        ("GET /api/jobs/{id}",
         lambda h: client.get(f"/api/jobs/{job_id}", headers=h)),
        ("GET /api/jobs/{id}/download",
         lambda h: client.get(f"/api/jobs/{job_id}/download", headers=h)),
        ("GET /api/download",
         lambda h: client.get("/api/download",
                              params={"url": YOUTUBE_URL, "formatId": "best"},
                              headers=h)),
    ]


def test_missing_key_401_on_every_protected_endpoint():
    client = _client()
    for label, call in _protected_calls(client):
        r = call({})
        assert r.status_code == 401, f"{label}: got {r.status_code}"
        assert r.json()["detail"]["code"] == "UNAUTHORIZED", label
        assert TEST_API_KEY not in r.text, f"key leaked in {label}"
        assert TEST_API_KEY not in str(r.headers), f"key leaked in {label}"


def test_wrong_key_401_on_every_protected_endpoint():
    client = _client()
    for label, call in _protected_calls(client):
        r = call(WRONG_KEY_HEADERS)
        assert r.status_code == 401, f"{label}: got {r.status_code}"
        assert r.json()["detail"]["code"] == "UNAUTHORIZED", label


def test_valid_key_reaches_the_endpoint():
    client = _client()
    # Platforms: 200 with the key.
    r = client.get("/api/platforms", headers=AUTH_HEADERS)
    assert r.status_code == 200, r.text
    assert len(r.json()["platforms"]) == 10
    # Extract with an unsupported URL: auth passes, validation
    # runs and answers 400 (no network touched).
    r = client.post("/api/extract", json={"url": "https://example.com/x"},
                    headers=AUTH_HEADERS)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNSUPPORTED_PLATFORM"
    # Unknown job: auth passes, lookup runs and answers 404.
    r = client.get(f"/api/jobs/{uuid.uuid4().hex}", headers=AUTH_HEADERS)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "JOB_NOT_FOUND"
    r = client.get(f"/api/jobs/{uuid.uuid4().hex}/download",
                   headers=AUTH_HEADERS)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "JOB_NOT_FOUND"


# ---------------------------------------------------------------------------
# Health stays open; /api/health reports authEnabled and leaks nothing
# ---------------------------------------------------------------------------

def test_health_endpoints_open_without_key(monkeypatch):
    from krypt import config

    monkeypatch.setattr(config, "KRYPT_MIN_FREE_MB", 100)
    client = _client()
    for path in ("/api/health", "/api/health/live", "/api/health/ready"):
        r = client.get(path)
        assert r.status_code == 200, f"{path}: {r.status_code}"
        assert TEST_API_KEY not in r.text, f"key leaked in {path}"
    health = client.get("/api/health").json()
    assert health["ok"] is True
    assert health["authEnabled"] is True


# ---------------------------------------------------------------------------
# Fail-closed startup (subprocess — a fresh interpreter)
# ---------------------------------------------------------------------------

def _child_env(**overrides):
    env = dict(os.environ)
    env.pop("KRYPT_API_KEY", None)
    env.update(overrides)
    return env


def test_startup_refuses_without_key():
    r = subprocess.run(
        [sys.executable, "-c", "from krypt.app import app"],
        capture_output=True, text=True, env=_child_env(), cwd=ROOT)
    assert r.returncode != 0, "app must refuse to import without a key"
    assert "KRYPT_API_KEY is not set" in r.stderr, r.stderr


def test_startup_refuses_short_key():
    r = subprocess.run(
        [sys.executable, "-c", "from krypt.app import app"],
        capture_output=True, text=True,
        env=_child_env(KRYPT_API_KEY="short"), cwd=ROOT)
    assert r.returncode != 0, "app must refuse a short key"
    assert "too short" in r.stderr, r.stderr


def test_startup_accepts_valid_key():
    r = subprocess.run(
        [sys.executable, "-c",
         "from krypt.app import app; print('app imports OK')"],
        capture_output=True, text=True,
        env=_child_env(KRYPT_API_KEY=TEST_API_KEY), cwd=ROOT)
    assert r.returncode == 0, r.stderr
    assert "app imports OK" in r.stdout


def test_uvicorn_refuses_to_boot_without_key():
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "krypt.app:app",
         "--host", "127.0.0.1", "--port", "8123"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=_child_env(), cwd=ROOT)
    try:
        _, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise AssertionError("uvicorn stayed up without a key")
    assert proc.returncode != 0, "uvicorn must exit without a key"
    assert "KRYPT_API_KEY is not set" in stderr, stderr


# ---------------------------------------------------------------------------
# Rate limiting still bounds unauthenticated requests; XFF trust
# ---------------------------------------------------------------------------

def test_rate_limit_bites_bad_key_requests_and_spoofed_xff():
    """25 rapid extracts with a WRONG key and a fresh spoofed
    X-Forwarded-For each time: the first 20 pass the rate check
    and fail auth (401); the 21st is rate-limited (429). The
    spoofed header buys no fresh bucket — without a valid key
    the limiter keys on the peer IP."""
    client = _client()
    statuses = []
    for i in range(21):
        r = client.post(
            "/api/extract", json={"url": "https://example.com/x"},
            headers={**WRONG_KEY_HEADERS,
                     "X-Forwarded-For": f"10.0.0.{i}"})
        statuses.append(r.status_code)
    assert statuses[:20] == [401] * 20, statuses
    assert statuses[20] == 429, statuses


def test_valid_key_requests_with_different_xff_get_separate_buckets():
    """Two different clients behind the proxy (different
    X-Forwarded-For, both with a valid key) get separate rate
    buckets: 20 extracts from 10.0.0.1 hit the limit, while the
    same request from 10.0.0.2 still goes through (400 here —
    the URL is unsupported, so no network is touched)."""
    client = _client()
    for _ in range(20):
        r = client.post(
            "/api/extract", json={"url": "https://example.com/x"},
            headers={**AUTH_HEADERS, "X-Forwarded-For": "10.0.0.1"})
        assert r.status_code == 400, r.status_code
    r = client.post(
        "/api/extract", json={"url": "https://example.com/x"},
        headers={**AUTH_HEADERS, "X-Forwarded-For": "10.0.0.1"})
    assert r.status_code == 429, r.status_code
    other = client.post(
        "/api/extract", json={"url": "https://example.com/x"},
        headers={**AUTH_HEADERS, "X-Forwarded-For": "10.0.0.2"})
    assert other.status_code == 400, other.status_code


def test_client_ip_trusts_xff_only_with_valid_key():
    from krypt.app import _client_ip

    # No key: XFF ignored entirely, whatever the peer.
    assert _client_ip(_fake_request("198.51.100.7", "1.2.3.4")) == \
        "198.51.100.7"
    # Wrong key: XFF ignored too.
    assert _client_ip(_fake_request("198.51.100.7", "1.2.3.4",
                                    key="wrong-key")) == "198.51.100.7"
    # Valid key: leftmost XFF entry is used.
    assert _client_ip(_fake_request("203.0.113.9", "1.2.3.4, 10.0.0.1",
                                    key=TEST_API_KEY)) == "1.2.3.4"
    # Valid key + garbage XFF: falls back to the peer.
    assert _client_ip(_fake_request("198.51.100.7", "not-an-ip",
                                    key=TEST_API_KEY)) == "198.51.100.7"
    # Valid key, no XFF: peer.
    assert _client_ip(_fake_request("198.51.100.7",
                                    key=TEST_API_KEY)) == "198.51.100.7"


def test_no_key_in_any_response():
    """The key value appears in no response body or header,
    across open, protected, and error responses."""
    client = _client()
    for r in (
        client.get("/api/health"),
        client.get("/api/platforms"),
        client.get("/api/platforms", headers=AUTH_HEADERS),
        client.post("/api/extract", json={"url": YOUTUBE_URL}),
        # Authed extract with an unsupported URL: fast 400, no
        # network — auth passes, validation runs.
        client.post("/api/extract", json={"url": "https://example.com/x"},
                    headers=AUTH_HEADERS),
    ):
        assert TEST_API_KEY not in r.text, r.request.url
        assert TEST_API_KEY not in str(r.headers), r.request.url
