"""OmegaTech fallback extraction provider for KRYPT MEDIA API.

The API tries one provider first per platform (see
platforms.PREFERRED_PROVIDER, chosen by measured live
timings) — OmegaTech first for YouTube, TikTok and X, native
yt-dlp first for the rest — and the other provider when the
first fails, times out, or returns no usable formats.
OmegaTech's public resolver endpoints need no auth and no key,
so the API stays public and keyless.

Two resolvers, tried in order:
  1. Universal (primary): GET /api/download/all?action=resolve
     &url=<encoded>&engine=auto
  2. Alt (secondary): GET /api/download/All-downloader-v2
     ?action=resolve&url=<encoded>

Both return {"statusCode": 200, "success": true, "data": {...}}
on success and HTTP 500 with success=false when they cannot
resolve a URL (e.g. Vimeo, Reddit, Dailymotion all fail on
both — there is no fallback for those; the API then returns an
honest error).

The provider's media URLs are tokenized and may expire, so
they are NEVER returned to users and NEVER cached or reused
across requests. Every download re-resolves the source URL to
get a fresh provider URL (see download_format). Users only
ever see KRYPT MEDIA API URLs: the extract response carries a
/api/media/<token> downloadUrl per OmegaTech format, and the
token maps server-side to a (source URL, format id) pair.

Nothing here bypasses DRM, logins, or access controls: the
resolvers only return what the provider can fetch publicly,
and a provider failure is reported honestly. No credentials,
no cookies, no tokens are hardcoded or stored.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import config
from .extractor import ExtractionError, _human_size

logger = logging.getLogger(__name__)

UNIVERSAL_RESOLVE_URL = "https://api.omegatech.app/api/download/all"
ALT_RESOLVE_URL = "https://api.omegatech.app/api/download/All-downloader-v2"

# Overall budget for one resolve() call (both resolvers together).
# The extract endpoint gives the fallback its own window after
# native fails; universal gets the larger share because it is
# the primary resolver.
RESOLVE_BUDGET_S = 60.0
UNIVERSAL_TIMEOUT_S = 35.0
ALT_TIMEOUT_S = 25.0

# Download of one provider media file: connect must be quick,
# the transfer itself may take a while (a large video on a slow
# link); the caller (API layer) bounds the whole download at
# KRYPT_DOWNLOAD_TIMEOUT_S (600 s).
_DOWNLOAD_TIMEOUT = httpx.Timeout(600.0, connect=30.0)

_USER_AGENT = "KRYPT-MEDIA-API/1.0"


def _httpx_client() -> httpx.AsyncClient:
    """httpx client for OmegaTech requests, built explicitly
    instead of relying on trust_env.

    Why not trust_env=False (the self-ping pattern)? In this
    sandbox, outbound HTTPS has no direct route: it must go
    through the egress proxy named by HTTPS_PROXY, with TLS
    verified against SSL_CERT_FILE. trust_env=False ignores
    both, so a direct TLS handshake hits the egress gateway's
    plain proxy protocol and fails with WRONG_VERSION_NUMBER.
    Why not trust_env=True (the default)? httpx's environment
    parsing chokes on this sandbox's no_proxy list (bracketed
    IPv6 entries like [::1] raise InvalidURL), so the request
    never starts. Passing proxy= and verify= explicitly gets
    the working behaviour of curl in both environments: in the
    sandbox it uses the egress proxy + CA bundle; on Render
    neither variable is set, so it connects directly with
    certifi's bundle. The proxy URL may contain the egress
    proxy's own credential — it is read from the environment,
    never hardcoded, and never logged."""
    proxy = (
        os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy")
    )
    verify = os.environ.get("SSL_CERT_FILE") or True
    return httpx.AsyncClient(proxy=proxy or None, verify=verify,
                             follow_redirects=True)

# Extensions the provider may report. Used to sanity-check an
# extension inferred from a media URL's path: anything outside
# these sets falls back to the per-type default.
_VIDEO_EXTS = {"mp4", "webm", "mov", "mkv"}
_AUDIO_EXTS = {"m4a", "mp3", "opus", "ogg", "wav", "aac"}
_IMAGE_EXTS = {"jpg", "jpeg", "png", "webp"}

_MIME_EXT = {
    "video/mp4": "mp4", "video/webm": "webm",
    "video/quicktime": "mov", "video/x-matroska": "mkv",
    "audio/mpeg": "mp3", "audio/mp4": "m4a",
    "audio/x-m4a": "m4a", "audio/ogg": "ogg",
    "audio/opus": "opus", "audio/wav": "wav",
    "audio/aac": "aac",
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
}

_DIM_RE = re.compile(r"(\d{2,5})\s*[x×]\s*(\d{2,5})")
_HEIGHT_RE = re.compile(r"^(\d{2,5})p?$")
_FORMAT_ID_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_+\-]+")


def _short_url(url: str) -> str:
    """Host only, for logs. Provider URLs are tokenized and
    signed — the token/signature can appear in the query
    string OR the path — so nothing but the host is ever
    logged."""
    try:
        return urlparse(url).netloc or "url"
    except Exception:
        return "url"


# Hostnames that are never a legitimate provider media host.
_BLOCKED_SUFFIXES = (".local", ".internal", ".lan")


def _validate_provider_url(url: str) -> None:
    """Defense-in-depth SSRF guard for a provider media URL.

    Provider URLs come from OmegaTech (a trusted source), but
    a malicious or compromised provider response must not be
    able to point the server at internal services (e.g. the
    cloud metadata endpoint 169.254.169.254). Reject the URL
    when its scheme is not http/https, its hostname is empty,
    "localhost", or ends with a private suffix, or it is an IP
    literal that is loopback, private, link-local, or
    reserved. Only the hostname / IP literal is inspected —
    no DNS lookup is done, so this cannot be bypassed by a
    slow or spoofed resolver and adds no latency. Raises
    ExtractionError (never fetches) on any rejection."""
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise ExtractionError(
            "The provider returned an unusable media link.") from exc
    if parsed.scheme not in ("http", "https"):
        raise ExtractionError(
            "The provider returned an unusable media link.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost":
        raise ExtractionError(
            "The provider returned an unusable media link.")
    if host.endswith(_BLOCKED_SUFFIXES):
        raise ExtractionError(
            "The provider returned an unusable media link.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # a hostname, not an IP literal — allowed
    if (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        raise ExtractionError(
            "The provider returned an unusable media link.")


def public_format(fmt: dict | None) -> dict | None:
    """The public-safe view of a normalized format: everything
    a caller may store or return, with the internal
    provider_url stripped. Returns None for a None input."""
    if fmt is None:
        return None
    return {k: fmt.get(k) for k in (
        "id", "label", "ext", "type", "quality", "width", "height",
        "filesize", "filesizeLabel")}


def quality_note(requested_id: str, actual: dict | None) -> str | None:
    """Human-readable note when the downloaded quality differs
    from the requested one, else None.

    The aliases "best"/"omega-best" mean "the best available
    video" and "audio"/"omega-audio" mean "the audio track", so
    any video (resp. audio) satisfies them and there is no
    substitution. A specific "omega-<quality>" id is only
    satisfied by that exact id; anything else is a
    substitution and is reported (e.g. "Requested 1080p was
    unavailable; downloaded 360p instead."). An unknown id
    (e.g. a stale native id) that fell back to the best video
    is also reported."""
    if actual is None:
        return None
    actual_id = actual.get("id") or ""
    if requested_id in ("best", "omega-best"):
        return None
    if requested_id in ("audio", "omega-audio"):
        return None
    if requested_id == actual_id:
        return None
    requested_label = requested_id[len("omega-"):] \
        if requested_id.startswith("omega-") else requested_id
    actual_label = actual.get("label") or actual_id
    return (f"Requested {requested_label} was unavailable; "
            f"downloaded {actual_label} instead.")


def _to_int(value) -> int | None:
    """Coerce a provider size (int, or a numeric string such as
    "14800000") to int; None when absent or not numeric."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _infer_ext(url: str | None, mime_type: str | None,
               kind: str) -> str:
    """Extension for a provider media entry: the entry's own
    extension field when present, else the mime_type, else the
    URL path suffix, else the per-type default. Provider URLs
    are often tokenized with no extension in the path (e.g.
    tiktokcdn signed URLs), so the default is common there."""
    if mime_type:
        ext = _MIME_EXT.get(str(mime_type).strip().lower())
        if ext:
            return ext
    if url:
        try:
            suffix = Path(urlparse(url).path).suffix.lstrip(".").lower()
        except Exception:
            suffix = ""
        if suffix and suffix in (_VIDEO_EXTS | _AUDIO_EXTS | _IMAGE_EXTS):
            return suffix
    return {"video": "mp4", "audio": "mp3", "image": "jpg"}[kind]


