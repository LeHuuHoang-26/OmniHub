"""Universal link scanner splitting any URL into Video, Image, and Article assets."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import html as html_lib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from modules.facebook.preview import fb_preview_service
from modules.facebook.url_utils import is_facebook_url
from .article_extractor import build_reader_html, extract_article_from_html
from .config import get_domain_rule, load_lnkscan_config, save_domain_rule
from .media_utils import build_httpx_cookies, process_image_bytes, sniff_image_mime_and_ext
from .profile_manager import lnkscan_profile_manager
from .renderer import capture_page_with_dom_map, deep_scan_page

logger = logging.getLogger("omnihub.lnkscan.scanner")

_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"}
_VID_EXTS = {".mp4", ".webm", ".m4v", ".mov", ".m3u8", ".mkv"}
_YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com")
_VIDEO_SITE_HOSTS = (
    "tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "instagram.com",
    "www.instagram.com",
    "x.com",
    "twitter.com",
    "vimeo.com",
    "dailymotion.com",
    "bilibili.com",
    "twitch.tv",
    "reddit.com",
)

_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}


def extract_any_urls(raw_text: str, *, limit: int = 15) -> list[str]:
    """Extract unique HTTP(S) URLs from pasted multi-line text while preserving order."""
    urls: list[str] = []
    seen: set[str] = set()
    for m in _URL_RE.finditer(raw_text or ""):
        u = m.group(0).rstrip(".,);]>\"'")
        parsed = urlparse(u)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            continue
        if u not in seen:
            seen.add(u)
            urls.append(u)
            if len(urls) >= limit:
                break
    return urls


def _format_ts(sec: float | int | None) -> str:
    s = max(0, int(sec or 0))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m}:{ss:02d}"


def _parse_json3_subtitles(raw_text: str) -> str:
    try:
        data = json.loads(raw_text)
    except Exception:
        return ""
    events = data.get("events") or []
    parts: list[str] = []
    for ev in events:
        segs = ev.get("segs") or []
        txt = "".join(str(sg.get("utf8") or "") for sg in segs).replace("\n", " ").strip()
        if txt and not txt.startswith("[") and txt not in ("[Music]", "[Applause]"):
            parts.append(txt)
    # Join cleanly into readable paragraphs ~every 8 segments
    paragraphs: list[str] = []
    chunk: list[str] = []
    for seg in parts:
        chunk.append(seg)
        if len(" ".join(chunk)) >= 280 or seg.endswith((".", "!", "?")):
            paragraphs.append(" ".join(chunk))
            chunk = []
    if chunk:
        paragraphs.append(" ".join(chunk))
    return "\n\n".join(paragraphs)


def _parse_vtt_subtitles(raw_text: str) -> str:
    lines: list[str] = []
    prev = ""
    for ln in (raw_text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or "-->" in s or s.isdigit():
            continue
        clean = html_lib.unescape(re.sub(r"<[^>]+>", "", s)).strip()
        if clean and clean != prev:
            lines.append(clean)
            prev = clean
    paragraphs: list[str] = []
    chunk: list[str] = []
    for ln in lines:
        chunk.append(ln)
        if len(" ".join(chunk)) >= 280 or ln.endswith((".", "!", "?")):
            paragraphs.append(" ".join(chunk))
            chunk = []
    if chunk:
        paragraphs.append(" ".join(chunk))
    return "\n\n".join(paragraphs)


def _probe_ytdlp_info_sync(url: str, cookies_file: str = "") -> dict[str, Any] | None:
    import yt_dlp

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    if cookies_file and Path(cookies_file).is_file():
        opts["cookiefile"] = cookies_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return info if isinstance(info, dict) else None


class LnkScanService:
    """Thread-safe link scanner cache, tokenized media proxy, and asset splitter."""

    _TOKEN_TTL_SEC = 45 * 60
    _MAX_TOKENS = 200
    _RAW_CACHE_MAX_ITEMS = 12
    _RAW_CACHE_MAX_BYTES = 64 * 1024 * 1024

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._raw_img_cache: OrderedDict[str, tuple[bytes, str, str]] = OrderedDict()
        self._raw_img_cache_bytes: int = 0

    def _drop_raw_cache_prefix(self, token: str) -> None:
        pref = f"{token}:"
        for k in [key for key in self._raw_img_cache if key.startswith(pref)]:
            item = self._raw_img_cache.pop(k, None)
            if item is not None:
                self._raw_img_cache_bytes = max(0, self._raw_img_cache_bytes - len(item[0]))

    def _put_raw_cache(self, key: str, raw: bytes, ctype: str, name: str) -> None:
        if len(raw) > self._RAW_CACHE_MAX_BYTES // 2:
            return
        prev = self._raw_img_cache.pop(key, None)
        if prev is not None:
            self._raw_img_cache_bytes = max(0, self._raw_img_cache_bytes - len(prev[0]))
        self._raw_img_cache[key] = (raw, ctype, name)
        self._raw_img_cache_bytes += len(raw)
        while len(self._raw_img_cache) > self._RAW_CACHE_MAX_ITEMS or self._raw_img_cache_bytes > self._RAW_CACHE_MAX_BYTES:
            _old_k, old_v = self._raw_img_cache.popitem(last=False)
            self._raw_img_cache_bytes = max(0, self._raw_img_cache_bytes - len(old_v[0]))

    def get_cached_raw_photo(self, token: str, idx: int) -> tuple[bytes, str] | None:
        key = f"{token}:photo:{idx}"
        rec = self._raw_img_cache.get(key)
        if rec is None:
            return None
        self._raw_img_cache.move_to_end(key)
        return rec[0], rec[1]

    def clear_media_cache(self) -> None:
        self._raw_img_cache.clear()
        self._raw_img_cache_bytes = 0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
                timeout=httpx.Timeout(18.0, connect=8.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _prune_tokens(self) -> None:
        now = time.monotonic()
        expired = [k for k, v in self._tokens.items() if now - v.get("ts", 0) > self._TOKEN_TTL_SEC]
        for k in expired:
            self._tokens.pop(k, None)
            self._drop_raw_cache_prefix(k)
        while len(self._tokens) > self._MAX_TOKENS:
            evicted_k, _ = self._tokens.popitem(last=False)
            self._drop_raw_cache_prefix(evicted_k)

    def register_token(self, data: dict[str, Any]) -> str:
        self._prune_tokens()
        tok = uuid.uuid4().hex[:20]
        self._tokens[tok] = {**data, "_token": tok, "ts": time.monotonic()}
        return tok

    def get_token(self, token: str) -> dict[str, Any] | None:
        self._prune_tokens()
        entry = self._tokens.get(token)
        if entry is not None:
            self._tokens.move_to_end(token)
        return entry

    async def resolve_photo_url(
        self,
        entry: dict[str, Any],
        idx: int,
        *,
        prefer_full: bool = True,
    ) -> tuple[str, str]:
        """Resolve a photo slot to its highest-resolution download URL (cached per index)."""
        photos = list(entry.get("photo_urls") or [])
        if idx < 0 or idx >= len(photos):
            return "", ""
        fallbacks = list(entry.get("photo_fallbacks") or [])
        thumbs = list(entry.get("photo_thumbs") or [])
        file_ids = list(entry.get("photo_file_ids") or [])

        default_url = str(photos[idx] or "")
        fallback_url = str(fallbacks[idx] or default_url) if idx < len(fallbacks) else default_url
        thumb_url = str(thumbs[idx] or fallback_url) if idx < len(thumbs) else fallback_url
        if not prefer_full:
            return (thumb_url or default_url), fallback_url

        pikpak_ctx = entry.get("pikpak_ctx")
        fid = str(file_ids[idx] or "").strip() if idx < len(file_ids) else ""
        if (
            fid
            and isinstance(pikpak_ctx, dict)
            and pikpak_ctx.get("share_id")
            and (pikpak_ctx.get("headers") or {}).get("Authorization")
        ):
            resolved_map: dict[int, str] = entry.setdefault("resolved_full_urls", {})
            cached = str(resolved_map.get(idx) or "").strip()
            if cached:
                return cached, fallback_url

            locks: dict[int, asyncio.Lock] = entry.setdefault("_resolve_locks", {})
            lock = locks.get(idx)
            if lock is None:
                lock = asyncio.Lock()
                locks[idx] = lock

            async with lock:
                cached = str(resolved_map.get(idx) or "").strip()
                if cached:
                    return cached, fallback_url
                try:
                    api_base = str(pikpak_ctx.get("api_base") or "https://api-drive.mypikpak.com").rstrip("/")
                    fi_url = f"{api_base}/drive/v1/share/file_info"
                    params = {
                        "share_id": str(pikpak_ctx["share_id"]),
                        "file_id": fid,
                        "pass_code_token": str(pikpak_ctx.get("pass_code_token") or ""),
                    }
                    hdrs = {str(k): str(v) for k, v in (pikpak_ctx.get("headers") or {}).items() if v}
                    hdrs.setdefault("User-Agent", _BROWSER_HEADERS["User-Agent"])
                    cli = await self._get_client()
                    r = await cli.get(fi_url, params=params, headers=hdrs, timeout=18.0)
                    if r.status_code < 400:
                        data = r.json()
                        wcl = str(((data or {}).get("file_info") or {}).get("web_content_link") or "").strip()
                        if wcl.startswith(("http://", "https://")):
                            resolved_map[idx] = wcl
                            return wcl, fallback_url
                except Exception as exc:
                    logger.warning("PikPak file_info resolve failed (idx=%s): %s", idx, exc)

        return default_url, fallback_url

    async def fetch_media_bytes(
        self,
        token: str,
        kind: str,
        idx: int = 0,
        size: str = "full",
        quality: str = "original",
        fmt: str = "original",
    ) -> tuple[bytes, str] | None:
        entry = self.get_token(token)
        if not entry:
            return None
        if kind == "page":
            raw_png = entry.get("page_png")
            if isinstance(raw_png, (bytes, bytearray)) and raw_png:
                return bytes(raw_png), "image/png"
            return None

        photo_name = ""
        use_raw_cache = (kind == "photo" and size != "thumb")
        cache_key = f"{token}:photo:{idx}"
        if use_raw_cache:
            cached = self._raw_img_cache.get(cache_key)
            if cached is not None:
                self._raw_img_cache.move_to_end(cache_key)
                raw_bytes, raw_ctype, photo_name = cached
                if (quality or "original") != "original" or (fmt or "original") != "original":
                    out_bytes, out_ext = await asyncio.to_thread(
                        process_image_bytes,
                        raw_bytes,
                        image_quality=quality,
                        image_format=fmt,
                        content_type=raw_ctype,
                        filename=photo_name,
                    )
                    mime, _ = sniff_image_mime_and_ext(out_bytes, "", f"preview{out_ext}")
                    return out_bytes, mime
                mime, _ = sniff_image_mime_and_ext(raw_bytes, raw_ctype, photo_name)
                return raw_bytes, mime

        target = ""
        fallback_target = ""
        if kind == "thumb":
            target = str(entry.get("thumb_url") or "")
        elif kind == "photo":
            target, fallback_target = await self.resolve_photo_url(entry, idx, prefer_full=(size != "thumb"))
            pnames = list(entry.get("photo_names") or [])
            if 0 <= idx < len(pnames):
                photo_name = str(pnames[idx] or "")
        if not target or urlparse(target).scheme not in ("http", "https"):
            return None

        cli = await self._get_client()
        cfg = load_lnkscan_config()
        req_cookies = build_httpx_cookies(cfg.cookies_file, entry.get("session_cookies"))
        candidates = [target] + ([fallback_target] if fallback_target and fallback_target != target else [])

        async def _get_cand(cand_u: str) -> httpx.Response:
            parsed_c = urlparse(cand_u)
            is_pikpak_dl = "mypikpak.com" in (parsed_c.hostname or "").lower() and "/download" in parsed_c.path
            hdrs = {"User-Agent": _BROWSER_HEADERS["User-Agent"]} if is_pikpak_dl else {"Referer": str(entry.get("url") or cand_u)}
            req_timeout = 35.0 if is_pikpak_dl else 15.0
            if req_cookies is not None and not is_pikpak_dl:
                async with httpx.AsyncClient(
                    follow_redirects=True,
                    headers=_BROWSER_HEADERS,
                    cookies=req_cookies,
                    timeout=req_timeout,
                ) as ccli:
                    return await ccli.get(cand_u, headers=hdrs)
            return await cli.get(cand_u, headers=hdrs, timeout=req_timeout)

        resp = None
        for cand_url in candidates:
            try:
                r = await _get_cand(cand_url)
                if r.status_code < 400 and r.content:
                    resp = r
                    break
            except Exception:
                continue
        if resp is None:
            return None

        raw_bytes = resp.content
        raw_ctype = resp.headers.get("content-type", "")
        if use_raw_cache:
            self._put_raw_cache(cache_key, raw_bytes, raw_ctype, photo_name)
            if (quality or "original") != "original" or (fmt or "original") != "original":
                out_bytes, out_ext = await asyncio.to_thread(
                    process_image_bytes,
                    raw_bytes,
                    image_quality=quality,
                    image_format=fmt,
                    content_type=raw_ctype,
                    filename=photo_name,
                )
                mime, _ = sniff_image_mime_and_ext(out_bytes, "", f"preview{out_ext}")
                return out_bytes, mime

        mime, _ext = sniff_image_mime_and_ext(raw_bytes, raw_ctype, photo_name)
        return raw_bytes, mime

    async def _scan_facebook(self, url: str, cookies_file: str) -> dict[str, Any]:
        fb = await fb_preview_service.probe_url(url, cookies_file=cookies_file)
        title = str(fb.get("title") or "Bài viết Facebook")
        desc = str(fb.get("description") or "").strip()
        photo_proxies = list(fb.get("photo_proxy_urls") or [])
        thumb_proxy = str(fb.get("thumb_proxy_url") or "")
        has_video = bool(fb.get("has_video"))
        photo_count = int(fb.get("photo_count") or len(photo_proxies))

        # Expose FB caption/text as Article asset whenever post has descriptive text
        has_article = bool(desc and (len(desc) >= 60 or not has_video))
        article_meta: dict[str, Any] = {}
        tok = self.register_token(
            {
                "kind": "facebook",
                "url": url,
                "fb_token": fb.get("token") or "",
                "thumb_url": "",
                "photo_urls": [],
                "has_video": has_video,
                "video_download_url": url,
                "article": None,
            }
        )
        if has_article:
            imgs_md = "\n\n".join(f"![Ảnh bài viết {i + 1}]({p})" for i, p in enumerate(photo_proxies))
            md = f"# {title}\n\nNguồn: Facebook · URL: {url}\n\n{desc}\n"
            if imgs_md:
                md += f"\n{imgs_md}\n"
            imgs_html = "".join(f'<p><img src="{html_lib.escape(p)}" alt="" /></p>' for p in photo_proxies)
            body_html = "".join(f"<p>{html_lib.escape(para)}</p>" for para in desc.splitlines() if para.strip()) + imgs_html
            reader_html = build_reader_html(title, body_html=body_html, url=url, site_name="Facebook")
            article_obj = {
                "title": title,
                "author": "",
                "published_at": "",
                "site_name": "Facebook",
                "description": "",
                "og_image": thumb_proxy,
                "photo_urls": photo_proxies,
                "embedded_videos": [url] if has_video else [],
                "next_chapter_url": "",
                "is_webnovel": False,
                "is_article": True,
                "word_count": len(desc.split()),
                "char_count": len(desc),
                "markdown": md,
                "body_markdown": desc,
                "body_html": body_html,
                "reader_html": reader_html,
            }
            self._tokens[tok]["article"] = article_obj
            article_meta = {
                "word_count": article_obj["word_count"],
                "char_count": article_obj["char_count"],
                "excerpt": desc[:200],
                "is_webnovel": False,
                "has_next_chapter": False,
                "is_transcript": False,
            }

        available_types: list[str] = []
        if has_video:
            available_types.append("video")
        if photo_count > 0:
            available_types.append("image")
        if has_article:
            available_types.append("article")
        primary_type = "video" if has_video else ("image" if photo_count > 0 else ("article" if has_article else "image"))

        return {
            "url": url,
            "token": tok,
            "fb_token": fb.get("token") or "",
            "source_kind": "Facebook",
            "primary_type": primary_type,
            "available_types": available_types,
            "title": title,
            "description": desc,
            "duration": fb.get("duration"),
            "thumb_proxy_url": thumb_proxy,
            "photo_proxy_urls": photo_proxies,
            "photo_count": photo_count,
            "video_proxy_url": fb.get("video_proxy_url") or "",
            "video_hd_proxy_url": fb.get("video_hd_proxy_url") or "",
            "has_video": has_video,
            "has_article": has_article,
            "article": article_meta,
            "error": fb.get("error") or "",
        }

    async def _scan_youtube(self, url: str, cookies_file: str) -> dict[str, Any]:
        info = await asyncio.to_thread(_probe_ytdlp_info_sync, url, cookies_file)
        if not info:
            raise RuntimeError("Không đọc được thông tin video YouTube.")
        title = str(info.get("title") or "YouTube Video")
        uploader = str(info.get("uploader") or info.get("channel") or "YouTube")
        desc = str(info.get("description") or "").strip()
        dur_raw = info.get("duration")
        duration = int(round(float(dur_raw))) if isinstance(dur_raw, (int, float)) and dur_raw > 0 else None
        thumb_url = str(info.get("thumbnail") or "")
        if not thumb_url and isinstance(info.get("thumbnails"), list) and info["thumbnails"]:
            thumb_url = str(info["thumbnails"][-1].get("url") or "")

        # Fetch subtitle/transcript (prefer Vietnamese, then English)
        transcript_md = ""
        subs = info.get("subtitles") or {}
        autos = info.get("automatic_captions") or {}
        sub_pick = None
        sub_lang = ""
        for pool in (subs, autos):
            for lang in ("vi", "en"):
                tracks = pool.get(lang)
                if isinstance(tracks, list) and tracks:
                    chosen = next((t for t in tracks if t.get("ext") == "json3"), None) or next(
                        (t for t in tracks if t.get("ext") == "vtt"), tracks[0]
                    )
                    if chosen and chosen.get("url"):
                        sub_pick = chosen
                        sub_lang = lang
                        break
            if sub_pick:
                break

        if sub_pick:
            try:
                cli = await self._get_client()
                sr = await cli.get(str(sub_pick["url"]), timeout=10.0)
                if sr.status_code < 400:
                    if sub_pick.get("ext") == "json3":
                        transcript_md = _parse_json3_subtitles(sr.text)
                    else:
                        transcript_md = _parse_vtt_subtitles(sr.text)
            except Exception:
                transcript_md = ""

        chapters = info.get("chapters") or []
        chap_lines = [
            f"- `{_format_ts(ch.get('start_time'))}` {ch.get('title') or ''}".strip()
            for ch in chapters
            if isinstance(ch, dict)
        ]

        sections: list[str] = [f"# {title}", "", f"Kênh: {uploader} · URL: {url}"]
        if chap_lines:
            sections.extend(["", "## Mục lục (Chapters)", "", "\n".join(chap_lines)])
        if desc:
            sections.extend(["", "## Mô tả", "", desc])
        if transcript_md:
            sections.extend(["", f"## Nội dung / Lời thoại ({sub_lang})", "", transcript_md])
        full_md = "\n".join(sections).strip() + "\n"

        body_html_parts = []
        if thumb_url:
            body_html_parts.append(f'<p><img src="{html_lib.escape(thumb_url)}" alt="" /></p>')
        if chap_lines:
            body_html_parts.append("<h2>Mục lục</h2><ul>" + "".join(f"<li>{html_lib.escape(c[2:])}</li>" for c in chap_lines) + "</ul>")
        if transcript_md:
            body_html_parts.append("<h2>Nội dung / Lời thoại</h2>" + "".join(f"<p>{html_lib.escape(p)}</p>" for p in transcript_md.split("\n\n") if p.strip()))
        elif desc:
            body_html_parts.append("<h2>Mô tả</h2>" + "".join(f"<p>{html_lib.escape(p)}</p>" for p in desc.splitlines() if p.strip()))
        body_html = "".join(body_html_parts)
        reader_html = build_reader_html(title, body_html=body_html, url=url, author=uploader, site_name="YouTube")

        photo_urls = [thumb_url] if thumb_url else []
        article_obj = {
            "title": title,
            "author": uploader,
            "published_at": "",
            "site_name": "YouTube",
            "description": "",
            "og_image": thumb_url,
            "photo_urls": photo_urls,
            "embedded_videos": [url],
            "next_chapter_url": "",
            "is_webnovel": False,
            "is_article": True,
            "word_count": len(full_md.split()),
            "char_count": len(full_md),
            "markdown": full_md,
            "body_markdown": transcript_md or desc,
            "body_html": body_html,
            "reader_html": reader_html,
        }

        tok = self.register_token(
            {
                "kind": "youtube",
                "url": url,
                "thumb_url": thumb_url,
                "photo_urls": photo_urls,
                "has_video": True,
                "video_download_url": url,
                "article": article_obj,
            }
        )
        thumb_proxy = f"/api/lnkscan/media?token={tok}&kind=thumb" if thumb_url else ""
        photo_proxies = [f"/api/lnkscan/media?token={tok}&kind=photo&idx=0"] if photo_urls else []
        has_article = bool(transcript_md or len(desc) >= 60 or chap_lines)
        avail = ["video"] + (["image"] if photo_proxies else []) + (["article"] if has_article else [])

        return {
            "url": url,
            "token": tok,
            "source_kind": "YouTube",
            "primary_type": "video",
            "available_types": avail,
            "title": title,
            "description": (transcript_md or desc)[:220],
            "duration": duration,
            "thumb_proxy_url": thumb_proxy,
            "photo_proxy_urls": photo_proxies,
            "photo_count": len(photo_proxies),
            "video_proxy_url": "",
            "video_hd_proxy_url": "",
            "has_video": True,
            "has_article": has_article,
            "article": {
                "word_count": article_obj["word_count"],
                "char_count": article_obj["char_count"],
                "excerpt": (transcript_md or desc)[:200],
                "is_webnovel": False,
                "has_next_chapter": False,
                "is_transcript": bool(transcript_md),
            },
            "error": "",
        }

    async def scan_single(
        self,
        url: str,
        *,
        deep_scan: bool = False,
        drill_down: bool = False,
        max_images: int = 600,
        use_auth_profile: bool | None = None,
    ) -> dict[str, Any]:
        cfg = load_lnkscan_config()
        host = (urlparse(url).hostname or "").lower()

        if is_facebook_url(url):
            try:
                return await self._scan_facebook(url, cfg.cookies_file)
            except Exception as exc:
                return {
                    "url": url,
                    "token": "",
                    "source_kind": "Facebook",
                    "primary_type": "video",
                    "available_types": [],
                    "title": url,
                    "error": str(exc),
                }

        if any(host == h or host.endswith("." + h) for h in _YT_HOSTS):
            try:
                return await self._scan_youtube(url, cfg.cookies_file)
            except Exception as exc:
                return {
                    "url": url,
                    "token": "",
                    "source_kind": "YouTube",
                    "primary_type": "video",
                    "available_types": [],
                    "title": url,
                    "error": str(exc),
                }

        path_ext = Path(urlparse(url).path).suffix.lower()
        if path_ext in _IMG_EXTS:
            tok = self.register_token({"kind": "image", "url": url, "thumb_url": url, "photo_urls": [url], "has_video": False, "article": None})
            proxy = f"/api/lnkscan/media?token={tok}&kind=photo&idx=0"
            return {
                "url": url,
                "token": tok,
                "source_kind": "Ảnh trực tiếp",
                "primary_type": "image",
                "available_types": ["image"],
                "title": Path(urlparse(url).path).name or url,
                "description": "",
                "thumb_proxy_url": proxy,
                "photo_proxy_urls": [proxy],
                "photo_count": 1,
                "has_video": False,
                "has_article": False,
                "error": "",
            }

        if path_ext in _VID_EXTS:
            tok = self.register_token({"kind": "video", "url": url, "thumb_url": "", "photo_urls": [], "has_video": True, "video_download_url": url, "article": None})
            return {
                "url": url,
                "token": tok,
                "source_kind": "Video trực tiếp",
                "primary_type": "video",
                "available_types": ["video"],
                "title": Path(urlparse(url).path).name or url,
                "description": "",
                "thumb_proxy_url": "",
                "photo_proxy_urls": [],
                "photo_count": 0,
                "has_video": True,
                "has_article": False,
                "error": "",
            }

        # General Web / Article / Blog / Webnovel / Embedded Video
        cli = await self._get_client()
        final_url = url
        html_text = ""
        ctype = ""
        fetch_err = ""
        try:
            resp = await cli.get(url)
            final_url = str(resp.url)
            ctype = (resp.headers.get("content-type") or "").lower()
            if resp.status_code >= 400:
                fetch_err = f"Trang trả về mã HTTP {resp.status_code}"
            elif ctype.startswith("image/"):
                tok = self.register_token({"kind": "image", "url": final_url, "thumb_url": final_url, "photo_urls": [final_url], "has_video": False, "article": None})
                proxy = f"/api/lnkscan/media?token={tok}&kind=photo&idx=0"
                return {
                    "url": final_url,
                    "token": tok,
                    "source_kind": "Ảnh trực tiếp",
                    "primary_type": "image",
                    "available_types": ["image"],
                    "title": Path(urlparse(final_url).path).name or final_url,
                    "thumb_proxy_url": proxy,
                    "photo_proxy_urls": [proxy],
                    "photo_count": 1,
                    "has_video": False,
                    "has_article": False,
                    "error": "",
                }
            elif ctype.startswith("video/"):
                tok = self.register_token({"kind": "video", "url": final_url, "thumb_url": "", "photo_urls": [], "has_video": True, "video_download_url": final_url, "article": None})
                return {
                    "url": final_url,
                    "token": tok,
                    "source_kind": "Video trực tiếp",
                    "primary_type": "video",
                    "available_types": ["video"],
                    "title": Path(urlparse(final_url).path).name or final_url,
                    "thumb_proxy_url": "",
                    "photo_proxy_urls": [],
                    "photo_count": 0,
                    "has_video": True,
                    "has_article": False,
                    "error": "",
                }
            else:
                html_text = resp.text
        except Exception as exc:
            fetch_err = str(exc)

        cfg = load_lnkscan_config()
        is_video_site = any(host == vh or host.endswith("." + vh) for vh in _VIDEO_SITE_HOSTS)
        domain_rule = get_domain_rule(final_url) if html_text else None
        art: dict[str, Any] = (
            extract_article_from_html(
                html_text,
                final_url,
                custom_selectors=(domain_rule or {}).get("selectors"),
                start_selector=str((domain_rule or {}).get("start_selector") or ""),
                end_selector=str((domain_rule or {}).get("end_selector") or ""),
            )
            if html_text
            else {}
        )

        # Tier 2 / Auto-SPA / Persistent Auth Profile Deep Scan
        eff_auth = (cfg.use_auth_profile if use_auth_profile is None else bool(use_auth_profile)) and lnkscan_profile_manager.has_profile(cfg.auth_browser)
        used_deep = False
        used_auth_session = False
        deep_photos: list[dict[str, str]] = []
        deep_videos: list[str] = []
        session_cookies: list[dict[str, Any]] = []
        pikpak_ctx: dict[str, Any] = {}
        deep_title = ""
        looks_like_spa = (
            bool(html_text)
            and "<script" in html_text.lower()
            and int(art.get("word_count") or 0) < 35
            and len(art.get("photo_urls") or []) <= 1
            and not (art.get("embedded_videos") or is_video_site)
            and not fetch_err
        )
        should_deep = (deep_scan or looks_like_spa or (eff_auth and bool(fetch_err))) and not is_video_site
        if should_deep:
            try:
                deep_res = await deep_scan_page(
                    final_url,
                    cookies_file=cfg.cookies_file,
                    viewport_width=max(1080, cfg.viewport_width),
                    max_images=max(20, min(1500, int(max_images or 600))),
                    drill_down=bool(drill_down),
                    use_auth_profile=eff_auth,
                    auth_browser=cfg.auth_browser,
                )
                used_deep = True
                used_auth_session = eff_auth
                fetch_err = ""
                deep_photos = list(deep_res.get("photos") or [])
                deep_videos = list(deep_res.get("videos") or [])
                session_cookies = list(deep_res.get("session_cookies") or [])
                pikpak_ctx = dict(deep_res.get("pikpak_ctx") or {})
                deep_title = str(deep_res.get("title") or "").strip()
                live_html = str(deep_res.get("html") or "")
                if live_html:
                    html_text = live_html
                    art = extract_article_from_html(
                        html_text,
                        final_url,
                        custom_selectors=(domain_rule or {}).get("selectors"),
                        start_selector=str((domain_rule or {}).get("start_selector") or ""),
                        end_selector=str((domain_rule or {}).get("end_selector") or ""),
                    )
            except Exception as exc:
                logger.warning("Deep scan failed for %s: %s", final_url, exc)
                if not fetch_err and "Cửa sổ đăng nhập" in str(exc):
                    fetch_err = str(exc)

        yt_fallback = None
        if is_video_site or (not html_text and not art and not deep_photos):
            try:
                yt_fallback = await asyncio.to_thread(_probe_ytdlp_info_sync, url, cfg.cookies_file)
            except Exception:
                yt_fallback = None

        if fetch_err and not yt_fallback:
            return {
                "url": url,
                "token": "",
                "source_kind": host or "Web",
                "primary_type": "article",
                "available_types": [],
                "title": url,
                "error": fetch_err,
            }

        embedded_videos = list(art.get("embedded_videos") or [])
        for dv in deep_videos:
            if dv and dv not in embedded_videos:
                embedded_videos.append(dv)
        has_video = bool(yt_fallback or embedded_videos or is_video_site)
        video_download_url = url if yt_fallback or is_video_site else (embedded_videos[0] if embedded_videos else "")

        title = str((yt_fallback or {}).get("title") or (deep_title if deep_title and len(deep_title) > 2 else "") or art.get("title") or final_url)
        desc = str(art.get("description") or (yt_fallback or {}).get("description") or "").strip()
        thumb_url = str((yt_fallback or {}).get("thumbnail") or art.get("og_image") or "")

        photo_urls: list[str] = []
        photo_fallbacks: list[str] = []
        photo_thumbs: list[str] = []
        photo_names: list[str] = []
        photo_file_ids: list[str] = []
        seen_p: set[str] = set()
        deep_superseded: set[str] = set()
        for rec in deep_photos:
            pu = str(rec.get("url") or "").strip()
            fb = str(rec.get("fallback") or pu).strip()
            th = str(rec.get("thumb") or fb).strip()
            nm = str(rec.get("name") or "").strip()
            fid = str(rec.get("file_id") or "").strip()
            if fb:
                deep_superseded.add(fb)
            if pu and pu not in seen_p:
                seen_p.add(pu)
                photo_urls.append(pu)
                photo_fallbacks.append(fb)
                photo_thumbs.append(th)
                photo_names.append(nm)
                photo_file_ids.append(fid)
        for pu in art.get("photo_urls") or []:
            if pu and pu not in seen_p and pu not in deep_superseded:
                seen_p.add(pu)
                photo_urls.append(pu)
                photo_fallbacks.append(pu)
                photo_thumbs.append(pu)
                photo_names.append("")
                photo_file_ids.append("")
        if thumb_url and not photo_urls:
            photo_urls = [thumb_url]
            photo_fallbacks = [thumb_url]
            photo_thumbs = [thumb_url]
            photo_names = [""]
            photo_file_ids = [""]
        has_article = bool(art.get("is_article"))
        duration = (yt_fallback or {}).get("duration")

        card_thumb_url = (photo_thumbs[0] if photo_thumbs and photo_thumbs[0] else "") or thumb_url or (photo_urls[0] if photo_urls else "")
        has_fullres_resolver = bool(
            pikpak_ctx.get("share_id")
            and (pikpak_ctx.get("headers") or {}).get("Authorization")
            and any(photo_file_ids)
        )

        norm_host = host[4:] if host.startswith("www.") else host
        tok = self.register_token(
            {
                "kind": "web",
                "url": final_url,
                "host": norm_host,
                "raw_html": html_text,
                "thumb_url": card_thumb_url,
                "photo_urls": photo_urls,
                "photo_fallbacks": photo_fallbacks,
                "photo_thumbs": photo_thumbs,
                "photo_names": photo_names,
                "photo_file_ids": photo_file_ids,
                "pikpak_ctx": pikpak_ctx,
                "resolved_full_urls": {},
                "session_cookies": session_cookies,
                "has_video": has_video,
                "video_download_url": video_download_url,
                "article": art if has_article else None,
                "custom_selectors": list((domain_rule or {}).get("selectors") or []),
                "start_selector": str((domain_rule or {}).get("start_selector") or ""),
                "end_selector": str((domain_rule or {}).get("end_selector") or ""),
                "crop_box": (domain_rule or {}).get("crop_box"),
            }
        )
        thumb_proxy = f"/api/lnkscan/media?token={tok}&kind=thumb" if card_thumb_url else ""
        photo_proxies = [f"/api/lnkscan/media?token={tok}&kind=photo&idx={i}" for i in range(len(photo_urls))]
        photo_thumb_proxies = [f"/api/lnkscan/media?token={tok}&kind=photo&idx={i}&size=thumb" for i in range(len(photo_urls))]

        source_kind = "Webnovel" if art.get("is_webnovel") else ("Video Web" if is_video_site and not has_article else (art.get("site_name") or host or "Bài viết"))
        avail: list[str] = []
        if has_article:
            avail.append("article")
        if photo_proxies:
            avail.append("image")
        if has_video:
            avail.append("video")

        if has_article:
            primary_type = "article"
        elif has_video:
            primary_type = "video"
        else:
            primary_type = "image"

        return {
            "url": final_url,
            "host": norm_host,
            "token": tok,
            "source_kind": source_kind,
            "primary_type": primary_type,
            "available_types": avail,
            "title": title,
            "description": (desc or art.get("body_markdown") or "")[:220],
            "duration": int(round(float(duration))) if isinstance(duration, (int, float)) and duration > 0 else None,
            "thumb_proxy_url": thumb_proxy,
            "photo_proxy_urls": photo_proxies,
            "photo_thumb_proxy_urls": photo_thumb_proxies,
            "photo_names": photo_names,
            "photo_count": len(photo_proxies),
            "video_proxy_url": "",
            "video_hd_proxy_url": "",
            "has_video": has_video,
            "has_article": has_article,
            "deep_scanned": used_deep,
            "has_fullres_resolver": has_fullres_resolver,
            "used_auth_profile": used_auth_session,
            "domain_rule_active": bool(domain_rule),
            "article": {
                "word_count": art.get("word_count", 0),
                "char_count": art.get("char_count", 0),
                "excerpt": (art.get("body_markdown") or desc)[:200],
                "is_webnovel": bool(art.get("is_webnovel")),
                "has_next_chapter": bool(art.get("next_chapter_url")),
                "is_transcript": False,
                "region_applied": bool(art.get("region_applied")),
            } if has_article else {},
            "error": "",
        }

    async def prepare_visual_pick(self, token: str) -> dict[str, Any]:
        """Capture real page screenshot + DOM block coordinates for interactive region selection."""
        entry = self.get_token(token)
        if not entry:
            raise ValueError("Phiên quét đã hết hạn, hãy bấm Quét Link lại.")
        url = str(entry.get("url") or "")
        if urlparse(url).scheme not in ("http", "https"):
            raise ValueError("URL không hợp lệ.")
        cfg = load_lnkscan_config()
        snap = await capture_page_with_dom_map(
            url,
            viewport_width=cfg.viewport_width,
            max_height=12000,
            use_auth_profile=cfg.use_auth_profile,
            auth_browser=cfg.auth_browser,
        )
        entry["page_png"] = snap["png_bytes"]
        entry["live_html"] = snap.get("html") or ""
        entry["dom_blocks"] = snap.get("blocks") or []
        entry["page_width"] = int(snap.get("width") or cfg.viewport_width)
        entry["page_height"] = int(snap.get("height") or 1200)
        return {
            "token": token,
            "url": url,
            "host": entry.get("host") or "",
            "image_url": f"/api/lnkscan/media?token={token}&kind=page&v={int(time.time() * 1000)}",
            "width": entry["page_width"],
            "height": entry["page_height"],
            "blocks": entry["dom_blocks"],
        }

    def apply_region_to_token(
        self,
        token: str,
        *,
        selectors: list[str] | None = None,
        start_selector: str = "",
        end_selector: str = "",
        crop_box: dict[str, float] | None = None,
        save_for_domain: bool = False,
    ) -> dict[str, Any]:
        """Re-extract article content strictly within the visually picked DOM region / range."""
        entry = self.get_token(token)
        if not entry:
            raise ValueError("Phiên quét đã hết hạn, hãy bấm Quét Link lại.")
        url = str(entry.get("url") or "")
        html_src = str(entry.get("live_html") or entry.get("raw_html") or "")
        if not html_src:
            raise ValueError("Không có mã HTML gốc của trang để lọc lại vùng.")

        clean_sels = [str(s).strip() for s in (selectors or []) if str(s).strip()]
        clean_start = str(start_selector or "").strip()
        clean_end = str(end_selector or "").strip()

        art = extract_article_from_html(
            html_src,
            url,
            custom_selectors=clean_sels,
            start_selector=clean_start,
            end_selector=clean_end,
        )
        entry["article"] = art
        entry["custom_selectors"] = clean_sels
        entry["start_selector"] = clean_start
        entry["end_selector"] = clean_end
        entry["crop_box"] = crop_box

        host = str(entry.get("host") or (urlparse(url).hostname or "").lower())
        if host.startswith("www."):
            host = host[4:]
        if save_for_domain and host:
            save_domain_rule(
                host,
                {
                    "selectors": clean_sels,
                    "start_selector": clean_start,
                    "end_selector": clean_end,
                    "crop_box": crop_box,
                },
            )

        return {
            "ok": True,
            "host": host,
            "domain_rule_active": bool(save_for_domain and host),
            "region_applied": bool(art.get("region_applied")),
            "word_count": art.get("word_count", 0),
            "char_count": art.get("char_count", 0),
            "excerpt": (art.get("body_markdown") or "")[:220],
            "markdown": art.get("markdown") or "",
        }

    async def scan_text(
        self,
        raw_text: str,
        *,
        deep_scan: bool = False,
        drill_down: bool = False,
        max_images: int = 600,
        use_auth_profile: bool | None = None,
    ) -> dict[str, Any]:
        urls = extract_any_urls(raw_text)
        if not urls:
            raise ValueError("Hãy dán ít nhất 1 đường dẫn hợp lệ (http:// hoặc https://).")
        items = await asyncio.gather(
            *(
                self.scan_single(
                    u,
                    deep_scan=deep_scan,
                    drill_down=drill_down,
                    max_images=max_images,
                    use_auth_profile=use_auth_profile,
                )
                for u in urls
            )
        )
        return {"items": items, "count": len(items)}


lnkscan_service = LnkScanService()
