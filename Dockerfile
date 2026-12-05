# KRYPT MEDIA DOWNLOADER API — Docker image (local / Docker use).
# The primary deployment is Render native (see render.yaml);
# this image is for local development and for hosts that run
# Docker. The FastAPI downloader worker: Python + yt-dlp +
# system FFmpeg (installed via apt, so no 165 MB imageio-ffmpeg
# binary is bundled). The website talks to this service ONLY
# through its Vercel proxy, which injects the API key
# server-side — the browser never calls this service directly,
# and this image never bakes the key in (KRYPT_API_KEY comes
# from the runtime environment; .env is docker-ignored).
#
# Build & run:
#   docker build -t krypt-media-api .
#   docker run -p 8000:8000 --env-file .env krypt-media-api
# Or with compose (see the workspace's docker-compose.yml for
# the equivalent service definition):
#   KRYPT_API_KEY=<key> docker run -p 8000:8000 \
#     -e KRYPT_API_KEY krypt-media-api
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# System ffmpeg (preferred over the imageio-ffmpeg fallback),
# CA certificates, and curl for the HEALTHCHECK probe.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Non-root user: the app never needs root, and downloads must
# not run as root in production.
RUN groupadd -r krypt && useradd -r -g krypt -d /app krypt

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chown -R krypt:krypt /app

USER krypt

EXPOSE 8000

# Readiness: yt-dlp importable, ffmpeg found, temp dir writable,
# enough free disk (KRYPT_MIN_FREE_MB). Render's health check
# uses the cheaper /ping instead.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health/ready || exit 1

CMD ["uvicorn", "krypt.app:app", "--host", "0.0.0.0", "--port", "8000"]