def _parse_dims(quality, label) -> tuple[int | None, int | None]:
    """(width, height) from a quality/label string: "720x1280"
    gives both; "1080" or "1080p" gives height only. (None, None)
    when neither carries dimensions (e.g. TikTok's nulls)."""
    for text in (label, quality):
        if not text:
            continue
        m = _DIM_RE.search(str(text))
        if m:
            return int(m.group(1)), int(m.group(2))
    for text in (quality, label):
        if not text:
            continue
        m = _HEIGHT_RE.match(str(text).strip())
        if m:
            return None, int(m.group(1))
    return None, None


def _quality_label(entry: dict, kind: str) -> str:
    """Display label for a media entry. The provider label when
    it is informative ("1080p", "HD"); a height ("1080" ->
    "1080p") when only quality is given; "Best quality" when
    neither is given (TikTok/Instagram/Facebook/X often return
    null quality and label)."""
    label = entry.get("label")
    if label and str(label).strip():
        return str(label).strip()
    quality = entry.get("quality")
    if quality and str(quality).strip():
        q = str(quality).strip()
        return f"{q}p" if q.isdigit() else q
    return "Best quality"


def _audio_label(entry: dict, ext: str) -> str:
    """Display label for an audio entry. A provider label of
    "m4a" is just the extension restated, not a label — in that
    case use the bitrate ("128" -> "Audio (128 kbps)") or a
    plain "Audio only (MP3)"."""
    label = entry.get("label")
    if label and str(label).strip():
        lab = str(label).strip()
        if lab.lower() != ext.lower():
            return lab
    quality = entry.get("quality")
    if quality and str(quality).strip().isdigit():
        return f"Audio ({str(quality).strip()} kbps)"
    return f"Audio only ({ext.upper()})"


