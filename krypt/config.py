"""Environment-based configuration for the KRYPT MEDIA DOWNLOADER API.

Standalone FastAPI service, deployed on Render (see README.md and
render.yaml). Every tunable limit lives here and is read from the
environment, with the documented defaults. Nothing is hardcoded
elsewhere in the app except these defaults — see .env.example
and README.md.

The API is public: no API key, no login, no registration —
anyone may call it directly. CORS defaults to allowing all
origins (CORS_ORIGINS can narrow it). Abuse is bounded by the
rate limits, size/timeout limits and concurrency caps, not by
credentials. The disk guard assumes a real host disk (the
sandbox's /tmp is only 512 MB, so local verification runs with
KRYPT_MIN_FREE_MB lowered — see README.md).
"""

from __future__ import annotations

import os


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


# Deployment environment: "development" relaxes CORS to include
# local origins (127.0.0.1:8000, localhost:8000). Anything else
# behaves as production.
KRYPT_ENV: str = _str("KRYPT_ENV", "production").lower()

# Comma-separated exact origins allowed to call the API
# cross-origin, e.g. "https://example.com, https://other.example".
# Unset or empty = allow ALL origins ("*"): the API is public,
# so any website may call it directly from a browser. Set this
# to narrow access to specific origins.
_raw_cors = os.environ.get("CORS_ORIGINS", "").strip()
if _raw_cors:
    CORS_ORIGINS: list[str] = [
        o.strip() for o in _raw_cors.split(",") if o.strip()
    ]
else:
    CORS_ORIGINS: list[str] = ["*"]

# Download size cap (megabytes). Enforced with yt-dlp's
# max_filesize (aborts early) and a post-download size check.
KRYPT_MAX_DOWNLOAD_MB: int = _int("KRYPT_MAX_DOWNLOAD_MB", 400)
MAX_BYTES: int = KRYPT_MAX_DOWNLOAD_MB * 1024 * 1024

# Per-request timeouts (seconds). Extraction gets 90s because
# the YouTube player-client fallback (web, then android, then
# ios) can take well over 30s when YouTube is slow to respond
# from a datacenter IP; cutting it off at 30s turns a slow-but-
# working extraction into a 504.
KRYPT_EXTRACT_TIMEOUT_S: int = _int("KRYPT_EXTRACT_TIMEOUT_S", 90)
KRYPT_DOWNLOAD_TIMEOUT_S: int = _int("KRYPT_DOWNLOAD_TIMEOUT_S", 600)

# How many downloads (legacy endpoint + jobs) may run at once.
# Further attempts get 429 with Retry-After.
KRYPT_MAX_CONCURRENT_DOWNLOADS: int = _int("KRYPT_MAX_CONCURRENT_DOWNLOADS", 2)

# Rate limits, per IP per minute.
KRYPT_RATE_LIMIT_EXTRACT_PER_MIN: int = _int("KRYPT_RATE_LIMIT_EXTRACT_PER_MIN", 20)
KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN: int = _int("KRYPT_RATE_LIMIT_DOWNLOAD_PER_MIN", 5)
# Job-status polling is a cheap dict lookup, but it is still
# bounded so a tight loop cannot hammer the process. The frontend
# polls once a second (60/min) per active download.
KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN: int = _int(
    "KRYPT_RATE_LIMIT_JOB_STATUS_PER_MIN", 180)

# How many extractions may run at once (yt-dlp runs in threads;
# unbounded concurrent extraction would exhaust threads/CPU).
KRYPT_MAX_CONCURRENT_EXTRACTS: int = _int("KRYPT_MAX_CONCURRENT_EXTRACTS", 4)

# No API key, no authentication: the API is public by design
# (see the module docstring). There is deliberately no
# KRYPT_API_KEY setting — if one is present in the environment
# (e.g. left over in the Render dashboard) it is ignored.

# Render self-ping — keeps a free-tier Render service awake.
# Render's free tier spins a web service down after ~15 minutes
# without inbound traffic, so the app pings its own /ping
# endpoint every KRYPT_SELF_PING_INTERVAL_S seconds (default 840
# = 14 minutes) while it runs — see krypt/selfping.py. Only
# active when RENDER_EXTERNAL_URL is set; unset = self-ping
# disabled (logged at startup). RENDER_EXTERNAL_URL is set
# automatically by Render for the web service (its public
# onrender.com URL, e.g. https://krypt-media-api.onrender.com);
# it can also be set manually in the dashboard.
RENDER_EXTERNAL_URL: str = _str("RENDER_EXTERNAL_URL", "")
KRYPT_SELF_PING_INTERVAL_S: int = _int("KRYPT_SELF_PING_INTERVAL_S", 840)

# Temp-file lifetime (seconds). The janitor deletes registered
# temp dirs older than this, and purges expired jobs. Must stay
# safely above KRYPT_DOWNLOAD_TIMEOUT_S (600 s) or the janitor
# can sweep a temp dir mid-download — default 900 s.
KRYPT_TEMP_TTL_SECONDS: int = _int("KRYPT_TEMP_TTL_SECONDS", 900)
KRYPT_JOB_TTL_SECONDS: int = _int("KRYPT_JOB_TTL_SECONDS", 1800)

# Minimum free space (MB) on the temp filesystem before a
# download may start; below it the API answers 507.
KRYPT_MIN_FREE_MB: int = _int("KRYPT_MIN_FREE_MB", 1024)

# In-memory job store cap (oldest job evicted first).
MAX_JOBS: int = 100
