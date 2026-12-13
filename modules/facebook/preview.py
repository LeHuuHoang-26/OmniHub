"""Fast two-tier Facebook media preview probe, disk thumbnail cache, and tokenized media proxy."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import html
from http.cookiejar import MozillaCookieJar
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from core.paths import DATA_DIR, find_deno, get_python_exe
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job
from .config import load_fb_config
from .downloader import _USER_AGENT, _decode_json_url, extract_photo_urls_from_html
from .url_utils import canonical_dedupe_key, classify_facebook_url, extract_facebook_url

logger = logging.getLogger(__name__)

_META_PROP_RE = re.compile(
    r'<meta\b[^>]*?(?:property|name)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']*)["\']',
    re.IGNORECASE | re.DOTALL,
)
_META_CONTENT_FIRST_RE = re.compile(
    r'<meta\b[^>]*?content=["\']([^"\']*)["\'][^>]*?(?:property|name)=["\']([^"\']+)["\']',
    re.IGNORECASE | re.DOTALL,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_DURATION_MS_RE = re.compile(r'"playable_duration_in_ms"\s*:\s*(\d+)')

_JSON_VIDEO_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sd", re.compile(r'"browser_native_sd_url"\s*:\s*"([^"]+)"')),
    ("sd", re.compile(r'"playable_url"\s*:\s*"([^"]+)"')),
    ("hd", re.compile(r'"browser_native_hd_url"\s*:\s*"([^"]+)"')),
    ("hd", re.compile(r'"playable_url_quality_hd"\s*:\s*"([^"]+)"')),
)


def get_fb_thumbs_dir() -> Path:
    d = DATA_DIR / "fb_thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _clean_fb_title(raw: str) -> str:
    text = html.unescape(re.sub(r"\s+", " ", (raw or "").strip()))
    for suffix in (" | Facebook", " - Facebook", " on Facebook"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    return text


def parse_facebook_html_preview(url: str, html_text: str, media_kind: str | None = None) -> dict[str, Any]:
    """Fast regex-based metadata + video/photo extraction from Facebook HTML."""
    kind = media_kind or classify_facebook_url(url)
    if not html_text:
        return {
            "title": "",
            "description": "",
            "thumb_url": "",
            "video_url": "",
            "photo_urls": [],
            "duration": None,
            "media_type": "video" if kind == "video" else "photo",
        }

    meta: dict[str, str] = {}
    for m in _META_PROP_RE.finditer(html_text):
        key = m.group(1).strip().lower()
        if key not in meta and m.group(2).strip():
            meta[key] = html.unescape(m.group(2).strip())
    for m in _META_CONTENT_FIRST_RE.finditer(html_text):
        key = m.group(2).strip().lower()
        if key not in meta and m.group(1).strip():
            meta[key] = html.unescape(m.group(1).strip())

    raw_title = meta.get("og:title") or meta.get("twitter:title") or ""
    if not raw_title:
        tm = _TITLE_RE.search(html_text)
        if tm:
            raw_title = tm.group(1)
    title = _clean_fb_title(raw_title)
    description = html.unescape(meta.get("og:description") or meta.get("description") or "").strip()

    video_urls_by_tier: dict[str, str] = {}
    for tier, pat in _JSON_VIDEO_PATTERNS:
        if tier in video_urls_by_tier:
            continue
        vm = pat.search(html_text)
        if vm:
            decoded = _decode_json_url(vm.group(1))
            if decoded.startswith(("http://", "https://")):
                video_urls_by_tier[tier] = decoded

    og_video = meta.get("og:video:secure_url") or meta.get("og:video") or ""
    video_url = (
        video_urls_by_tier.get("sd")
        or video_urls_by_tier.get("hd")
        or (og_video if og_video.startswith(("http://", "https://")) else "")
    )

    duration: int | None = None
    dm = _DURATION_MS_RE.search(html_text)
    if dm:
        try:
            ms = int(dm.group(1))
            if ms > 0:
                duration = max(1, round(ms / 1000))
        except ValueError:
            pass

    photo_urls = extract_photo_urls_from_html(html_text)
    og_image = meta.get("og:image") or meta.get("twitter:image") or ""
    if not og_image and photo_urls:
        og_image = photo_urls[0]

    # For pure video posts, keep video thumbnail rather than mistaking poster frame for an album
    if video_url or kind == "video":
        media_type = "video"
    elif photo_urls or kind in ("photo", "direct_image"):
        media_type = "photo"
    else:
        media_type = "photo" if og_image else "video"

    if media_type == "photo" and not photo_urls and og_image.startswith(("http://", "https://")):
        photo_urls = [og_image]

    return {
        "title": title,
        "description": description,
        "thumb_url": og_image,
        "video_url": video_url,
        "photo_urls": photo_urls,
        "duration": duration,
        "media_type": media_type,
    }


def _pick_ytdlp_preview_video_url(info: dict[str, Any]) -> str:
    formats = info.get("formats") or []
    progressive_mp4: list[dict[str, Any]] = []
    progressive_any: list[dict[str, Any]] = []
    for fmt in formats:
        url = fmt.get("url") or ""
        if not url.startswith(("http://", "https://")):
            continue
        vcodec = fmt.get("vcodec") or "none"
        acodec = fmt.get("acodec") or "none"
        if vcodec != "none" and acodec != "none":
            if (fmt.get("ext") or "").lower() == "mp4":
                progressive_mp4.append(fmt)
            else:
                progressive_any.append(fmt)

    candidates = progressive_mp4 or progressive_any
    if candidates:
        # Prefer <= 720p for fast preview startup, highest within cap, else smallest over 720p
        under_720 = [f for f in candidates if int(f.get("height") or 0) <= 720]
        if under_720:
            under_720.sort(key=lambda f: int(f.get("height") or 0), reverse=True)
            return str(under_720[0]["url"])
        candidates.sort(key=lambda f: int(f.get("height") or 9999))
        return str(candidates[0]["url"])

    direct = info.get("url") or ""
    return direct if str(direct).startswith(("http://", "https://")) else ""


class FBPreviewService:
    """Pooled async HTTP + subprocess yt-dlp fallback preview engine for Facebook."""

    _PREVIEW_CACHE_MAX = 150
    _PREVIEW_CACHE_TTL = 600.0
    _TOKEN_CACHE_MAX = 300
    _MAX_HTML_BYTES = 1_500_000

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._preview_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._tokens: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight_probes: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._inflight_thumbs: dict[str, asyncio.Task[Path | None]] = {}
        self._probe_sem = asyncio.Semaphore(4)
        self._thumb_sem = asyncio.Semaphore(6)
        self._cookie_cache: tuple[str, float, httpx.Cookies] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_bg_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._client.is_closed:
            return self._client
        async with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.AsyncClient(
                    follow_redirects=True,
                    timeout=httpx.Timeout(connect=6.0, read=12.0, write=6.0, pool=6.0),
                    limits=httpx.Limits(max_connections=16, max_keepalive_connections=12),
                    headers={
                        "User-Agent": _USER_AGENT,
                        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    },
                )
            return self._client

    def _load_cookies(self, cookies_file: str) -> httpx.Cookies | None:
        path_str = (cookies_file or "").strip()
        if not path_str or not os.path.isfile(path_str):
            return None
        try:
            mtime = os.path.getmtime(path_str)
        except OSError:
            return None
        if self._cookie_cache and self._cookie_cache[0] == path_str and self._cookie_cache[1] == mtime:
            return self._cookie_cache[2]
        jar = MozillaCookieJar(path_str)
        cookies = httpx.Cookies()
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            for c in jar:
                cookies.set(c.name, c.value or "", domain=c.domain, path=c.path)
            self._cookie_cache = (path_str, mtime, cookies)
            return cookies
        except Exception:
            return None

    def clear_caches(self) -> None:
        self._preview_cache.clear()
        self._tokens.clear()
        self._cookie_cache = None

    async def close(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self.clear_caches()

    def _register_token(
        self,
        *,
        thumb_url: str,
        photo_urls: list[str],
        video_url: str,
        cookies_file: str,
    ) -> str:
        token = uuid.uuid4().hex[:16]
        self._tokens[token] = {
            "thumb_url": thumb_url,
            "photo_urls": list(photo_urls),
            "video_url": video_url,
            "cookies_file": cookies_file,
        }
        self._tokens.move_to_end(token)
        while len(self._tokens) > self._TOKEN_CACHE_MAX:
            self._tokens.popitem(last=False)
        return token

    async def _probe_html_fast(self, url: str, media_kind: str, cookies_file: str) -> dict[str, Any]:
        client = await self._get_client()
        cookies = self._load_cookies(cookies_file)
        chunks: list[bytes] = []
        total = 0
        async with client.stream("GET", url, cookies=cookies) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "image/" in ctype:
                return {
                    "title": Path(urlparse(url).path).name or "Facebook Image",
                    "description": "",
                    "thumb_url": str(resp.url),
                    "video_url": "",
                    "photo_urls": [str(resp.url)],
                    "duration": None,
                    "media_type": "photo",
                }
            async for chunk in resp.aiter_bytes(chunk_size=32768):
                chunks.append(chunk)
                total += len(chunk)
                if total >= self._MAX_HTML_BYTES:
                    break
        html_text = b"".join(chunks).decode("utf-8", errors="replace")
        parsed = parse_facebook_html_preview(url, html_text, media_kind=media_kind)
        return parsed

    async def _probe_ytdlp_fast(self, url: str, cookies_file: str) -> dict[str, Any] | None:
        deno_exe = find_deno()
        cmd = [
            get_python_exe(windowless=False),
            "-m",
            "yt_dlp",
            "--dump-single-json",
            "--no-warnings",
            "--no-playlist",
            "--skip-download",
            "--socket-timeout",
            "8",
            "--user-agent",
            _USER_AGENT,
        ]
        if deno_exe:
            cmd.extend(["--js-runtimes", f"deno:{deno_exe}"])
        if cookies_file and os.path.isfile(cookies_file):
            cmd.extend(["--cookies", cookies_file])
        cmd.append(url)

        kwargs: dict[str, Any] = {}
        if SUBPROCESS_FLAGS:
            kwargs["creationflags"] = SUBPROCESS_FLAGS

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        assign_pid_to_job(proc.pid)
        try:
            stdout_b, _stderr_b = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except asyncio.TimeoutError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            return None

        if proc.returncode != 0 or not stdout_b:
            return None

        try:
            info = json.loads(stdout_b.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return None

        if isinstance(info, dict) and info.get("entries"):
            entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
            if entries:
                info = entries[0]

        if not isinstance(info, dict):
            return None

        video_url = _pick_ytdlp_preview_video_url(info)
        thumb_url = str(info.get("thumbnail") or "")
        duration_raw = info.get("duration")
        duration = int(round(float(duration_raw))) if isinstance(duration_raw, (int, float)) and duration_raw > 0 else None
        title = str(info.get("title") or info.get("fulltitle") or "").strip()
        return {
            "title": _clean_fb_title(title),
            "description": str(info.get("description") or "").strip(),
            "thumb_url": thumb_url,
            "video_url": video_url,
            "photo_urls": [],
            "duration": duration,
            "media_type": "video" if video_url else "photo",
        }

    async def probe_url(self, url: str, cookies_file: str = "") -> dict[str, Any]:
        cache_key = f"{canonical_dedupe_key(url)}|{cookies_file}"
        now = time.monotonic()
        cached = self._preview_cache.get(cache_key)
        if cached is not None:
            ts, payload = cached
            if (now - ts) <= self._PREVIEW_CACHE_TTL and payload.get("token") in self._tokens:
                self._preview_cache.move_to_end(cache_key)
                self._tokens.move_to_end(payload["token"])
                return {**payload, "cached": True}

        inflight = self._inflight_probes.get(cache_key)
        if inflight is not None:
            return await inflight

        task = asyncio.create_task(self._probe_url_uncached(url, cache_key, cookies_file))
        self._inflight_probes[cache_key] = task
        try:
            return await task
        finally:
            self._inflight_probes.pop(cache_key, None)

    async def _probe_url_uncached(self, url: str, cache_key: str, cookies_file: str) -> dict[str, Any]:
        media_kind = classify_facebook_url(url)

        if media_kind == "direct_image":
            token = self._register_token(
                thumb_url=url,
                photo_urls=[url],
                video_url="",
                cookies_file=cookies_file,
            )
            payload = self._build_preview_payload(
                url=url,
                media_kind=media_kind,
                media_type="photo",
                title=Path(urlparse(url).path).name or "Facebook Image",
                description="",
                duration=None,
                token=token,
                has_thumb=True,
                photo_count=1,
                has_video=False,
                source="direct_image",
                error="",
            )
            self._store_cache(cache_key, payload)
            self._spawn_bg_task(self.prefetch_thumb(token))
            return payload

        async with self._probe_sem:
            info: dict[str, Any] = {}
            source = "html"
            html_err = ""
            try:
                info = await self._probe_html_fast(url, media_kind=media_kind, cookies_file=cookies_file)
            except Exception as exc:
                html_err = str(exc)

            need_ytdlp = media_kind in ("video", "post") and not info.get("video_url")
            if need_ytdlp:
                yt_info = await self._probe_ytdlp_fast(url, cookies_file=cookies_file)
                if yt_info:
                    source = "ytdlp"
                    info = {
                        "title": yt_info.get("title") or info.get("title") or "",
                        "description": yt_info.get("description") or info.get("description") or "",
                        "thumb_url": yt_info.get("thumb_url") or info.get("thumb_url") or "",
                        "video_url": yt_info.get("video_url") or info.get("video_url") or "",
                        "photo_urls": info.get("photo_urls") or [],
                        "duration": yt_info.get("duration") if yt_info.get("duration") is not None else info.get("duration"),
                        "media_type": "video" if yt_info.get("video_url") else (info.get("media_type") or "video"),
                    }

            photo_urls: list[str] = list(info.get("photo_urls") or [])
            thumb_url = str(info.get("thumb_url") or "")
            video_url = str(info.get("video_url") or "")
            media_type = str(info.get("media_type") or ("video" if video_url else "photo"))
            if not thumb_url and photo_urls:
                thumb_url = photo_urls[0]

            token = self._register_token(
                thumb_url=thumb_url,
                photo_urls=photo_urls,
                video_url=video_url,
                cookies_file=cookies_file,
            )

            err_msg = ""
            if not thumb_url and not video_url and not photo_urls:
                err_msg = html_err or "Không lấy được bản xem trước (bài viết có thể riêng tư hoặc cần cookies.txt)."

            payload = self._build_preview_payload(
                url=url,
                media_kind=media_kind,
                media_type=media_type,
                title=str(info.get("title") or "") or url,
                description=str(info.get("description") or ""),
                duration=info.get("duration"),
                token=token,
                has_thumb=bool(thumb_url),
                photo_count=len(photo_urls),
                has_video=bool(video_url),
                source=source,
                error=err_msg,
            )
            if not err_msg:
                self._store_cache(cache_key, payload)
                if thumb_url:
                    self._spawn_bg_task(self.prefetch_thumb(token))
            return payload

    def _store_cache(self, cache_key: str, payload: dict[str, Any]) -> None:
        self._preview_cache[cache_key] = (time.monotonic(), payload)
        self._preview_cache.move_to_end(cache_key)
        while len(self._preview_cache) > self._PREVIEW_CACHE_MAX:
            self._preview_cache.popitem(last=False)

    @staticmethod
    def _build_preview_payload(
        *,
        url: str,
        media_kind: str,
        media_type: str,
        title: str,
        description: str,
        duration: int | None,
        token: str,
        has_thumb: bool,
        photo_count: int,
        has_video: bool,
        source: str,
        error: str,
    ) -> dict[str, Any]:
        thumb_proxy = f"/api/fb/preview-media?token={token}&kind=thumb" if has_thumb else ""
        photo_proxies = [f"/api/fb/preview-media?token={token}&kind=photo&idx={i}" for i in range(photo_count)]
        video_proxy = f"/api/fb/preview-media?token={token}&kind=video" if has_video else ""
        return {
            "url": url,
            "token": token,
            "media_kind": media_kind,
            "media_type": media_type,
            "title": title,
            "description": description,
            "duration": duration,
            "thumb_proxy_url": thumb_proxy,
            "photo_proxy_urls": photo_proxies,
            "video_proxy_url": video_proxy,
            "photo_count": photo_count,
            "has_video": has_video,
            "source": source,
            "error": error,
            "cached": False,
        }

    async def preview_text(self, raw_text: str) -> dict[str, Any]:
        cfg = load_fb_config()
        urls: list[str] = []
        seen_keys: set[str] = set()
        for line in (raw_text or "").splitlines():
            found = extract_facebook_url(line.strip())
            if not found:
                continue
            key = canonical_dedupe_key(found)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            urls.append(found)
            if len(urls) >= 20:
                break

        if not urls:
            found = extract_facebook_url(raw_text or "")
            if found:
                urls.append(found)

        if not urls:
            raise ValueError("Không tìm thấy đường dẫn Facebook hợp lệ để xem trước.")

        items = await asyncio.gather(*(self.probe_url(u, cookies_file=cfg.cookies_file) for u in urls))
        return {"items": list(items), "count": len(items)}

    def get_token_entry(self, token: str) -> dict[str, Any] | None:
        return self._tokens.get(token)

    async def get_cached_image_path(self, token: str, kind: str, idx: int = 0) -> tuple[Path, str] | None:
        entry = self._tokens.get(token)
        if not entry:
            return None

        if kind == "photo":
            photos = entry.get("photo_urls") or []
            if idx < 0 or idx >= len(photos):
                return None
            remote_url = photos[idx]
        else:
            remote_url = entry.get("thumb_url") or ""

        if not remote_url:
            return None

        digest = hashlib.sha1(remote_url.encode("utf-8", errors="ignore")).hexdigest()[:24]
        thumbs_dir = get_fb_thumbs_dir()
        for ext, mime in ((".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp"), (".gif", "image/gif")):
            candidate = thumbs_dir / f"{digest}{ext}"
            if candidate.exists() and candidate.stat().st_size > 0:
                return candidate, mime

        cache_key = f"{digest}"
        inflight = self._inflight_thumbs.get(cache_key)
        if inflight is not None:
            saved = await inflight
            if saved and saved.exists():
                return saved, self._mime_from_suffix(saved.suffix)
            return None

        task = asyncio.create_task(self._download_image_to_disk(remote_url, digest, entry.get("cookies_file", "")))
        self._inflight_thumbs[cache_key] = task
        try:
            saved = await task
            if saved and saved.exists():
                return saved, self._mime_from_suffix(saved.suffix)
            return None
        finally:
            self._inflight_thumbs.pop(cache_key, None)

    @staticmethod
    def _mime_from_suffix(suffix: str) -> str:
        return {
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }.get(suffix.lower(), "image/jpeg")

    async def _download_image_to_disk(self, remote_url: str, digest: str, cookies_file: str) -> Path | None:
        thumbs_dir = get_fb_thumbs_dir()
        async with self._thumb_sem:
            for ext in (".jpg", ".png", ".webp", ".gif"):
                existing = thumbs_dir / f"{digest}{ext}"
                if existing.exists() and existing.stat().st_size > 0:
                    return existing
            client = await self._get_client()
            cookies = self._load_cookies(cookies_file)
            tmp_path = thumbs_dir / f"{digest}.{uuid.uuid4().hex[:6]}.tmp"
            try:
                resp = await client.get(remote_url, cookies=cookies)
                resp.raise_for_status()
                if not resp.content:
                    return None
                ctype = (resp.headers.get("content-type") or "").lower()
                ext = ".jpg"
                if "png" in ctype:
                    ext = ".png"
                elif "webp" in ctype:
                    ext = ".webp"
                elif "gif" in ctype:
                    ext = ".gif"
                dest = thumbs_dir / f"{digest}{ext}"
                tmp_path.write_bytes(resp.content)
                os.replace(tmp_path, dest)
                return dest
            except Exception:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                return None

    async def prefetch_thumb(self, token: str) -> None:
        try:
            await self.get_cached_image_path(token, "thumb", 0)
        except Exception:
            pass

    async def open_video_stream(self, token: str, range_header: str | None = None) -> httpx.Response | None:
        entry = self._tokens.get(token)
        if not entry or not entry.get("video_url"):
            return None
        client = await self._get_client()
        cookies = self._load_cookies(entry.get("cookies_file", ""))
        headers: dict[str, str] = {"Accept": "*/*"}
        if range_header:
            headers["Range"] = range_header
        req = client.build_request("GET", entry["video_url"], headers=headers, cookies=cookies)
        return await client.send(req, stream=True)


fb_preview_service = FBPreviewService()