def _omega_id(label: str) -> str:
    """Format id for one OmegaTech quality: "omega-<label>"
    with anything outside the API's format-id whitelist
    replaced by "-". "1080p" -> "omega-1080p", "HD" ->
    "omega-HD", "HD 720p" -> "omega-HD-720p"."""
    clean = _FORMAT_ID_SANITIZE_RE.sub("-", str(label or "")).strip("-")
    return f"omega-{clean or 'q'}"[:64]


def _entry_format(entry: dict, kind: str, format_id: str,
                  label: str) -> dict | None:
    """One provider media entry -> a normalized format dict.
    Returns None when the entry has no usable URL. The
    provider_url is INTERNAL ONLY: the API layer strips it
    before anything reaches a user."""
    url = entry.get("url")
    if not url or not str(url).startswith(("http://", "https://")):
        return None
    ext = entry.get("extension") or _infer_ext(
        str(url), entry.get("mime_type"), kind)
    ext = str(ext).strip(".").lower() or (
        {"video": "mp4", "audio": "mp3", "image": "jpg"}[kind])
    width, height = _parse_dims(entry.get("quality"), entry.get("label"))
    size = _to_int(entry.get("size"))
    # "quality" is the provider's quality string when present
    # (e.g. "1080"), else the display label when it is
    # informative, else None. It is what the job status and
    # the X-Krypt-Quality header report as the actual quality.
    quality = entry.get("quality")
    if quality is not None and str(quality).strip():
        quality = str(quality).strip()
    elif label and label != "Best quality":
        quality = label
    else:
        quality = None
    return {
        "id": format_id,
        "label": label,
        "ext": ext,
        "type": kind,
        "quality": quality,
        "width": width,
        "height": height,
        "filesize": size,
        "filesizeLabel": _human_size(size),
        "provider_url": str(url),
    }


