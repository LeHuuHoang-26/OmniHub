"""Facebook URL extraction, classification, and canonical deduplication."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlencode, urlparse, urlunparse

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)

_FACEBOOK_HOSTS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "web.facebook.com",
    "mbasic.facebook.com",
    "fb.watch",
    "www.fb.watch",
    "fb.com",
    "www.fb.com",
}

_NON_MEDIA_PREFIXES = (
    "/settings",
    "/messages",
    "/notifications",
    "/friends",
    "/bookmarks",
    "/marketplace",
    "/login",
    "/recover",
    "/help",
    "/privacy",
    "/policies",
)

_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_MEANINGFUL_QUERY_PARAMS = ("v", "fbid", "set", "story_fbid", "id", "pcb")


def _strip_trailing_punctuation(url: str) -> str:
    return url.rstrip(".,;:!?\"'<>")


def _unwrap_facebook_redirect(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in {"l.facebook.com", "lm.facebook.com"} and parsed.path.startswith("/l.php"):
        qs = parse_qs(parsed.query)
        target = qs.get("u", [None])[0]
        if target:
            return unquote(target)
    return url


def _is_direct_fbcdn_image(parsed) -> bool:
    host = (parsed.hostname or "").lower()
    if not (host == "fbcdn.net" or host.endswith(".fbcdn.net")):
        return False
    lower_path = parsed.path.lower()
    if any(lower_path.endswith(ext) for ext in _IMAGE_EXTENSIONS):
        return True
    return "scontent" in host and ("/v/" in lower_path or any(ext in lower_path for ext in _IMAGE_EXTENSIONS))


def _is_valid_facebook_page(parsed) -> bool:
    host = (parsed.hostname or "").lower()
    if host not in _FACEBOOK_HOSTS:
        return False

    path = parsed.path or "/"
    lower_path = path.lower().rstrip("/")
    if not lower_path or lower_path == "/":
        # Allow query-based watch/video/photo URLs on root path (e.g. /?v=123)
        qs = parse_qs(parsed.query)
        return any(k in qs for k in ("v", "fbid", "story_fbid"))

    for prefix in _NON_MEDIA_PREFIXES:
        if lower_path == prefix or lower_path.startswith(prefix + "/"):
            return False

    return True


def extract_facebook_url(text: str) -> Optional[str]:
    """Extract the first valid Facebook media/post URL or fbcdn image URL from text."""
    if not text or not isinstance(text, str):
        return None

    for match in _URL_RE.finditer(text):
        candidate = _strip_trailing_punctuation(match.group(0))
        candidate = _unwrap_facebook_redirect(candidate)
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in ("http", "https"):
            continue
        if _is_direct_fbcdn_image(parsed) or _is_valid_facebook_page(parsed):
            return candidate
    return None


def is_facebook_url(url: str) -> bool:
    """Return True when the given string is a recognized Facebook/fbcdn URL."""
    if not url or not isinstance(url, str):
        return False
    return extract_facebook_url(url.strip()) is not None


def classify_facebook_url(url: str) -> str:
    """Classify a Facebook URL into direct_image, photo, video, or post."""
    parsed = urlparse(url)
    if _is_direct_fbcdn_image(parsed):
        return "direct_image"

    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    qs = parse_qs(parsed.query)

    if host in {"fb.watch", "www.fb.watch"}:
        return "video"

    if any(seg in path for seg in ("/photo.php", "/photos/", "/share/p/")) or path.rstrip("/") == "/photo":
        return "photo"

    if "fbid" in qs and ("photo" in path or "set" in qs):
        return "photo"

    if (
        any(seg in path for seg in ("/watch", "/reel/", "/reels/", "/videos/", "/video.php", "/share/v/", "/share/r/"))
        or "v" in qs
    ):
        return "video"

    return "post"


def canonical_dedupe_key(url: str) -> str:
    """Normalize tracking query params for reliable clipboard deduplication."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if _is_direct_fbcdn_image(parsed):
        # Keep full path + query for signed CDN image URLs
        return urlunparse(("https", host, parsed.path, "", parsed.query, ""))

    if host.startswith("m.") or host.startswith("web.") or host.startswith("mbasic."):
        host = "www.facebook.com"
    elif host == "facebook.com":
        host = "www.facebook.com"

    qs = parse_qs(parsed.query, keep_blank_values=False)
    kept: list[tuple[str, str]] = []
    for key in _MEANINGFUL_QUERY_PARAMS:
        if key in qs:
            for val in sorted(qs[key]):
                kept.append((key, val))

    normalized_path = parsed.path.rstrip("/") or "/"
    return urlunparse(("https", host, normalized_path, "", urlencode(kept), ""))
