"""Subprocess-isolated Facebook downloader (yt-dlp CLI + HTML/CDN photo extractor)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime
import html
from http.cookiejar import MozillaCookieJar
import json
import logging
import os
from pathlib import Path
import re
import time
import uuid
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from core.paths import build_internal_cmd, find_deno, find_ffmpeg
from core.resource_manager import resource_manager
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job
from .config import FBConfig, load_fb_config
from .url_utils import canonical_dedupe_key, classify_facebook_url, extract_facebook_url

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

FB_NAV_HEADERS: dict[str, str] = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

FB_MEDIA_HEADERS: dict[str, str] = {
    "User-Agent": _USER_AGENT,
    "Accept": "*/*",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.facebook.com/",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Site": "cross-site",
}

_THUMB_OR_ASSET_RE = re.compile(
    r"(emoji\.php|static\.xx\.fbcdn\.net|/rsrc\.php|[ps](?:16|24|32|40|48|50|60|64|75|80|100)x(?:16|24|32|40|48|50|60|64|75|80|100)|_nc_cat=1&.*cp0|safe_image\.php|t39\.30808-1|t1\.30497-1|/p(?:50|60|100|160)x(?:50|60|100|160)/|/s(?:100|160)x(?:100|160)/)",
    re.IGNORECASE,
)

_JSON_IMAGE_PATTERNS = (
    re.compile(r'"viewer_image"\s*:\s*\{[^{}]*?"uri"\s*:\s*"([^"]+)"', re.DOTALL),
    re.compile(r'"full_width_image"\s*:\s*\{[^{}]*?"uri"\s*:\s*"([^"]+)"', re.DOTALL),
    re.compile(r'"photo_image"\s*:\s*\{[^{}]*?"uri"\s*:\s*"([^"]+)"', re.DOTALL),
    re.compile(r'"image"\s*:\s*\{[^{}]*?"uri"\s*:\s*"([^"]+)"', re.DOTALL),
)

_NO_VIDEO_FALLBACK_MARKERS = (
    "no video formats found",
    "cannot parse data",
    "unsupported url",
    "there is no video",
    "no video could be found",
    "unable to extract video",
)


@dataclass
class FBDownloadTask:
    task_id: str
    url: str
    media_kind: str
    quality: str
    status: str = "pending"  # pending | downloading | completed | failed | cancelled
    progress_text: str = "Đang chờ..."
    title: str = ""
    output_files: list[str] = field(default_factory=list)
    error: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sanitize_filename(name: str, max_len: int = 80) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name or "").strip(" ._")
    if not cleaned:
        cleaned = "facebook_media"
    return cleaned[:max_len].rstrip(" ._") or "facebook_media"


def unique_file_path(directory: str | Path, base_name: str, ext: str) -> Path:
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    ext = ext if ext.startswith(".") else f".{ext}"
    candidate = target_dir / f"{base_name}{ext}"
    idx = 1
    while candidate.exists():
        candidate = target_dir / f"{base_name}_{idx}{ext}"
        idx += 1
    return candidate


def _decode_json_url(raw_url: str) -> str:
    text = raw_url.replace("\\/", "/")
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    return html.unescape(text).strip()


def _is_candidate_fb_photo_url(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if "fbcdn.net" not in host and "fbsbx.com" not in host:
        return False
    if _THUMB_OR_ASSET_RE.search(url):
        return False
    lower_path = parsed.path.lower()
    if any(ext in lower_path for ext in (".jpg", ".jpeg", ".png", ".webp")):
        return True
    return "scontent" in host


def _photo_dedupe_key(url: str) -> str:
    parsed = urlparse(url)
    filename = Path(parsed.path).name
    return filename.lower() if filename else parsed.path.lower()


def _resolution_score(url: str) -> int:
    lower = url.lower()
    score = 5000 if "stp=" not in lower else 0
    dim_match = re.search(r"[ps](\d+)x(\d+)", lower)
    if dim_match:
        score += min(int(dim_match.group(1)), 4000)
    if "nc_cat" in lower:
        score += 10
    return score


_FB_SCRIPT_JSON_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_FB_SKIP_JSON_KEYS = frozenset(
    {
        "comments",
        "display_comments",
        "comment_list_renderer",
        "feedback",
        "feedback_context",
        "related_stories",
        "suggested_stories",
        "actors",
        "actor",
        "author",
        "owner",
        "profile_picture",
        "profile_photo",
        "cover_photo",
        "secondary_actors",
        "top_reactions",
        "ufi_renderer",
    }
)


def _extract_uris_from_attachment_node(node: Any, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _extract_uris_from_attachment_node(item, out)
        return
    if not isinstance(node, dict):
        return
    for key in ("viewer_image", "full_width_image", "photo_image", "image"):
        img_obj = node.get(key)
        if isinstance(img_obj, dict):
            uri = str(img_obj.get("uri") or img_obj.get("url") or "").strip()
            if uri:
                w = img_obj.get("width")
                h = img_obj.get("height")
                if isinstance(w, (int, float)) and isinstance(h, (int, float)) and max(w, h) > 0 and max(w, h) < 240:
                    pass
                else:
                    decoded = _decode_json_url(uri)
                    if _is_candidate_fb_photo_url(decoded):
                        out.append(decoded)
    for k, v in node.items():
        if k in _FB_SKIP_JSON_KEYS:
            continue
        if isinstance(v, (dict, list)):
            _extract_uris_from_attachment_node(v, out)


def _find_story_texts(node: Any, texts: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _find_story_texts(item, texts)
        return
    if not isinstance(node, dict):
        return
    msg = node.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("text"), str):
        cleaned = msg["text"].strip()
        if len(cleaned) >= 20:
            texts.append(cleaned)
    for k, v in node.items():
        if k in _FB_SKIP_JSON_KEYS:
            continue
        if isinstance(v, (dict, list)):
            _find_story_texts(v, texts)


def _walk_fb_story_groups(node: Any, groups: list[tuple[list[str], str]]) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_fb_story_groups(item, groups)
        return
    if not isinstance(node, dict):
        return

    # Identify a primary story / post content node
    story_obj = None
    if isinstance(node.get("story"), dict) and ("attachments" in node["story"] or "message" in node["story"]):
        story_obj = node["story"]
    elif "attachments" in node or "all_subattachments" in node or "subattachments" in node:
        story_obj = node

    if story_obj is not None:
        photos: list[str] = []
        for att_key in ("all_subattachments", "subattachments", "attachments"):
            if att_key in story_obj:
                _extract_uris_from_attachment_node(story_obj[att_key], photos)
        if not photos and "media" in story_obj:
            _extract_uris_from_attachment_node(story_obj["media"], photos)
        texts: list[str] = []
        _find_story_texts(node, texts)
        best_text = max(texts, key=len) if texts else ""
        if photos or best_text:
            groups.append((photos, best_text))
            if photos:
                return

    for k, v in node.items():
        if k in _FB_SKIP_JSON_KEYS:
            continue
        if isinstance(v, (dict, list)):
            _walk_fb_story_groups(v, groups)


def extract_scoped_fb_post_data(html_text: str) -> dict[str, Any]:
    """Extract photos and full post text strictly scoped to the primary target Facebook post."""
    if not html_text:
        return {"photo_urls": [], "full_text": "", "scoped": False}

    groups: list[tuple[list[str], str]] = []
    for match in _FB_SCRIPT_JSON_RE.finditer(html_text):
        raw = (match.group(1) or "").strip()
        if not raw or ("attachments" not in raw and "all_subattachments" not in raw and "message" not in raw):
            continue
        try:
            parsed = json.loads(raw)
        except Exception:
            continue
        _walk_fb_story_groups(parsed, groups)

    best_photos: list[str] = []
    best_text = ""
    for photos, txt in groups:
        if photos and not best_photos:
            best_photos = photos
        if len(txt) > len(best_text):
            best_text = txt

    if not best_photos and not best_text:
        return {"photo_urls": [], "full_text": "", "scoped": False}

    best_by_key: dict[str, str] = {}
    ordered_keys: list[str] = []
    for cand in best_photos:
        k = _photo_dedupe_key(cand)
        if k not in best_by_key:
            best_by_key[k] = cand
            ordered_keys.append(k)
        elif _resolution_score(cand) > _resolution_score(best_by_key[k]):
            best_by_key[k] = cand

    return {
        "photo_urls": [best_by_key[k] for k in ordered_keys],
        "full_text": best_text,
        "scoped": bool(ordered_keys),
    }


def extract_photo_urls_from_html(html_text: str) -> list[str]:
    if not html_text:
        return []
    from bs4 import BeautifulSoup

    scoped = extract_scoped_fb_post_data(html_text)
    if scoped["photo_urls"]:
        return list(scoped["photo_urls"])

    raw_candidates: list[str] = []
    for pattern in _JSON_IMAGE_PATTERNS:
        for match in pattern.finditer(html_text):
            raw_candidates.append(_decode_json_url(match.group(1)))

    soup = BeautifulSoup(html_text, "html.parser")
    for meta_key, attr in (("og:image", "property"), ("twitter:image", "name"), ("twitter:image", "property")):
        for tag in soup.find_all("meta", attrs={attr: meta_key}):
            content = tag.get("content")
            if isinstance(content, str) and content.strip():
                raw_candidates.append(html.unescape(content.strip()))

    for img in soup.find_all("img"):
        src = img.get("src")
        if isinstance(src, str) and src.strip():
            raw_candidates.append(html.unescape(src.strip()))

    best_by_key: dict[str, str] = {}
    ordered_keys: list[str] = []
    for candidate in raw_candidates:
        if not _is_candidate_fb_photo_url(candidate):
            continue
        key = _photo_dedupe_key(candidate)
        if key not in best_by_key:
            best_by_key[key] = candidate
            ordered_keys.append(key)
        elif _resolution_score(candidate) > _resolution_score(best_by_key[key]):
            best_by_key[key] = candidate

    return [best_by_key[k] for k in ordered_keys]


def _build_http_session(cookies_file: str = "") -> Any:
    import requests

    session = requests.Session()
    session.headers.update(FB_NAV_HEADERS)
    if cookies_file and os.path.isfile(cookies_file):
        jar = MozillaCookieJar(cookies_file)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(jar)
        except Exception:
            pass
    return session


def _infer_image_extension(url: str, content_type: str = "") -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    path_lower = urlparse(url).path.lower()
    for ext in (".png", ".webp", ".gif", ".jpeg", ".jpg"):
        if path_lower.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def download_direct_image(
    url: str,
    output_dir: str | Path,
    cookies_file: str = "",
    base_name: Optional[str] = None,
) -> list[str]:
    session = _build_http_session(cookies_file)
    resp = session.get(url, headers=FB_MEDIA_HEADERS, timeout=30, stream=True)
    resp.raise_for_status()

    ext = _infer_image_extension(url, resp.headers.get("Content-Type", ""))
    raw_stem = base_name or Path(urlparse(url).path).stem or "facebook_photo"
    safe_stem = sanitize_filename(raw_stem, max_len=70)
    out_path = unique_file_path(output_dir, safe_stem, ext)

    with open(out_path, "wb") as fh:
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                fh.write(chunk)
    return [str(out_path)]


def download_facebook_photos(
    url: str,
    output_dir: str | Path,
    cookies_file: str = "",
    progress_cb: Optional[Callable[[str], None]] = None,
) -> tuple[str, list[str]]:
    from bs4 import BeautifulSoup

    session = _build_http_session(cookies_file)
    if progress_cb:
        progress_cb("Đang quét ảnh từ bài viết...")

    resp = session.get(url, timeout=30, allow_redirects=True)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    og_title = soup.find("meta", attrs={"property": "og:title"})
    page_title = ""
    if og_title and isinstance(og_title.get("content"), str):
        page_title = html.unescape(og_title["content"].strip())
    elif soup.title and soup.title.string:
        page_title = soup.title.string.strip()

    image_urls = extract_photo_urls_from_html(resp.text)
    if not image_urls:
        raise RuntimeError(
            "Không tìm thấy ảnh có thể tải ở URL này (bài viết có thể riêng tư hoặc cần cookies.txt)."
        )

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    fallback_id = qs.get("fbid", [""])[0] or Path(parsed.path.rstrip("/")).name or "photo"
    title_prefix = sanitize_filename(page_title or f"fb_photo_{fallback_id}", max_len=55)

    saved_files: list[str] = []
    total = len(image_urls)
    for idx, img_url in enumerate(image_urls, start=1):
        if progress_cb:
            progress_cb(f"Đang tải ảnh {idx}/{total}...")
        suffix = f"_{idx}" if total > 1 else ""
        paths = download_direct_image(
            img_url,
            output_dir=output_dir,
            cookies_file=cookies_file,
            base_name=f"{title_prefix}{suffix}",
        )
        saved_files.extend(paths)
    return (page_title or title_prefix), saved_files


def build_ytdlp_cli_args(quality: str, output_dir: str, cookies_file: str = "") -> list[str]:
    ffmpeg_exe = find_ffmpeg()
    deno_exe = find_deno()
    has_ffmpeg = bool(ffmpeg_exe)

    q = (quality or "best").lower()
    args = [
        *build_internal_cmd("ytdlp"),
        "--newline",
        "--windows-filenames",
        "--user-agent",
        _USER_AGENT,
        "--output",
        os.path.join(output_dir, "%(title).80s [%(id)s].%(ext)s"),
        "--print",
        "after_move:OMNI_FILE:%(filepath)s",
    ]
    if ffmpeg_exe:
        args.extend(["--ffmpeg-location", ffmpeg_exe])
    if deno_exe:
        args.extend(["--js-runtimes", f"deno:{deno_exe}"])
    if cookies_file and os.path.isfile(cookies_file):
        args.extend(["--cookies", cookies_file])

    if q == "audio":
        args.extend(["-f", "ba/b"])
        if has_ffmpeg:
            args.extend(["-x", "--audio-format", "mp3", "--audio-quality", "192K"])
    elif q == "1080p":
        if has_ffmpeg:
            args.extend(["-f", "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b", "--merge-output-format", "mp4"])
        else:
            args.extend(["-f", "b[ext=mp4][height<=1080]/b[height<=1080]/b[ext=mp4]/b"])
    elif q == "720p":
        if has_ffmpeg:
            args.extend(["-f", "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b", "--merge-output-format", "mp4"])
        else:
            args.extend(["-f", "b[ext=mp4][height<=720]/b[height<=720]/b[ext=mp4]/b"])
    else:
        if has_ffmpeg:
            args.extend(["-f", "bv*+ba/b", "--merge-output-format", "mp4"])
        else:
            args.extend(["-f", "b[ext=mp4]/b"])

    return args


class FBDownloadManager:
    """Async Facebook download manager using ResourceManager semaphores and subprocess yt-dlp."""

    def __init__(self) -> None:
        self.tasks: dict[str, FBDownloadTask] = {}
        self._running: dict[str, asyncio.Task[None]] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}

    def active_job_count(self) -> int:
        return sum(1 for t in self.tasks.values() if t.status in ("pending", "downloading"))

    def list_tasks(self) -> list[dict[str, Any]]:
        return [t.to_dict() for t in reversed(list(self.tasks.values()))]

    def enqueue_text(self, raw_text: str, quality: str | None = None) -> dict[str, Any]:
        cfg = load_fb_config()
        chosen_q = quality if quality in ("best", "1080p", "720p", "audio") else cfg.quality
        urls: list[str] = []
        seen_keys: set[str] = set()

        for line in (raw_text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            found = extract_facebook_url(line)
            if not found:
                continue
            key = canonical_dedupe_key(found)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            urls.append(found)

        if not urls:
            # Fallback: try whole text as one block
            found = extract_facebook_url(raw_text or "")
            if found:
                urls.append(found)

        if not urls:
            raise ValueError("Không tìm thấy đường dẫn Facebook hợp lệ trong nội dung bạn dán.")

        added: list[dict[str, Any]] = []
        for url in urls:
            task = FBDownloadTask(
                task_id=uuid.uuid4().hex[:10],
                url=url,
                media_kind=classify_facebook_url(url),
                quality=chosen_q,
            )
            self.tasks[task.task_id] = task
            self._running[task.task_id] = asyncio.create_task(self._run_task(task))
            added.append(task.to_dict())
        return {"added": added, "count": len(added)}

    async def cancel(self, task_id: str) -> dict[str, Any] | None:
        task = self.tasks.get(task_id)
        if not task:
            return None
        proc = self._procs.get(task_id)
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        bg = self._running.get(task_id)
        if bg and not bg.done():
            bg.cancel()
            await asyncio.gather(bg, return_exceptions=True)
        task.status = "cancelled"
        task.progress_text = "Đã hủy"
        task.updated_at = time.time()
        return task.to_dict()

    async def remove(self, task_id: str) -> bool:
        if task_id not in self.tasks:
            return False
        await self.cancel(task_id)
        self.tasks.pop(task_id, None)
        return True

    def clear_finished(self) -> int:
        done_ids = [
            tid for tid, t in self.tasks.items() if t.status in ("completed", "failed", "cancelled")
        ]
        for tid in done_ids:
            self.tasks.pop(tid, None)
        return len(done_ids)

    async def stop_all(self) -> None:
        for tid in list(self._running.keys()):
            await self.cancel(tid)

    async def _run_task(self, task: FBDownloadTask) -> None:
        try:
            async with resource_manager.download_sem:
                cfg = load_fb_config()
                Path(cfg.download_dir).mkdir(parents=True, exist_ok=True)
                task.status = "downloading"
                task.progress_text = "Đang khởi tạo..."
                task.updated_at = time.time()

                title, files = await self._dispatch(task, cfg)
                task.title = title or task.url
                task.output_files = files
                task.status = "completed"
                task.progress_text = f"Hoàn tất ({len(files)} tệp)"
                task.updated_at = time.time()
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.progress_text = "Đã hủy"
            task.updated_at = time.time()
        except Exception as exc:
            task.status = "failed"
            task.error = str(exc) or exc.__class__.__name__
            task.progress_text = "Lỗi"
            task.updated_at = time.time()
            logger.warning("Facebook task %s failed: %s", task.task_id, task.error)
        finally:
            self._running.pop(task.task_id, None)
            self._procs.pop(task.task_id, None)

    async def _dispatch(self, task: FBDownloadTask, cfg: FBConfig) -> tuple[str, list[str]]:
        if task.media_kind == "direct_image":
            task.progress_text = "Đang tải ảnh..."
            files = await asyncio.to_thread(
                download_direct_image, task.url, cfg.download_dir, cfg.cookies_file
            )
            return (Path(files[0]).name if files else task.url), files

        if task.media_kind == "photo":
            try:
                return await self._download_photos(task, cfg)
            except Exception as photo_err:
                try:
                    return await self._download_ytdlp_subprocess(task, cfg)
                except Exception:
                    raise photo_err

        try:
            return await self._download_ytdlp_subprocess(task, cfg)
        except Exception as vid_err:
            err_lower = str(vid_err).lower()
            should_fallback = task.media_kind == "post" or any(
                marker in err_lower for marker in _NO_VIDEO_FALLBACK_MARKERS
            )
            if should_fallback:
                try:
                    task.progress_text = "Không thấy video, đang thử tải ảnh..."
                    task.updated_at = time.time()
                    return await self._download_photos(task, cfg)
                except Exception:
                    raise vid_err
            raise

    async def _download_photos(self, task: FBDownloadTask, cfg: FBConfig) -> tuple[str, list[str]]:
        def on_prog(msg: str) -> None:
            task.progress_text = msg
            task.updated_at = time.time()

        return await asyncio.to_thread(
            download_facebook_photos, task.url, cfg.download_dir, cfg.cookies_file, on_prog
        )

    async def _download_ytdlp_subprocess(self, task: FBDownloadTask, cfg: FBConfig) -> tuple[str, list[str]]:
        cmd = build_ytdlp_cli_args(task.quality, cfg.download_dir, cfg.cookies_file) + [task.url]
        kwargs: dict[str, Any] = {}
        if SUBPROCESS_FLAGS:
            kwargs["creationflags"] = SUBPROCESS_FLAGS

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )
        assign_pid_to_job(proc.pid)
        self._procs[task.task_id] = proc

        output_files: list[str] = []
        last_lines: list[str] = []
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if line.startswith("OMNI_FILE:"):
                fp = line[len("OMNI_FILE:") :].strip()
                if fp and os.path.exists(fp) and fp not in output_files:
                    output_files.append(fp)
            else:
                last_lines.append(line)
                if len(last_lines) > 25:
                    last_lines.pop(0)
                m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?%)(?:\s+of\s+\S+)?\s+at\s+(\S+)", line)
                if m:
                    task.progress_text = f"Đang tải {m.group(1)} ({m.group(2)})"
                    task.updated_at = time.time()
                elif "[Merger]" in line or "[ExtractAudio]" in line:
                    task.progress_text = "Đang ghép/xử lý FFmpeg..."
                    task.updated_at = time.time()

        rc = await proc.wait()
        if rc != 0:
            err_tail = "\n".join(last_lines[-6:])
            raise RuntimeError(err_tail or f"yt-dlp thoát với mã {rc}")

        if not output_files:
            raise RuntimeError("yt-dlp hoàn tất nhưng không thấy file đầu ra.")

        title = Path(output_files[0]).stem
        return title, output_files


fb_manager = FBDownloadManager()
