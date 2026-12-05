"""Temporary diagnostic: raw connectivity probe for YouTube.

YouTube extraction hangs on Render (Oregon) before any HTTP
data — every player client times out with no stderr — while
other platforms extract fine from the same service, so general
outbound connectivity works. This probe separates the failure
into its layers for two hardcoded hosts only (no user-supplied
host, so it cannot be used to probe arbitrary sites):

  DNS  — resolve the hostname (getaddrinfo, IPv4 only, matching
         the extractor's --force-ipv4) and report the IPs.
  TCP  — open a TCP connection to the first resolved IP on
         port 443 and report whether the connect succeeds.
  HTTP — HTTPS GET to https://<host>/ with httpx (no redirects)
         and report the status code.

Each step is capped at 10 seconds, so a hang is reported as a
timeout instead of hanging the request. The two hosts are
probed concurrently; worst case the endpoint takes ~30 s.

TEMPORARY: remove this module and its route once the Render
YouTube diagnosis is settled. It is not part of the public API
surface and is not documented in the README.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
import time

import httpx

# Per-step timeout (seconds). A step that has not finished in
# 10 s is reported as a timeout — the interesting signal here
# is exactly whether a step hangs.
STEP_TIMEOUT_S = 10.0

# Hardcoded hosts only. www.youtube.com is the failing case;
# www.tiktok.com is the control (known to extract fine from
# Render), so a DNS/TCP/HTTP failure on one but not the other
# isolates a YouTube-specific block.
_DIAG_HOSTS = {"youtube": "www.youtube.com", "tiktok": "www.tiktok.com"}


def _timed(ok: bool, started: float, **detail) -> dict:
    """One step result: ok flag, real elapsed seconds, details."""
    return {"ok": ok, "seconds": round(time.monotonic() - started, 3),
            **detail}


async def _resolve(host: str) -> dict:
    """DNS step: getaddrinfo in a thread, capped at 10 s.

    getaddrinfo is a blocking call that ignores socket timeouts,
    so it runs in a thread and asyncio.wait_for caps the wait.
    (A hung lookup leaves the thread running in the background;
    the endpoint still returns after the timeout.)"""
    started = time.monotonic()
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, 443,
                              socket.AF_INET, socket.SOCK_STREAM),
            timeout=STEP_TIMEOUT_S)
    except asyncio.TimeoutError:
        return _timed(False, started,
                      error="timeout after 10s (DNS lookup hung)")
    except Exception as exc:  # noqa: BLE001 — report any resolver error
        return _timed(False, started,
                      error=f"{type(exc).__name__}: {exc}")
    ips = sorted({info[4][0] for info in infos})
    return _timed(True, started, ips=ips[:5], count=len(ips))


async def _tcp_connect(ip: str) -> dict:
    """TCP step: connect to the resolved IP on port 443, capped
    at 10 s. The connection is closed immediately — this only
    proves the TCP handshake reaches the host."""
    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, 443), timeout=STEP_TIMEOUT_S)
    except asyncio.TimeoutError:
        return _timed(False, started,
                      error="timeout after 10s (TCP connect hung)")
    except Exception as exc:  # noqa: BLE001 — report any connect error
        return _timed(False, started,
                      error=f"{type(exc).__name__}: {exc}")
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass
    return _timed(True, started, ip=ip, port=443)


async def _https_get(host: str) -> dict:
    """HTTP step: HTTPS GET https://<host>/ with httpx, no
    redirects, capped at 10 s. Reports the status code only —
    the body is discarded, never logged.

    verify uses the OS trust store (ssl.create_default_context
    honours SSL_CERT_FILE), matching yt-dlp's --compat-options
    no-certifi, so a sandbox egress CA verifies correctly.
    trust_env=False: an ambient HTTP(S)_PROXY must never carry
    this request — the point is to test direct connectivity."""
    started = time.monotonic()
    ctx = ssl.create_default_context()
    try:
        async with httpx.AsyncClient(verify=ctx, trust_env=False,
                                     follow_redirects=False) as client:
            response = await asyncio.wait_for(
                client.get(f"https://{host}/", timeout=STEP_TIMEOUT_S),
                timeout=STEP_TIMEOUT_S)
    except asyncio.TimeoutError:
        return _timed(False, started, error="timeout after 10s")
    except httpx.TimeoutException:
        return _timed(False, started, error="timeout after 10s")
    except Exception as exc:  # noqa: BLE001 — report any HTTP error
        return _timed(False, started,
                      error=f"{type(exc).__name__}: {exc}")
    return _timed(True, started, status=response.status_code)


async def _probe_host(host: str) -> dict:
    """DNS -> TCP -> HTTP for one host. TCP needs the DNS
    result; HTTP runs its own DNS+TCP and is an independent
    end-to-end check of the HTTPS layer, so it always runs."""
    dns = await _resolve(host)
    if dns.get("ok") and dns.get("ips"):
        tcp = await _tcp_connect(dns["ips"][0])
    else:
        tcp = {"ok": False, "seconds": 0.0,
               "error": "skipped: no resolved IP (DNS step failed)"}
    http = await _https_get(host)
    return {"dns": dns, "tcp": tcp, "http": http}


async def youtube_diag() -> dict:
    """Probe both hosts concurrently and return the combined
    result: {"youtube": {...}, "tiktok": {...}}."""
    youtube, tiktok = await asyncio.gather(
        _probe_host(_DIAG_HOSTS["youtube"]),
        _probe_host(_DIAG_HOSTS["tiktok"]))
    return {"youtube": youtube, "tiktok": tiktok}