def _dedupe(entries: list[dict]) -> list[dict]:
    """Drop entries with a duplicate URL, keeping the first."""
    seen: set[str] = set()
    out: list[dict] = []
    for e in entries:
        url = e.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(e)
    return out


def _classify_medias(medias: list[dict]) -> tuple[list, list, list]:
    """Split a combined "medias" list into (video, audio, image)
    by each entry's "type" field. Only used when the provider
    gives no separate video/audio/image lists (the universal
    resolver's "medias" is normally just the union of those
    three, so this is a fallback, not the main path)."""
    video, audio, image = [], [], []
    for e in medias or []:
        t = str(e.get("type") or "").lower()
        if t == "video":
            video.append(e)
        elif t == "audio":
            audio.append(e)
        elif t == "image":
            image.append(e)
    return video, audio, image


def _video_format_id(entry: dict, label: str) -> str:
    """Format id for one video entry. When the entry carries a
    specific quality/label, the id encodes it ("omega-1080p",
    "omega-360p", "omega-HD") so the exact quality the user
    selected is preserved all the way to the download — the
    downloader can then check whether that quality is still
    available on re-resolve. Only when the entry has no usable
    quality or label at all (e.g. TikTok, where both are null)
    does the id fall back to the generic "omega-best"."""
    if not entry.get("quality") and not entry.get("label"):
        return "omega-best"
    return _omega_id(label)


def _build_formats(video: list[dict], audio: list[dict],
                   image: list[dict]) -> list[dict]:
    """Normalized format list from classified provider entries.

    Video: every entry gets a SPECIFIC id encoding its quality
    ("omega-1080p", "omega-360p", "omega-HD"), highest quality
    first — the "best" video is simply the first entry in the
    list, not a separate generic id. Only a video entry with no
    usable quality or label at all (TikTok/Instagram, where
    both are null) gets the generic "omega-best" id, because
    there is no specific quality to preserve. Audio: one
    "omega-audio" entry (the largest when several). Image (only
    when there is no video): one "omega-best" image entry, the
    largest available. The "omega-" prefix is deliberate: it
    makes an OmegaTech format unambiguous, so a job or proxy
    download for that id goes straight to OmegaTech instead of
    trying native yt-dlp first (which, for YouTube on Render,
    would succeed slowly at a lower quality and never fall back).
    """
    formats: list[dict] = []
    video = _dedupe(video)
    # Highest quality first (height desc; unknown height last).
    video.sort(key=lambda e: (_parse_dims(
        e.get("quality"), e.get("label"))[1] or 0), reverse=True)
    for entry in video:
        label = _quality_label(entry, "video")
        fmt = _entry_format(entry, "video",
                            _video_format_id(entry, label), label)
        if fmt is not None:
            formats.append(fmt)
    audio = _dedupe(audio)
    if audio:
        # Largest audio entry (by size; unknown size sorts last).
        audio.sort(key=lambda e: _to_int(e.get("size")) or 0, reverse=True)
        entry = audio[0]
        ext = entry.get("extension") or _infer_ext(
            entry.get("url"), entry.get("mime_type"), "audio")
        fmt = _entry_format(entry, "audio", "omega-audio",
                            _audio_label(entry, str(ext).lower()))
        if fmt is not None:
            formats.append(fmt)
    if not formats:
        # Image-only result (e.g. a Pinterest pin the provider
        # could only fetch as an image): one "omega-best" image.
        image = _dedupe(image)
        if image:
            image.sort(key=lambda e: _to_int(e.get("size")) or 0,
                       reverse=True)
            entry = image[0]
            fmt = _entry_format(entry, "image", "omega-best",
                                _quality_label(entry, "image")
                                if entry.get("label") else
                                "Original quality")
            if fmt is not None:
                formats.append(fmt)
    return formats


