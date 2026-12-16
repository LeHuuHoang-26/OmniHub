"""Pure-stdlib high-resolution image URL upgrader and cookie helpers for LnkScan."""

from __future__ import annotations

from http.cookiejar import MozillaCookieJar
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

_SIGNED_QUERY_KEYS = frozenset(
    {
        "signature",
        "sig",
        "x-amz-signature",
        "x-amz-credential",
        "x-goog-signature",
        "policy",
        "key-pair-id",
        "expires",
        "expire",
        "token",
        "auth",
        "oh",
        "oe",
        "_nc_ohc",
        "hash",
    }
)
_RESIZE_QUERY_KEYS = frozenset(
    {
        "w",
        "width",
        "h",
        "height",
        "resize",
        "fit",
        "quality",
        "q",
        "dpr",
        "auto",
        "crop",
        "x-oss-process",
        "imageview2",
        "imagemogr2",
    }
)
_WP_SIZE_SUFFIX_RE = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp|gif|avif)$)", re.IGNORECASE)
_WIKI_THUMB_RE = re.compile(r"^(/wikipedia/[^/]+/thumb/([0-9a-f]/[0-9a-f]{2}/[^/]+))/\d+px-[^/]+$", re.IGNORECASE)
_IMG_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif|bmp)$", re.IGNORECASE)


def is_signed_url(url: str) -> bool:
    """Return True when URL carries signed authorization params that must never be altered."""
    parsed = urlparse(url or "")
    qs = parse_qs(parsed.query, keep_blank_values=True)
    for key in qs:
        if key.lower() in _SIGNED_QUERY_KEYS:
            return True
    host = (parsed.hostname or "").lower()
    if "fbcdn.net" in host or "fbsbx.com" in host:
        return True
    return False


def upgrade_highres_image_url(url: str) -> str:
    """Strip common CDN resize modifiers on unsigned URLs to retrieve full original resolution."""
    raw = (url or "").strip()
    if not raw or not raw.startswith(("http://", "https://")):
        return raw
    if is_signed_url(raw):
        return raw

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path
    qs = parse_qs(parsed.query, keep_blank_values=False)

    # 1. X / Twitter pbs.twimg.com/media/... -> force name=orig
    if host == "pbs.twimg.com" and "/media/" in path:
        qs["name"] = ["orig"]
        new_q = urlencode(qs, doseq=True)
        return urlunparse((parsed.scheme, parsed.netloc, path, parsed.params, new_q, ""))

    # 2. Wikimedia / Wikipedia /thumb/.../800px-File.jpg -> full file
    if "wikimedia.org" in host:
        m = _WIKI_THUMB_RE.match(path)
        if m:
            full_path = m.group(1).replace("/thumb/", "/", 1)
            return urlunparse((parsed.scheme, parsed.netloc, full_path, "", "", ""))

    # 3. Strip WordPress -WxH thumbnail suffix (e.g. photo-300x200.jpg -> photo.jpg)
    new_path = _WP_SIZE_SUFFIX_RE.sub("", path)

    # 4. Strip OSS / ImageView resize params, and strip generic resize params on direct image extensions
    filtered_qs: list[tuple[str, str]] = []
    has_img_ext = bool(_IMG_EXT_RE.search(new_path))
    for k, vals in qs.items():
        kl = k.lower()
        if kl in ("x-oss-process", "imageview2", "imagemogr2"):
            continue
        if has_img_ext and kl in _RESIZE_QUERY_KEYS:
            continue
        for v in vals:
            filtered_qs.append((k, v))

    new_q = urlencode(filtered_qs)
    upgraded = urlunparse((parsed.scheme, parsed.netloc, new_path, parsed.params, new_q, ""))
    return upgraded or raw


def load_mozilla_cookies_list(cookies_file: str) -> list[dict[str, Any]]:
    """Parse Mozilla/Netscape cookies.txt into CDP Network.setCookie parameter dicts."""
    path_str = (cookies_file or "").strip()
    if not path_str or not os.path.isfile(path_str):
        return []
    jar = MozillaCookieJar(path_str)
    out: list[dict[str, Any]] = []
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
        for c in jar:
            item: dict[str, Any] = {
                "name": str(c.name),
                "value": str(c.value or ""),
                "domain": str(c.domain),
                "path": str(c.path or "/"),
                "secure": bool(c.secure),
                "httpOnly": False,
            }
            if isinstance(c.expires, (int, float)) and c.expires > 0:
                item["expires"] = float(c.expires)
            out.append(item)
    except Exception:
        return []
    return out


def build_httpx_cookies(
    cookies_file: str = "",
    session_cookies: list[dict[str, Any]] | None = None,
) -> Any | None:
    """Merge file cookies.txt and CDP session cookies into an httpx.Cookies jar."""
    import httpx

    merged: list[dict[str, Any]] = []
    if cookies_file:
        merged.extend(load_mozilla_cookies_list(cookies_file))
    if session_cookies:
        merged.extend(session_cookies)
    if not merged:
        return None
    jar = httpx.Cookies()
    for ck in merged:
        name = str(ck.get("name") or "").strip()
        if not name:
            continue
        jar.set(
            name,
            str(ck.get("value") or ""),
            domain=str(ck.get("domain") or ""),
            path=str(ck.get("path") or "/"),
        )
    return jar


