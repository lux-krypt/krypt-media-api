"""Tests for GET /ping and the Render self-ping task.

/ping is the minimal liveness probe Render's health check and
the self-ping task hit: open (no auth), no yt-dlp/disk work.
The self-ping tests run against a tiny local HTTP server so no
real Render URL is needed; the interval is shortened via
KRYPT_SELF_PING_INTERVAL_S (default 840 = 14 minutes).
"""

import asyncio
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from krypt import config  # noqa: E402
from krypt.selfping import (  # noqa: E402
    ping_once,
    ping_url,
    self_ping_loop,
    start_self_ping,
)


# ---------------------------------------------------------------------------
# GET /ping
# ---------------------------------------------------------------------------

def test_ping_open_no_auth():
    """200 {"status": "ok"} with no API key at all."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    r = TestClient(app).get("/ping")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_ping_ignores_stale_key_header():
    """A leftover X-KRYPT-Api-Key header changes nothing — /ping
    answers 200 either way."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    r = TestClient(app).get("/ping",
                            headers={"X-KRYPT-Api-Key": "anything-at-all"})
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------

def test_self_ping_config_defaults():
    """RENDER_EXTERNAL_URL unset, interval default 840 s (14 min)."""
    for var in ("RENDER_EXTERNAL_URL", "KRYPT_SELF_PING_INTERVAL_S"):
        assert var not in os.environ, var
    assert config.RENDER_EXTERNAL_URL == ""
    assert config.KRYPT_SELF_PING_INTERVAL_S == 840


def test_ping_url_helper(monkeypatch):
    monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", "")
    assert ping_url() is None
    monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", "   ")
    assert ping_url() is None
    monkeypatch.setattr(config, "RENDER_EXTERNAL_URL",
                        "https://krypt-media-api.onrender.com/")
    assert ping_url() == "https://krypt-media-api.onrender.com/ping"


def test_start_self_ping_disabled_when_url_unset(monkeypatch):
    """No RENDER_EXTERNAL_URL -> no task, (None, None)."""
    monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", "")
    assert start_self_ping() == (None, None)


# ---------------------------------------------------------------------------
# Local counting server (records every GET /ping hit)
# ---------------------------------------------------------------------------

class _CountingHandler(BaseHTTPRequestHandler):
    hits: list = []
    status: int = 200

    def do_GET(self):
        if self.path == "/ping":
            _CountingHandler.hits.append(time.time())
        self.send_response(_CountingHandler.status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"status": "ok"}')

    def log_message(self, *args):
        pass  # keep test output clean


class CountingServer:
    """Context manager: a real HTTP server on 127.0.0.1:0."""

    def __enter__(self):
        _CountingHandler.hits = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          _CountingHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.port}"

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        return False


# ---------------------------------------------------------------------------
# ping_once
# ---------------------------------------------------------------------------

def test_ping_once_success():
    """One attempt against a live server: hit recorded, no raise."""
    import httpx

    with CountingServer() as base:
        async def _run():
            async with httpx.AsyncClient(trust_env=False) as client:
                await ping_once(client, f"{base}/ping")

        asyncio.run(_run())
        assert len(_CountingHandler.hits) == 1


def test_ping_once_failure_never_raises():
    """Server down (closed port): logs a warning, never raises."""
    import httpx

    async def _run():
        async with httpx.AsyncClient(trust_env=False) as client:
            # Port 1 on loopback is (practically) never listening.
            await ping_once(client, "http://127.0.0.1:1/ping")

    asyncio.run(_run())  # would raise if ping_once propagated


# ---------------------------------------------------------------------------
# self_ping_loop (short interval, local server)
# ---------------------------------------------------------------------------

def test_self_ping_loop_pings_repeatedly(monkeypatch):
    """With a 1 s interval the loop hits the server every second."""
    with CountingServer() as base:
        monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", base)
        monkeypatch.setattr(config, "KRYPT_SELF_PING_INTERVAL_S", 1)

        async def _run():
            stop = asyncio.Event()
            task = asyncio.create_task(self_ping_loop(stop))
            await asyncio.sleep(3.0)
            stop.set()
            await asyncio.wait_for(task, timeout=5)

        asyncio.run(_run())
        assert len(_CountingHandler.hits) >= 2, _CountingHandler.hits


# ---------------------------------------------------------------------------
# Lifespan integration: task starts with the app, stops on shutdown
# ---------------------------------------------------------------------------

def test_self_ping_runs_in_lifespan_and_stops_on_shutdown(monkeypatch):
    """The FastAPI lifespan starts the task when the URL is set
    and cancels it cleanly on shutdown (no pings after exit)."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    with CountingServer() as base:
        monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", base)
        monkeypatch.setattr(config, "KRYPT_SELF_PING_INTERVAL_S", 1)

        with TestClient(app) as client:
            assert client.get("/ping").json() == {"status": "ok"}
            time.sleep(3.0)
            hits_during = len(_CountingHandler.hits)
            assert hits_during >= 2, _CountingHandler.hits

        # Lifespan shutdown has run: the task must be stopped.
        time.sleep(1.5)
        assert len(_CountingHandler.hits) == hits_during, (
            "self-ping kept running after shutdown")


def test_lifespan_without_url_starts_no_task(monkeypatch):
    """No RENDER_EXTERNAL_URL: the app still starts (lifespan runs)
    and /ping answers — self-ping is simply disabled."""
    from fastapi.testclient import TestClient

    from krypt.app import app

    monkeypatch.setattr(config, "RENDER_EXTERNAL_URL", "")
    with TestClient(app) as client:
        assert client.get("/ping").status_code == 200