def _normalized(provider_platform, title, author, thumbnail,
                duration, engine, video, audio, image) -> dict | None:
    """Assemble the normalized result dict, or None when the
    entries contain no usable media at all."""
    formats = _build_formats(video, audio, image)
    if not formats:
        return None
    return {
        "provider": "omegatech",
        "engine": engine,
        "platform": provider_platform,
        "title": (title or "Untitled media").strip() or "Untitled media",
        "author": author,
        "thumbnail": thumbnail,
        "duration": _to_int(duration),
        "formats": formats,
    }


def _normalize_universal(data: dict) -> dict | None:
    """Universal resolver payload -> normalized result (or None
    when it holds no usable media). "medias" is the union of
    the three lists, so it is only consulted when all three
    are empty."""
    if not isinstance(data, dict):
        return None
    video = data.get("video") or []
    audio = data.get("audio") or []
    image = data.get("image") or []
    if not video and not audio and not image:
        video, audio, image = _classify_medias(data.get("medias") or [])
    return _normalized(
        data.get("platform"), data.get("title"), data.get("author"),
        data.get("thumbnail"), data.get("duration"),
        data.get("engine") or "universal",
        video, audio, image)


def _normalize_alt(data: dict) -> dict | None:
    """Alt resolver payload -> normalized result (or None when
    it holds no usable media). The alt shape carries one
    videoUrl, one audioUrl, and an optional qualities list
    (e.g. X: HD 720x1280 + SD 480x852)."""
    if not isinstance(data, dict):
        return None
    qualities = data.get("qualities") or []
    video: list[dict] = []
    for q in qualities:
        if not isinstance(q, dict) or not q.get("url"):
            continue
        video.append({
            "type": "video", "url": q.get("url"),
            "quality": q.get("quality"), "label": q.get("label"),
            "size": q.get("size"), "extension": q.get("extension"),
        })
    if not video and data.get("videoUrl"):
        video.append({
            "type": "video", "url": data.get("videoUrl"),
            "quality": None, "label": None, "size": None,
            "extension": None,
        })
    audio: list[dict] = []
    if data.get("audioUrl"):
        audio.append({
            "type": "audio", "url": data.get("audioUrl"),
            "quality": None, "label": None, "size": None,
            "extension": None,
        })
    return _normalized(
        data.get("platform"), data.get("title"), data.get("author"),
        data.get("thumbnail"), data.get("duration"), "alt",
        video, audio, [])


async def _fetch_json(base_url: str, params: dict,
                      timeout: float) -> dict | None:
    """One resolver GET. Returns the parsed JSON on HTTP 200,
    else None (non-200, bad JSON, timeout, network error).
    Failures are logged at WARNING — the caller tries the next
    resolver or reports the extraction as unavailable."""
    try:
        async with _httpx_client() as client:
            resp = await client.get(base_url, params=params,
                                    timeout=timeout,
                                    headers={"User-Agent": _USER_AGENT})
    except Exception as exc:
        logger.warning("omegatech fetch failed: url=%s error=%s",
                       base_url, exc)
        return None
    if resp.status_code != 200:
        logger.warning("omegatech fetch failed: url=%s status=%s",
                       base_url, resp.status_code)
        return None
    try:
        payload = resp.json()
    except ValueError:
        logger.warning("omegatech fetch failed: url=%s (bad JSON)",
                       base_url)
        return None
    if not isinstance(payload, dict):
        logger.warning("omegatech fetch failed: url=%s "
                       "(unexpected JSON shape)", base_url)
        return None
    return payload


def _payload_usable(payload: dict | None) -> dict | None:
    """The "data" of a resolver payload when it reports
    success, else None. A resolver that answers success=false
    (or HTTP 500, handled in _fetch_json) is a failure, not a
    result — the caller tries the next resolver."""
    if not payload:
        return None
    if payload.get("success") is not True:
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