_BROWSER_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    (
        "chrome",
        "Google Chrome",
        (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.join("{LOCALAPPDATA}", "Google", "Chrome", "Application", "chrome.exe"),
        ),
        "chrome",
    ),
    (
        "edge",
        "Microsoft Edge",
        (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            os.path.join("{LOCALAPPDATA}", "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "msedge",
    ),
    (
        "brave",
        "Brave",
        (
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
            os.path.join("{LOCALAPPDATA}", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        ),
        "brave",
    ),
    (
        "coccoc",
        "Cốc Cốc",
        (
            r"C:\Program Files\CocCoc\Browser\Application\browser.exe",
            r"C:\Program Files (x86)\CocCoc\Browser\Application\browser.exe",
            os.path.join("{LOCALAPPDATA}", "CocCoc", "Browser", "Application", "browser.exe"),
        ),
        "browser",
    ),
)


def list_chromium_browsers() -> list[dict[str, str]]:
    """Return installed Chromium-based browsers on Windows in priority order."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    found: list[dict[str, str]] = []
    for bid, name, win_paths, which_cmd in _BROWSER_SPECS:
        exe_path = ""
        for raw_p in win_paths:
            cand = raw_p.replace("{LOCALAPPDATA}", local_app) if "{LOCALAPPDATA}" in raw_p else raw_p
            if "{LOCALAPPDATA}" in raw_p and not local_app:
                continue
            if cand and os.path.isfile(cand):
                exe_path = cand
                break
        if not exe_path and which_cmd:
            w = shutil.which(which_cmd)
            if w and os.path.isfile(w):
                exe_path = w
        if exe_path:
            found.append({"id": bid, "name": name, "path": exe_path})
    return found


def resolve_chromium_browser(preferred: str = "auto") -> dict[str, str] | None:
    """Resolve requested Chromium browser (or default first available: Chrome -> Edge -> Brave -> Cốc Cốc)."""
    avail = list_chromium_browsers()
    if not avail:
        return None
    pref = (preferred or "auto").strip().lower()
    if pref and pref != "auto":
        for item in avail:
            if item["id"] == pref:
                return item
    return avail[0]


def find_chromium_binary(preferred: str = "auto") -> str | None:
    """Return executable path for preferred Chromium browser or fallback."""
    chosen = resolve_chromium_browser(preferred)
    return chosen["path"] if chosen else None


_CTYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
}
_EXT_TO_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
}


def sniff_image_mime_and_ext(raw: bytes, content_type: str = "", filename: str = "") -> tuple[str, str]:
    """Detect true image MIME type and extension from magic bytes, Content-Type, or filename."""
    head = bytes(raw[:16]) if raw else b""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if len(head) >= 12 and head[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif", ".avif"
    if head.startswith(b"BM"):
        return "image/bmp", ".bmp"

    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        return ctype, _CTYPE_TO_EXT.get(ctype, ".jpg")

    ext = Path(filename).suffix.lower() if filename else ""
    if ext in _EXT_TO_MIME:
        return _EXT_TO_MIME[ext], ".jpg" if ext == ".jpeg" else ext

    return "image/jpeg", ".jpg"


_DOWNSCALE_CAPS: dict[str, int] = {
    "2160p": 3840,
    "1440p": 2560,
    "1080p": 1920,
    "720p": 1280,
}


def process_image_bytes(
    raw: bytes,
    *,
    image_quality: str = "original",
    image_format: str = "original",
    content_type: str = "",
    filename: str = "",
) -> tuple[bytes, str]:
    """Resize/upscale (Lanczos + UnsharpMask) and/or transcode image bytes when requested; keep original bytes untouched otherwise."""
    _mime, sniffed_ext = sniff_image_mime_and_ext(raw, content_type, filename)
    iq = (image_quality or "original").strip().lower()
    ifmt = (image_format or "original").strip().lower()
    if iq == "original" and ifmt == "original":
        return raw, sniffed_ext

    from io import BytesIO
    from PIL import Image, ImageFilter, ImageOps

    resample_lanczos = Image.Resampling.LANCZOS
    with Image.open(BytesIO(raw)) as src:
        im = ImageOps.exif_transpose(src)
        im.load()

    if im.mode == "P":
        im = im.convert("RGBA" if "transparency" in im.info else "RGB")
    elif im.mode not in ("RGB", "RGBA", "L", "LA"):
        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")

    w, h = im.size
    long_edge = max(1, w, h)

    if iq in _DOWNSCALE_CAPS:
        cap = _DOWNSCALE_CAPS[iq]
        if long_edge > cap:
            ratio = cap / float(long_edge)
            nw = max(1, int(round(w * ratio)))
            nh = max(1, int(round(h * ratio)))
            im = im.resize((nw, nh), resample=resample_lanczos)
    elif iq in ("upscale_2x", "upscale_4k"):
        target_cap = 4096 if iq == "upscale_2x" else 3840
        max_mult = 2.0 if iq == "upscale_2x" else 4.0
        if long_edge < target_cap:
            scale = min(max_mult, target_cap / float(long_edge))
            if scale > 1.01:
                nw = max(1, int(round(w * scale)))
                nh = max(1, int(round(h * scale)))
                im = im.resize((nw, nh), resample=resample_lanczos)
                if iq == "upscale_2x":
                    im = im.filter(ImageFilter.UnsharpMask(radius=1.2, percent=115, threshold=3))
                else:
                    im = im.filter(ImageFilter.UnsharpMask(radius=1.4, percent=125, threshold=3))

    if ifmt in ("png", "jpg", "webp"):
        target_fmt = ifmt
    else:
        target_fmt = "png" if sniffed_ext == ".png" else "webp" if sniffed_ext == ".webp" else "jpg"

    buf = BytesIO()
    if target_fmt == "png":
        im.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), ".png"
    if target_fmt == "webp":
        im.save(buf, format="WEBP", quality=90, method=4)
        return buf.getvalue(), ".webp"

    if im.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.getchannel("A"))
        rgb = bg
    elif im.mode != "RGB":
        rgb = im.convert("RGB")
    else:
        rgb = im
    rgb.save(buf, format="JPEG", quality=92, subsampling=0, optimize=True)
    return buf.getvalue(), ".jpg"
