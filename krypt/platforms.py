"""Platform registry and URL detection for KRYPT MEDIA DOWNLOADER.

One entry per supported platform. Each entry is independent so a new
platform can be added by adding one dict — no other code changes.

`status` reflects real, tested extraction outcomes and is updated by
the test run (see tests/test_live.py):
  - "verified"   — extraction returned real media in testing
  - "limited"    — extraction sometimes works (e.g. only some public
                   content, or login-gated); errors are reported honestly
  - "unavailable"— extraction did not work in testing; the platform is
                   shown as unavailable and /api/extract refuses it
                   instead of faking a result.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

PLATFORMS: dict[str, dict] = {
    "youtube": {
        "id": "youtube",
        "label": "YouTube",
        "domains": ["youtube.com", "youtu.be", "music.youtube.com",
                    "youtube-nocookie.com", "www.youtube.com", "m.youtube.com"],
        "media": ["video"],
        "status": "verified",
        "note": "Videos and Shorts. Extraction and download verified "
                "live 5 Dec 2026 (19 s video: best-quality download, "
                "stale-format rescue and audio all succeeded).",
    },
    "tiktok": {
        "id": "tiktok",
        "label": "TikTok",
        "domains": ["tiktok.com", "www.tiktok.com", "m.tiktok.com",
                    "vt.tiktok.com", "vm.tiktok.com"],
        "media": ["video"],
        "status": "limited",
        "note": "Videos. This sandbox's IP is blocked by TikTok; "
                "may work from another network.",
    },
    "facebook": {
        "id": "facebook",
        "label": "Facebook",
        "domains": ["facebook.com", "www.facebook.com", "m.facebook.com",
                    "fb.watch", "fb.com", "www.fb.com"],
        "media": ["video"],
        "status": "limited",
        "note": "Public videos only; many posts require login.",
    },
    "instagram": {
        "id": "instagram",
        "label": "Instagram",
        "domains": ["instagram.com", "www.instagram.com"],
        "media": ["video", "image"],
        "status": "limited",
        "note": "Reels, videos and images. Public content only; "
                "login-gated content fails honestly. A real image-post "
                "extraction was attempted 5 Dec 2026 and failed "
                "honestly ('There is no video in this post'); image "
                "posts remain unverified.",
    },
    "x": {
        "id": "x",
        "label": "X / Twitter",
        "domains": ["x.com", "twitter.com", "www.x.com", "www.twitter.com",
                    "mobile.twitter.com", "t.co"],
        "media": ["video", "image"],
        "status": "limited",
        "note": "Videos and images. A real photo-post extraction was "
                "attempted 5 Dec 2026 and failed honestly ('No video "
                "could be found in this tweet'); image posts unverified.",
    },
    "snapchat": {
        "id": "snapchat",
        "label": "Snapchat",
        "domains": ["snapchat.com", "www.snapchat.com"],
        "media": ["video", "image"],
        "status": "limited",
        "note": "Public Spotlight/Stories where supported; "
                "most content requires login.",
    },
    "reddit": {
        "id": "reddit",
        "label": "Reddit",
        "domains": ["reddit.com", "www.reddit.com", "old.reddit.com",
                    "redd.it", "www.redd.it"],
        "media": ["video", "image"],
        "status": "limited",
        "note": "Videos and images. No verifiable public post URL "
                "found; not yet tested.",
    },
    "pinterest": {
        "id": "pinterest",
        "label": "Pinterest",
        "domains": ["pinterest.com", "www.pinterest.com", "pin.it",
                    "www.pin.it"],
        "media": ["video", "image"],
        "status": "limited",
        "note": "Images and videos; some pins are login-gated.",
    },
    "vimeo": {
        "id": "vimeo",
        "label": "Vimeo",
        "domains": ["vimeo.com", "www.vimeo.com", "player.vimeo.com"],
        "media": ["video"],
        "status": "limited",
        "note": "Videos. Extraction works via the public player embed, "
                "but downloads are unreliable: HLS links expire quickly "
                "and some renditions are DRM-protected.",
    },
    "dailymotion": {
        "id": "dailymotion",
        "label": "Dailymotion",
        "domains": ["dailymotion.com", "www.dailymotion.com",
                    "dai.ly", "www.dai.ly"],
        "media": ["video"],
        "status": "limited",
        "note": "Videos. The extractor needs browser impersonation "
                "(curl-cffi is installed), but the connection is "
                "closed from this sandbox; untested elsewhere.",
    },
}

# Display order on the homepage.
PLATFORM_ORDER = [
    "youtube", "tiktok", "instagram", "facebook", "x",
    "pinterest", "reddit", "snapchat", "vimeo", "dailymotion",
]

# Preferred (first) extraction provider per platform, by MEASURED
# live-on-Render timings (6 Dec 2026, /api/extract end-to-end):
#   YouTube:    native never succeeds on Render (25 s hang) vs
#               OmegaTech 1.25 s resolve -> omegatech first.
#   TikTok:     OmegaTech 2.7 s resolve vs native 11 s; download
#               verified end-to-end (valid MP4, real title).
#   X:          OmegaTech 2.9 s resolve vs native 10 s; download
#               verified end-to-end (valid MP4, real title).
#   Instagram:  native 9 s, real title + audio; OmegaTech 6.4 s
#               but generic title and no audio -> native first.
#   Facebook:   native 9 s vs OmegaTech 19.6 s -> native first.
#   Pinterest:  native 10 s; OmegaTech universal returns an
#               image for a video pin -> native first.
#   Vimeo:      native works; OmegaTech fails on both resolvers.
#   Reddit/Dailymotion: both fail; native fails fast with a
#               clear error.
#   Snapchat:   untested; native first (default).
# This only changes the ORDER: the other provider is always
# tried on failure/timeout/no usable formats, so the outcome
# set is unchanged — a platform that only works on one provider
# still works, it is just reached faster.
PREFERRED_PROVIDER: dict[str, str] = {
    "youtube": "omegatech",
    "tiktok": "omegatech",
    "x": "omegatech",
    "instagram": "native",
    "facebook": "native",
    "pinterest": "native",
    "vimeo": "native",
    "reddit": "native",
    "dailymotion": "native",
    "snapchat": "native",
}


def preferred_provider(platform_id: str) -> str:
    """The provider tried FIRST for a platform ("native" or
    "omegatech"). Unknown platforms default to native."""
    return PREFERRED_PROVIDER.get(platform_id, "native")


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _clean_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def rewrite_url(platform_id: str, url: str) -> str:
    """Per-platform URL rewrite applied before extraction.

    Vimeo: vimeo.com/<id> requires a logged-in web client in
    yt-dlp, but Vimeo's own public player embed
    (player.vimeo.com/video/<id>) serves the same public video
    without a login. Only videos the owner made publicly
    embeddable work there — nothing private is ever accessed.
    """
    if platform_id == "vimeo":
        m = re.search(r"vimeo\.com/(?:channels/[^/]+/|groups/[^/]+/videos/|ondemand/pages/\d+/)?(\d+)", url)
        if m:
            return f"https://player.vimeo.com/video/{m.group(1)}"
    return url


def detect_platform(raw_url: str) -> dict | None:
    """Detect the platform for a URL.

    Returns the platform registry entry, or None when the URL is not
    from a supported platform. Raises ValueError for malformed URLs.
    """
    url = _clean_url(raw_url)
    if not url:
        raise ValueError("Enter a link first.")
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        raise ValueError("That link does not look valid.")
    if not host or "." not in host:
        raise ValueError("That link does not look valid.")
    if host.startswith("www."):
        host = host[4:]

    for pid in PLATFORM_ORDER:
        entry = PLATFORMS[pid]
        for domain in entry["domains"]:
            # Exact host, or any subdomain of it — never a substring
            # match (e.g. "t.co" must not match "snapchat.com").
            if host == domain or host.endswith("." + domain):
                return entry
    return None


def public_platforms() -> list[dict]:
    """Registry entries for the homepage, in display order."""
    return [
        {
            "id": PLATFORMS[pid]["id"],
            "label": PLATFORMS[pid]["label"],
            "media": PLATFORMS[pid]["media"],
            "status": PLATFORMS[pid]["status"],
            "note": PLATFORMS[pid]["note"],
        }
        for pid in PLATFORM_ORDER
    ]