async def resolve(source_url: str,
                  timeout: float = RESOLVE_BUDGET_S) -> dict | None:
    """Resolve a source URL through OmegaTech, universal first,
    then alt. Returns a NORMALIZED dict (never the raw provider
    JSON) with at least one usable format, or None when both
    resolvers fail or return no usable media.

    Universal returning only an image (no video/audio) does not
    end the attempt: the alt resolver is tried next, because
    for some URLs (e.g. a Pinterest video pin) universal can
    only fetch the image while alt returns the video. If alt
    also fails, the universal image result is used rather than
    returning nothing.

    `timeout` is the overall budget for both resolvers; each
    resolver is capped so the two together fit inside it.
    Provider URLs are never logged in full (they carry
    tokens) and never leave this module except inside the
    normalized dict's internal provider_url field, which the
    API layer strips before responding.
    """
    deadline = time.monotonic() + max(1.0, timeout)
    short = source_url if len(source_url) <= 150 else source_url[:147] + "..."
    image_fallback: dict | None = None

    # --- universal (primary) ---
    remaining = deadline - time.monotonic()
    if remaining > 1:
        started = time.monotonic()
        payload = await _fetch_json(
            UNIVERSAL_RESOLVE_URL,
            {"action": "resolve", "url": source_url, "engine": "auto"},
            timeout=min(UNIVERSAL_TIMEOUT_S, remaining))
        data = _payload_usable(payload)
        result = _normalize_universal(data) if data else None
        if result is not None:
            has_media = any(f["type"] in ("video", "audio")
                            for f in result["formats"])
            if has_media:
                logger.info(
                    "omegatech resolve ok: resolver=universal "
                    "engine=%s duration=%.1fs url=%s formats=%d",
                    result["engine"], time.monotonic() - started,
                    short, len(result["formats"]))
                return result
            # Image-only: hold it, try alt for a video first.
            image_fallback = result
            logger.info(
                "omegatech resolve partial: resolver=universal "
                "image-only duration=%.1fs url=%s (trying alt)",
                time.monotonic() - started, short)
        else:
            logger.warning(
                "omegatech resolve failed: resolver=universal "
                "duration=%.1fs url=%s", time.monotonic() - started,
                short)

    # --- alt (secondary) ---
    remaining = deadline - time.monotonic()
    if remaining > 1:
        started = time.monotonic()
        payload = await _fetch_json(
            ALT_RESOLVE_URL,
            {"action": "resolve", "url": source_url},
            timeout=min(ALT_TIMEOUT_S, remaining))
        data = _payload_usable(payload)
        result = _normalize_alt(data) if data else None
        if result is not None:
            logger.info(
                "omegatech resolve ok: resolver=alt duration=%.1fs "
                "url=%s formats=%d",
                time.monotonic() - started, short, len(result["formats"]))
            return result
        logger.warning(
            "omegatech resolve failed: resolver=alt duration=%.1fs "
            "url=%s", time.monotonic() - started, short)

    if image_fallback is not None:
        logger.info("omegatech resolve ok: resolver=universal "
                    "(image-only fallback) url=%s formats=%d",
                    short, len(image_fallback["formats"]))
        return image_fallback
    logger.warning("omegatech resolve failed: both resolvers url=%s",
                   short)
    return None


def _pick_format(formats: list[dict], format_id: str) -> dict | None:
    """The format to download for a requested id.

    Fallback rule: "best"/"omega-best" is the best video (or
    the audio/image when there is no video); "audio"/
    "omega-audio" is the audio track; "omega-<quality>" is
    that exact quality. When a specific "omega-<quality>" id
    is not present in the fresh resolve, the best available
    video is picked instead (logged) — the caller detects the
    substitution by comparing the requested id to the picked
    format's id (see quality_note). An audio request with no
    audio available returns None (video is never substituted
    for audio). Anything else (a stale native id, a concrete
    yt-dlp id) falls back to the best video and logs it.
    Returns None only when no format can satisfy the request
    (e.g. "audio" when the provider returned no audio, or a
    video request when no video is available)."""
    if not formats:
        return None
    if format_id in ("best", "omega-best"):
        for f in formats:
            if f["id"] in ("best", "omega-best"):
                return f
        for f in formats:
            if f["type"] == "video":
                return f
        return formats[0]
    if format_id in ("audio", "omega-audio"):
        for f in formats:
            if f["id"] in ("audio", "omega-audio") or f["type"] == "audio":
                return f
        return None
    for f in formats:
        if f["id"] == format_id:
            return f
    # Unknown id (e.g. a native yt-dlp format id from an earlier
    # extract): best video, logged so the substitution is visible.
    for f in formats:
        if f["type"] == "video":
            logger.warning(
                "omegatech download: format %s not in provider "
                "result — falling back to best video", format_id)
            return f
    logger.warning(
        "omegatech download: format %s not in provider result "
        "and no video available", format_id)
    return None


