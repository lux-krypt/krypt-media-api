"""Public-model tests for KRYPT MEDIA DOWNLOADER.

The API is public: no API key, no login, no registration.
Every endpoint must answer without credentials, no endpoint
may return 401, and the app must start with no key configured.
Rate limits are the protection now — they key on the direct
peer IP, and X-Forwarded-For is never trusted.

No network access (all failures are fast 400/404/429
responses from validation or the rate limiter). The real
200/202 extract/job/download flow with no key is covered by
the live tests (tests/test_live.py, RUN_LIVE_TESTS=1) and by
the manual curl verification.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent

YOUTUBE_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


@pytest.fixture(autouse=True)
def _clear_rate_buckets():
    import krypt.app

    krypt.app._rate.clear()


def _client():
    from fastapi.testclient import TestClient

    from krypt.app import app

    return TestClient(app)


def test_platforms_open_no_key():
    r = _client().get("/api/platforms")
    assert r.status_code == 200, r.text
    assert len(r.json()["platforms"]) == 10


def test_no_endpoint_returns_401():
    """Every endpoint answers without credentials — none may
    return 401. Validation still runs (unsupported URLs get
    400, unknown jobs get 404), proving the endpoints are
    reachable, not just open."""
    client = _client()
    job_id = uuid.uuid4().hex
    calls = [
        ("GET /api/platforms",
         lambda: client.get("/api/platforms"), 200),
        ("POST /api/extract (unsupported URL)",
         lambda: client.post("/api/extract",
                             json={"url": "https://example.com/x"}), 400),
        ("POST /api/jobs (unsupported URL)",
         lambda: client.post("/api/jobs",
                             json={"url": "https://example.com/x",
                                   "formatId": "best", "title": ""}), 400),
        ("GET /api/jobs/{id} (unknown job)",
         lambda: client.get(f"/api/jobs/{job_id}"), 404),
        ("GET /api/jobs/{id}/download (unknown job)",
         lambda: client.get(f"/api/jobs/{job_id}/download"), 404),
        ("GET /api/download (unsupported URL)",
         lambda: client.get("/api/download",
                            params={"url": "https://example.com/x",
                                    "formatId": "best"}), 400),
    ]
    for label, call, want in calls:
        r = call()
        assert r.status_code != 401, f"{label}: still 401"
        assert r.status_code == want, f"{label}: got {r.status_code}"
        assert "UNAUTHORIZED" not in r.text, label


def test_stale_key_header_is_ignored():
    """A leftover X-KRYPT-Api-Key header (e.g. from an old
    integration) changes nothing — the endpoint answers 200
    either way."""
    r = _client().get("/api/platforms",
                      headers={"X-KRYPT-Api-Key": "anything-at-all"})
    assert r.status_code == 200, r.text
    assert len(r.json()["platforms"]) == 10


def test_health_has_no_auth_enabled():
    r = _client().get("/api/health")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert "authEnabled" not in d


def _child_env(**overrides):
    env = dict(os.environ)
    env.pop("KRYPT_API_KEY", None)
    env.update(overrides)
    return env


def test_app_starts_without_key():
    """The app must import (and therefore start) with NO key
    configured at all — the key requirement is gone."""
    r = subprocess.run(
        [sys.executable, "-c", "from krypt.app import app; print('ok')"],
        capture_output=True, text=True, env=_child_env(), cwd=ROOT)
    assert r.returncode == 0, r.stderr
    assert "ok" in r.stdout


def test_app_ignores_a_leftover_key():
    """If KRYPT_API_KEY is still set in the environment (e.g.
    left over in the Render dashboard), the app ignores it and
    still starts."""
    r = subprocess.run(
        [sys.executable, "-c", "from krypt.app import app; print('ok')"],
        capture_output=True, text=True,
        env=_child_env(KRYPT_API_KEY="leftover-key-from-before"), cwd=ROOT)
    assert r.returncode == 0, r.stderr
    assert "ok" in r.stdout


def test_rate_limit_bites_without_key_and_spoofed_xff():
    """21 rapid extracts with a fresh spoofed X-Forwarded-For
    each time: the first 20 pass the rate check and fail
    validation (400, unsupported URL); the 21st is rate-limited
    (429). The spoofed header buys no fresh bucket — the limiter
    keys on the peer IP."""
    client = _client()
    statuses = []
    for i in range(21):
        r = client.post(
            "/api/extract", json={"url": "https://example.com/x"},
            headers={"X-Forwarded-For": f"10.0.0.{i}"})
        statuses.append(r.status_code)
    assert statuses[:20] == [400] * 20, statuses
    assert statuses[20] == 429, statuses
    assert client.post(
        "/api/extract", json={"url": "https://example.com/x"},
        headers={"X-Forwarded-For": "10.0.0.99"}).headers.get(
            "Retry-After") == "60"


def _fake_request(peer, xff=None):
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
    """X-Forwarded-For is ignored entirely — the limiter always
    uses the direct peer IP, whatever the header says."""
    from krypt.app import _client_ip

    assert _client_ip(_fake_request("198.51.100.7", "1.2.3.4")) == \
        "198.51.100.7"
    assert _client_ip(_fake_request("198.51.100.7", "not-an-ip")) == \
        "198.51.100.7"
    assert _client_ip(_fake_request("198.51.100.7")) == "198.51.100.7"
    assert _client_ip(_fake_request("203.0.113.9",
                                    "1.2.3.4, 10.0.0.1")) == "203.0.113.9"


def test_cors_allows_any_origin():
    """Default CORS (no CORS_ORIGINS set): any origin gets
    Access-Control-Allow-Origin: *."""
    r = _client().get("/api/platforms",
                      headers={"Origin": "https://example.com"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"


def test_cors_preflight_allows_any_origin():
    """A cross-origin preflight from any origin is answered with
    the wildcard and the methods/headers the API accepts."""
    r = _client().options(
        "/api/extract",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
    assert r.status_code == 200, r.text
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "POST" in r.headers.get("access-control-allow-methods", "")
    assert "content-type" in r.headers.get(
        "access-control-allow-headers", "").lower()
