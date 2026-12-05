"""Render self-ping — keeps a free-tier Render service awake.

Render's free tier spins a web service down after ~15 minutes
without inbound traffic, so the next request pays a cold start
(and a long download job would be interrupted). This background
task pings the service's own /ping endpoint every
KRYPT_SELF_PING_INTERVAL_S seconds (default 840 = 14 minutes),
matching the user's reference behaviour:

    if (process.env.RENDER_EXTERNAL_URL) {
        console.log("🔄 Auto-ping enabled for Render");
        setInterval(() => {
            axios.get(process.env.RENDER_EXTERNAL_URL + '/ping')
                .then(() => console.log("✅ Ping successful"))
                .catch(() => console.log("⚠️ Ping failed"));
        }, 14 * 60 * 1000);
    }

Implemented here as a Python asyncio task (httpx.AsyncClient),
started from the FastAPI lifespan in krypt/app.py — never
JavaScript. It only runs when RENDER_EXTERNAL_URL is set;
unset = disabled (logged at startup). A failed ping is logged
and swallowed — it must never crash the app — and the task is
cancelled cleanly on shutdown.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from . import config

logger = logging.getLogger(__name__)

# Per-attempt timeout (seconds). /ping is a trivial handler; if it
# has not answered in 10 s something is wrong — log and move on.
PING_TIMEOUT_S = 10.0


def ping_url() -> str | None:
    """The full URL to ping, or None when self-ping is disabled."""
    base = (config.RENDER_EXTERNAL_URL or "").strip().rstrip("/")
    if not base:
        return None
    return f"{base}/ping"


async def ping_once(client: httpx.AsyncClient, url: str) -> None:
    """One self-ping attempt. Logs the outcome; never raises."""
    try:
        response = await client.get(url, timeout=PING_TIMEOUT_S)
    except Exception:
        logger.warning("⚠️ Ping failed")
        return
    if response.status_code == 200:
        logger.info("✅ Ping successful")
    else:
        logger.warning("⚠️ Ping failed (status %s)", response.status_code)


async def self_ping_loop(stop: asyncio.Event) -> None:
    """Sleep for the interval, ping, repeat until `stop` is set.

    The first ping happens after one full interval (matching the
    setInterval reference). The interval is read once at start
    and clamped to at least 1 second so a bad value cannot spin.
    """
    url = ping_url()
    if url is None:
        return
    interval = max(1, config.KRYPT_SELF_PING_INTERVAL_S)
    # trust_env=False: an ambient HTTP(S)_PROXY (present in some
    # sandboxes, with credentials) must never carry this request.
    async with httpx.AsyncClient(trust_env=False) as client:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass  # interval elapsed — time to ping
            if stop.is_set():
                break
            await ping_once(client, url)


def start_self_ping() -> tuple[asyncio.Task | None, asyncio.Event | None]:
    """Start the self-ping background task if configured.

    Returns (task, stop_event), or (None, None) when
    RENDER_EXTERNAL_URL is unset. Callers set the event on
    shutdown and await the task. Must be called from async
    code (lifespan) — asyncio.create_task needs a running loop.
    """
    if ping_url() is None:
        logger.info("Self-ping disabled: RENDER_EXTERNAL_URL is not set")
        return None, None
    logger.info("🔄 Auto-ping enabled for Render")
    stop = asyncio.Event()
    task = asyncio.create_task(self_ping_loop(stop))
    return task, stop