def _best_alternative_video(formats: list[dict],
                            failed_id: str) -> dict | None:
    """Best alternative video format: the highest-quality video
    (by height; unknown height sorts last) whose id differs
    from failed_id, else None. Used when the provider cannot
    serve the selected file — the fallback is always the best
    remaining video, never a lower one picked at random."""
    best = None
    for f in formats:
        if f["type"] != "video" or f["id"] == failed_id:
            continue
        if best is None or (f.get("height") or 0) > (best.get("height") or 0):
            best = f
    return best


class _FormatUnavailable(ExtractionError):
    """Internal: the provider answered 422, 404, or 410 for a
    media file — that quality is not servable, not a transient
    failure. Carries the HTTP status so the caller can log the
    substitution; the user-facing message stays generic."""
    def __init__(self, status: int):
        super().__init__("The download failed. Try again.",
                         code="FORMAT_UNAVAILABLE")
        self.status = status


async def _fetch_format(source_url: str, fmt: dict, dest_path: str,
                        short: str) -> tuple[str, dict | None]:
    """Fetch one provider format's media URL to a file.

    The provider media URL is validated by
    _validate_provider_url before any fetch (SSRF guard).
    `dest_path` may omit the extension — the format's
    extension is appended and the ACTUAL path is returned.
    The file is streamed (never loaded whole into memory),
    aborted over the KRYPT_MAX_DOWNLOAD_MB cap, verified
    non-empty (and, for MP4-family containers, checked for an
    ftyp box near the start), and the partial file is removed
    on any failure. Raises _FormatUnavailable when the provider
    answers 422/404/410 (that file is not servable), and
    ExtractionError on any other failure. Returns
    (actual_file_path, actual_format) where actual_format is
    the public-safe format dict that was ACTUALLY downloaded
    (id, label, ext, type, quality, filesize, ... — no
    provider_url), or (path, None) only when no format info
    exists (should not happen).
    """
    provider_url = fmt["provider_url"]
    _validate_provider_url(provider_url)
    logger.info(
        "omegatech download: provider_url=%s format=%s (%s) url=%s",
        _short_url(provider_url), fmt["id"], fmt["label"], short)

    dest = Path(dest_path)
    if not dest.suffix:
        dest = dest.with_suffix("." + fmt["ext"])
    max_bytes = config.MAX_BYTES
    written = 0
    try:
        async with _httpx_client() as client:
            async with client.stream(
                    "GET", provider_url, timeout=_DOWNLOAD_TIMEOUT,
                    headers={"User-Agent": _USER_AGENT}) as resp:
                if resp.status_code in (422, 404, 410):
                    # The provider cannot serve this file at all
                    # — not a transient failure. The caller may
                    # fall back to another quality.
                    raise _FormatUnavailable(resp.status_code)
                if resp.status_code != 200:
                    raise ExtractionError(
                        "The download failed. Try again.")
                total = resp.headers.get("content-length")
                if total is not None:
                    try:
                        if int(total) > max_bytes:
                            raise ExtractionError(
                                "This file is too large to download "
                                "through the server "
                                f"(over {config.KRYPT_MAX_DOWNLOAD_MB} MB).",
                                code="TOO_LARGE")
                    except ValueError:
                        pass
                with open(dest, "wb") as fh:
                    async for chunk in resp.aiter_bytes(64 * 1024):
                        written += len(chunk)
                        if written > max_bytes:
                            raise ExtractionError(
                                "This file is too large to download "
                                "through the server "
                                f"(over {config.KRYPT_MAX_DOWNLOAD_MB} MB).",
                                code="TOO_LARGE")
                        fh.write(chunk)
    except ExtractionError:
        _remove_partial(dest)
        raise
    except Exception as exc:
        _remove_partial(dest)
        logger.warning("omegatech download failed: url=%s error=%s",
                       short, exc)
        raise ExtractionError(
            "The download failed. Try again.") from exc

    if written == 0:
        _remove_partial(dest)
        raise ExtractionError("The download produced an empty file.",
                              code="DOWNLOAD_EMPTY")
    if fmt["ext"] in ("mp4", "m4a", "mov"):
        # MP4-family containers start with an ftyp box at offset
        # 4. A file without it is not the media it claims to be
        # (e.g. an error page saved as .mp4) — reject it rather
        # than serving a bogus download.
        try:
            with open(dest, "rb") as fh:
                head = fh.read(32)
        except OSError:
            head = b""
        if len(head) < 8 or head[4:8] != b"ftyp":
            _remove_partial(dest)
            raise ExtractionError(
                "The downloaded file is not a valid video file.",
                code="DOWNLOAD_FAILED")
    logger.info("omegatech download ok: format=%s bytes=%d url=%s",
                fmt["id"], written, short)
    return str(dest), public_format(fmt)


async def download_format(source_url: str, format_id: str,
                          dest_path: str) -> tuple[str, dict | None]:
    """Download one OmegaTech format to a file.

    Re-resolves the source URL FIRST, every time: provider
    media URLs are tokenized and may expire, so a URL from an
    earlier extract must never be reused. The matching format
    is picked from the fresh result.

    Fallback rule (documented, deterministic): the aliases
    "best"/"omega-best" download the best available video and
    "audio"/"omega-audio" download the audio track. A specific
    "omega-<quality>" id downloads that exact quality when it
    is still present; when it is gone on re-resolve, the best
    available video is downloaded instead (logged) and the
    caller can detect the substitution by comparing the
    requested id to the returned actual format's id (see
    quality_note). An audio request with no audio available
    returns an error — video is never substituted for audio.
    When no video is available at all, an error is returned.

    File-fetch fallback: when the provider answers 422, 404,
    or 410 for the selected video format's media URL, that
    quality is treated as unavailable (the file is not
    servable, not a transient failure) and the best
    alternative video format from the SAME fresh resolve is
    downloaded instead — once only, never looping through all
    formats and never retrying the same format. The returned
    actual format describes the alternative, so the caller
    reports the substitution (see quality_note). If the
    alternative also fails, or there is no alternative video,
    the ORIGINAL error is raised (the fallback's error is
    never surfaced). Audio requests never fall back to video.
    5xx, timeouts, and network errors do not trigger this
    fallback — they fail as before.

    `dest_path` may omit the extension — the format's
    extension is appended and the ACTUAL path is returned.
    Raises ExtractionError on any failure. Returns
    (actual_file_path, actual_format) where actual_format is
    the public-safe format dict that was ACTUALLY downloaded
    (id, label, ext, type, quality, filesize, ... — no
    provider_url), or (path, None) only when no format info
    exists (should not happen).
    """
    result = await resolve(source_url)
    if result is None:
        raise ExtractionError(
            "Could not read this link. Check the URL and try again.")
    fmt = _pick_format(result["formats"], format_id)
    if fmt is None:
        raise ExtractionError(
            "That quality is no longer available for this media. "
            "Try another quality.")
    short = source_url if len(source_url) <= 150 else source_url[:147] + "..."
    try:
        return await _fetch_format(source_url, fmt, dest_path, short)
    except _FormatUnavailable as exc:
        # The provider cannot serve the selected file: try the
        # best alternative video once. Anything else (audio,
        # image, no alternative) keeps the original error.
        if fmt["type"] != "video":
            raise
        alt = _best_alternative_video(result["formats"], fmt["id"])
        if alt is None:
            raise
        logger.warning(
            "omegatech download: format %s unavailable (status %s) — "
            "falling back to %s url=%s",
            fmt["id"], exc.status, alt["id"], short)
        try:
            return await _fetch_format(source_url, alt, dest_path, short)
        except Exception:
            raise exc


def _remove_partial(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
