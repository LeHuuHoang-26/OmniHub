import argparse
import asyncio
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from PIL import Image, ImageSequence

from core.paths import (
    DATA_DIR,
    find_deno as _core_find_deno,
    find_ffmpeg as _core_find_ffmpeg,
    get_python_exe,
)
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job

SOCIAL_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "instagram.com",
    "facebook.com",
    "fb.watch",
    "x.com",
    "twitter.com",
    "reddit.com",
    "v.redd.it",
    "twitch.tv",
    "soundcloud.com",
    "vimeo.com",
    "dailymotion.com",
    "bilibili.com",
    "pixiv.net",
)

DIRECT_MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".ico", ".avif",
    ".mp4", ".webm", ".mov", ".mkv", ".m4v", ".ogv",
    ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac",
}

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".ico", ".tiff", ".avif"}


def find_ffmpeg() -> Optional[str]:
    return _core_find_ffmpeg()


def find_ytdlp_version() -> Optional[str]:
    try:
        kwargs: dict[str, Any] = {}
        if SUBPROCESS_FLAGS:
            kwargs["creationflags"] = SUBPROCESS_FLAGS
        proc = subprocess.run(
            [get_python_exe(False), "-m", "yt_dlp", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            **kwargs,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return None


def find_deno() -> Optional[str]:
    return _core_find_deno()


def is_youtube_non_video_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
        if host != "youtube.com":
            return False
        path = (parsed.path or "/").rstrip("/") or "/"
        if path in ("/", "/feed/subscriptions", "/feed/history", "/feed/library", "/feed/playlists", "/feed/you"):
            return True
        if path == "/results" or path.startswith("/@") or path.startswith("/channel/"):
            return True
    except Exception:
        pass
    return False


def is_valid_http_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def is_social_or_stream_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith(".m3u8") or path_lower.endswith(".mpd"):
        return True
    return any(host == d or host.endswith(f".{d}") for d in SOCIAL_DOMAINS)


def sanitize_name(raw: str, fallback: str = "media") -> str:
    if not raw or not isinstance(raw, str):
        return fallback
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw)
    cleaned = re.sub(r"\.\.+", ".", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip(" .")
    return cleaned or fallback


def sanitize_subdir(raw: str) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    parts = [p for p in re.split(r"[/\\]+", raw) if p and p not in (".", "..")]
    safe_parts = [sanitize_name(p, "") for p in parts]
    safe_parts = [p for p in safe_parts if p]
    return os.path.join(*safe_parts) if safe_parts else ""


def unique_dest_path(folder: Path, stem: str, ext: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    clean_ext = ext.lstrip(".").lower() or "bin"
    candidate = folder / f"{stem}.{clean_ext}"
    idx = 2
    while candidate.exists():
        candidate = folder / f"{stem} ({idx}).{clean_ext}"
        idx += 1
    return candidate


def is_allowed_origin(origin: str) -> bool:
    if not origin:
        return True
    return (
        origin.startswith("chrome-extension://")
        or origin.startswith("moz-extension://")
        or origin.startswith("http://127.0.0.1")
        or origin.startswith("http://localhost")
    )


@web.middleware
async def cors_middleware(request: web.Request, handler):
    origin = request.headers.get("Origin", "")
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)

    if origin and is_allowed_origin(origin):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    elif not origin:
        resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return resp


CONFIG_PATH = DATA_DIR / "companion_config.json"


def load_saved_output_dir() -> Optional[Path]:
    try:
        if CONFIG_PATH.is_file():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            raw = (data.get("output_dir") or "").strip()
            if raw:
                p = Path(raw)
                if p.is_absolute():
                    return p
    except Exception:
        pass
    return None


def validate_and_set_output_dir(state: "CompanionState", raw_path: str) -> Path:
    if not raw_path or not isinstance(raw_path, str):
        raise ValueError("Đường dẫn thư mục trống")
    cleaned = raw_path.strip().strip('"').strip("'")
    p = Path(cleaned)
    if not p.is_absolute():
        raise ValueError("Vui lòng nhập đường dẫn tuyệt đối (ví dụ: D:\\Media)")
    resolved = p.resolve()

    if len(resolved.parts) <= 1 or resolved == Path(resolved.anchor):
        raise ValueError("Không thể chọn thư mục gốc ổ đĩa")

    blocked_roots = [
        Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve(),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")).resolve(),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")).resolve(),
    ]
    for blk in blocked_roots:
        if resolved == blk or resolved.is_relative_to(blk):
            raise ValueError(f"Không thể lưu vào thư mục hệ thống: {blk}")

    resolved.mkdir(parents=True, exist_ok=True)
    state.output_root = resolved
    if state.persist_config:
        CONFIG_PATH.write_text(
            json.dumps({"output_dir": str(resolved)}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return resolved


class CompanionState:
    def __init__(
        self,
        output_root: Path,
        persist_config: bool = False,
        semaphore: Optional[asyncio.Semaphore] = None,
    ):
        self.output_root = output_root.resolve()
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.persist_config = persist_config
        self.ffmpeg_path = find_ffmpeg()
        self.ytdlp_version = find_ytdlp_version()
        self.deno_path = find_deno()
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.job_procs: Dict[str, asyncio.subprocess.Process] = {}
        self.semaphore = semaphore or asyncio.Semaphore(3)

    def update_job(self, job_id: str, **fields):
        if job_id in self.jobs:
            self.jobs[job_id].update(fields)
            self.jobs[job_id]["updated_at"] = time.time()


async def run_ffmpeg(
    state: CompanionState, job_id: str, args: list[str], cwd: Optional[Path] = None
) -> None:
    if not state.ffmpeg_path:
        raise RuntimeError("FFmpeg không khả dụng trên hệ thống")
    kwargs: dict[str, Any] = {}
    if SUBPROCESS_FLAGS:
        kwargs["creationflags"] = SUBPROCESS_FLAGS
    proc = await asyncio.create_subprocess_exec(
        state.ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        *args,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    assign_pid_to_job(proc.pid)
    state.job_procs[job_id] = proc
    _, stderr = await proc.communicate()
    state.job_procs.pop(job_id, None)
    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(err_text or f"FFmpeg thoát với mã {proc.returncode}")


def write_netscape_cookies(cookies: list[Dict[str, Any]], dest_path: Path) -> Optional[Path]:
    if not cookies or not isinstance(cookies, list):
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        if not isinstance(c, dict):
            continue
        domain = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        value = str(c.get("value") or "")
        if not domain or not name or "\n" in name or "\n" in value:
            continue
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        secure = "TRUE" if c.get("secure") else "FALSE"
        exp = int(c.get("expirationDate") or 0)
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{exp}\t{name}\t{value}")
    if len(lines) <= 1:
        return None
    dest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest_path


def build_cookie_header_for_url(
    cookies: Optional[list[Dict[str, Any]]], fallback_header: str, target_url: str
) -> str:
    host = (urlparse(target_url).hostname or "").lower()
    if cookies and isinstance(cookies, list) and host:
        pairs = []
        for c in cookies:
            if not isinstance(c, dict):
                continue
            c_domain = str(c.get("domain") or "").lstrip(".").lower()
            name = str(c.get("name") or "").strip()
            value = str(c.get("value") or "")
            if not c_domain or not name:
                continue
            if host == c_domain or host.endswith(f".{c_domain}"):
                pairs.append(f"{name}={value}")
        return "; ".join(pairs)
    return fallback_header or ""


def resolve_referer_for_url(url: str, referer: str) -> str:
    if referer and is_valid_http_url(referer):
        return referer
    host = (urlparse(url).hostname or "").lower()
    if host == "pximg.net" or host.endswith(".pximg.net"):
        return "https://www.pixiv.net/"
    return ""


async def download_direct(
    url: str,
    referer: str,
    tmp_dir: Path,
    state: CompanionState,
    job_id: str,
    cookies: Optional[list[Dict[str, Any]]] = None,
    cookie_header: str = "",
) -> Optional[Path]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    effective_referer = resolve_referer_for_url(url, referer)
    if effective_referer:
        headers["Referer"] = effective_referer
    scoped_cookie = build_cookie_header_for_url(cookies, cookie_header, url)
    if scoped_cookie:
        headers["Cookie"] = scoped_cookie

    timeout = aiohttp.ClientTimeout(total=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as resp:
            if resp.status >= 400:
                return None
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if "text/html" in ctype or "application/xhtml" in ctype:
                return None

            parsed = urlparse(str(resp.url))
            ext = Path(parsed.path).suffix.lower()
            if not ext or len(ext) > 6:
                ext = mimetypes.guess_extension(ctype) or ".bin"
                if ext == ".jpe":
                    ext = ".jpg"

            out_path = tmp_dir / f"source{ext}"
            total = int(resp.headers.get("Content-Length") or 0)
            written = 0
            with open(out_path, "wb") as fh:
                async for chunk in resp.content.iter_chunked(65536):
                    if state.jobs.get(job_id, {}).get("status") == "cancelled":
                        raise RuntimeError("Đã hủy tác vụ")
                    fh.write(chunk)
                    written += len(chunk)
                    if total > 0:
                        pct = 15 + int((written / total) * 45)
                        state.update_job(job_id, progress=min(60, pct), message="Đang tải file nguồn...")
            return out_path


PIXIV_ARTWORK_RE = re.compile(
    r"^https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)", re.IGNORECASE
)


async def download_pixiv_artwork(
    url: str,
    target_format: str,
    tmp_dir: Path,
    state: CompanionState,
    job_id: str,
    cookies: Optional[list[Dict[str, Any]]] = None,
    cookie_header: str = "",
    pixiv_api_base: str = "",
) -> Path:
    m = PIXIV_ARTWORK_RE.match(url.strip())
    if not m:
        raise RuntimeError("URL Pixiv không hợp lệ")
    illust_id = m.group(1)

    api_base = "https://www.pixiv.net"
    if pixiv_api_base:
        parsed_base = urlparse(pixiv_api_base)
        if parsed_base.scheme == "http" and parsed_base.hostname in ("127.0.0.1", "localhost"):
            api_base = pixiv_api_base.rstrip("/")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": f"https://www.pixiv.net/artworks/{illust_id}",
        "Accept": "application/json",
    }
    scoped_cookie = build_cookie_header_for_url(cookies, cookie_header, f"{api_base}/ajax/illust/{illust_id}")
    if scoped_cookie:
        headers["Cookie"] = scoped_cookie

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        state.update_job(job_id, progress=18, message=f"Đang lấy thông tin Pixiv #{illust_id}...")
        async with session.get(f"{api_base}/ajax/illust/{illust_id}", headers=headers) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Pixiv trả về HTTP {resp.status} (có thể cần đăng nhập Pixiv trên trình duyệt)")
            illust_json = await resp.json()

        if illust_json.get("error"):
            msg = illust_json.get("message") or "Không thể truy cập tác phẩm Pixiv (có thể cần đăng nhập)"
            raise RuntimeError(msg)

        body = illust_json.get("body") or {}
        illust_type = body.get("illustType")

        # Type 2 = Ugoira (animated)
        if illust_type == 2:
            state.update_job(job_id, progress=28, message="Đang lấy metadata Ugoira...")
            async with session.get(
                f"{api_base}/ajax/illust/{illust_id}/ugoira_meta", headers=headers
            ) as meta_resp:
                if meta_resp.status >= 400:
                    raise RuntimeError(f"Không lấy được Ugoira meta (HTTP {meta_resp.status})")
                meta_json = await meta_resp.json()
            if meta_json.get("error"):
                raise RuntimeError(meta_json.get("message") or "Lỗi lấy Ugoira metadata")

            meta_body = meta_json.get("body") or {}
            zip_url = meta_body.get("originalSrc") or meta_body.get("src")
            frames = meta_body.get("frames") or []
            if not zip_url or not frames:
                raise RuntimeError("Pixiv Ugoira không có dữ liệu khung hình")

            state.update_job(job_id, progress=38, message="Đang tải gói frame Ugoira ZIP...")
            zip_path = tmp_dir / f"pixiv_{illust_id}_ugoira.zip"
            dl_headers = {
                "User-Agent": headers["User-Agent"],
                "Referer": "https://www.pixiv.net/",
            }
            zip_cookie = build_cookie_header_for_url(cookies, cookie_header, zip_url)
            if zip_cookie:
                dl_headers["Cookie"] = zip_cookie
            async with session.get(zip_url, headers=dl_headers) as zresp:
                if zresp.status >= 400:
                    raise RuntimeError(f"Không tải được Ugoira ZIP (HTTP {zresp.status})")
                with open(zip_path, "wb") as fh:
                    async for chunk in zresp.content.iter_chunked(65536):
                        fh.write(chunk)

            if target_format == "frames_zip":
                return zip_path

            ugoira_dir = tmp_dir / "ugoira_frames"
            ugoira_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                for member in zf.infolist():
                    member_name = Path(member.filename).name
                    if not member_name or member.is_dir():
                        continue
                    with zf.open(member, "r") as src_f, open(ugoira_dir / member_name, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)

            concat_lines = []
            last_file = None
            for fr in frames:
                fname = Path(str(fr.get("file") or "")).name
                if not fname or not (ugoira_dir / fname).is_file():
                    continue
                delay_s = max(0.01, float(fr.get("delay") or 80) / 1000.0)
                concat_lines.append(f"file '{fname}'")
                concat_lines.append(f"duration {delay_s:.6f}")
                last_file = fname
            if not last_file:
                raise RuntimeError("Gói Ugoira ZIP không chứa frame hợp lệ")
            concat_lines.append(f"file '{last_file}'")

            (ugoira_dir / "concat.txt").write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            state.update_job(job_id, progress=55, message="Đang ghép khung hình Ugoira thành MP4...")
            rendered_mp4 = tmp_dir / f"pixiv_{illust_id}.mp4"
            await run_ffmpeg(
                state,
                job_id,
                [
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    "concat.txt",
                    "-vsync",
                    "vfr",
                    "-vf",
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(rendered_mp4),
                ],
                cwd=ugoira_dir,
            )
            return rendered_mp4

        # Illustration / Manga pages
        state.update_job(job_id, progress=30, message="Đang lấy danh sách trang ảnh Pixiv...")
        async with session.get(f"{api_base}/ajax/illust/{illust_id}/pages", headers=headers) as pages_resp:
            if pages_resp.status >= 400:
                raise RuntimeError(f"Không lấy được danh sách ảnh Pixiv (HTTP {pages_resp.status})")
            pages_json = await pages_resp.json()
        pages = pages_json.get("body") or []
        if not pages:
            raise RuntimeError("Không tìm thấy ảnh gốc trên Pixiv")

        if target_format == "frames_zip" and len(pages) > 1:
            zip_out = tmp_dir / f"pixiv_{illust_id}_pages.zip"
            with zipfile.ZipFile(zip_out, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx, page in enumerate(pages, start=1):
                    img_url = (page.get("urls") or {}).get("original")
                    if not img_url:
                        continue
                    dl_path = await download_direct(
                        img_url,
                        f"https://www.pixiv.net/artworks/{illust_id}",
                        tmp_dir,
                        state,
                        job_id,
                        cookies=cookies,
                        cookie_header=cookie_header,
                    )
                    if dl_path and dl_path.exists():
                        zf.write(dl_path, arcname=f"page_{idx:03d}{dl_path.suffix}")
                        dl_path.unlink(missing_ok=True)
            return zip_out

        first_url = (pages[0].get("urls") or {}).get("original")
        if not first_url:
            raise RuntimeError("Pixiv không trả về URL ảnh gốc")
        dl_path = await download_direct(
            first_url,
            f"https://www.pixiv.net/artworks/{illust_id}",
            tmp_dir,
            state,
            job_id,
            cookies=cookies,
            cookie_header=cookie_header,
        )
        if not dl_path:
            raise RuntimeError("Không thể tải ảnh gốc từ máy chủ Pixiv (403/404)")
        return dl_path


async def download_with_ytdlp(
    url: str,
    target_format: str,
    video_quality: str,
    tmp_dir: Path,
    state: CompanionState,
    job_id: str,
    cookies_file: Optional[Path] = None,
) -> Path:
    if not state.ytdlp_version:
        raise RuntimeError("yt-dlp chưa được cài đặt trong môi trường Python")
    if is_youtube_non_video_url(url):
        raise RuntimeError(
            "Đang ở trang chủ/danh sách YouTube — hãy mở một trang video cụ thể (watch?v=... hoặc shorts/...) rồi bấm tải."
        )

    out_template = str(tmp_dir / "%(title).80B [%(id)s].%(ext)s")
    cmd = [
        get_python_exe(False),
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--newline",
        "--no-warnings",
        "--restrict-filenames",
        "--concurrent-fragments",
        "4",
        "-o",
        out_template,
    ]
    if state.deno_path:
        cmd.extend(["--js-runtimes", f"deno:{state.deno_path}"])
    if cookies_file and cookies_file.is_file():
        cmd.extend(["--cookies", str(cookies_file)])
    if state.ffmpeg_path:
        cmd.extend(["--ffmpeg-location", str(Path(state.ffmpeg_path).parent)])

    fmt = (target_format or "mp4").lower()
    if fmt in ("mp3", "m4a", "wav", "flac"):
        cmd.extend(["-f", "bestaudio/best"])
    elif fmt == "mp4":
        q_filter = {
            "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
            "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
            "480p": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
        }.get(
            video_quality,
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
        )
        cmd.extend(["-f", q_filter, "--merge-output-format", "mp4"])
    elif fmt == "webm":
        cmd.extend(["-f", "bestvideo+bestaudio/best", "--merge-output-format", "webm"])
    else:
        cmd.extend(["-f", "bestvideo+bestaudio/best"])

    cmd.extend(["--", url])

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
    state.job_procs[job_id] = proc

    lines = []
    pct_re = re.compile(
        r"\[download\]\s+(\d+(?:\.\d+)?)%(?:.*?\bat\s+([^\s]+))?(?:.*?\bETA\s+([^\s]+))?"
    )
    assert proc.stdout is not None
    while True:
        raw_line = await proc.stdout.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").strip()
        if line:
            lines.append(line)
            m = pct_re.search(line)
            if m:
                pct = float(m.group(1))
                speed = m.group(2)
                eta = m.group(3)
                extra = []
                if speed:
                    extra.append(speed)
                if eta:
                    extra.append(f"ETA {eta}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                mapped = 15 + int(pct * 0.45)
                state.update_job(
                    job_id,
                    progress=min(62, mapped),
                    message=f"yt-dlp đang tải: {pct:.1f}%{suffix}",
                )

    rc = await proc.wait()
    state.job_procs.pop(job_id, None)
    if rc != 0:
        tail = "\n".join(lines[-4:]) if lines else f"yt-dlp thoát mã {rc}"
        raise RuntimeError(tail)

    files = [p for p in tmp_dir.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        raise RuntimeError("yt-dlp không tạo ra file đầu ra")
    # Pick largest file
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return files[0]


def convert_image_pillow(src_path: Path, dest_path: Path, target_fmt: str, quality: float) -> None:
    q_int = max(50, min(100, int(round((quality or 0.92) * 100))))
    with Image.open(src_path) as im:
        if target_fmt == "jpg":
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                out_im = bg
            else:
                out_im = im.convert("RGB")
            out_im.save(dest_path, format="JPEG", quality=q_int, optimize=True)
        elif target_fmt == "webp":
            out_im = im.convert("RGBA") if im.mode in ("P", "LA") else im
            out_im.save(dest_path, format="WEBP", quality=q_int)
        else:
            out_im = im.convert("RGBA") if im.mode == "P" else im
            out_im.save(dest_path, format="PNG")


def extract_frames_zip_pillow(src_path: Path, dest_path: Path) -> int:
    count = 0
    with Image.open(src_path) as im:
        with zipfile.ZipFile(dest_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx, frame in enumerate(ImageSequence.Iterator(im), start=1):
                rgba = frame.convert("RGBA")
                buf_path = dest_path.parent / f".tmp_frame_{uuid.uuid4().hex}.png"
                try:
                    rgba.save(buf_path, format="PNG")
                    zf.write(buf_path, arcname=f"frame_{idx:04d}.png")
                    count += 1
                finally:
                    buf_path.unlink(missing_ok=True)
    if count == 0:
        raise RuntimeError("Không tìm thấy frame nào trong ảnh động")
    return count


async def process_job(state: CompanionState, job_id: str, payload: Dict[str, Any]) -> None:
    async with state.semaphore:
        job = state.jobs[job_id]
        if job["status"] == "cancelled":
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix="omnimedia_"))
        try:
            state.update_job(job_id, status="running", progress=10, message="Đang chuẩn bị tải...")
            url = payload["url"]
            referer = payload.get("referer") or payload.get("page_url") or ""
            target_format = (payload.get("target_format") or "original").lower().lstrip(".")
            if target_format == "jpeg":
                target_format = "jpg"
            source_kind = (payload.get("source_kind") or "unknown").lower()
            quality = float(payload.get("quality") or 0.92)
            video_quality = payload.get("video_quality") or "best"
            subdir = sanitize_subdir(payload.get("output_subdir") or "")
            dest_dir = state.output_root / subdir if subdir else state.output_root
            hint = sanitize_name(payload.get("filename_hint") or "", "")
            cookies = payload.get("cookies")
            cookie_header = payload.get("cookie_header") or ""
            pixiv_api_base = payload.get("pixiv_api_base") or ""
            cookies_file = write_netscape_cookies(cookies, tmp_dir / "cookies.txt") if cookies else None

            # Step 1: Acquire input file
            src_path: Optional[Path] = None
            parsed_ext = Path(urlparse(url).path).suffix.lower()
            should_try_direct = (
                not is_social_or_stream_url(url)
                and (parsed_ext in DIRECT_MEDIA_EXTS or source_kind in ("image", "gif"))
            )

            if PIXIV_ARTWORK_RE.match(url.strip()):
                src_path = await download_pixiv_artwork(
                    url,
                    target_format,
                    tmp_dir,
                    state,
                    job_id,
                    cookies=cookies,
                    cookie_header=cookie_header,
                    pixiv_api_base=pixiv_api_base,
                )
            elif should_try_direct:
                src_path = await download_direct(
                    url, referer, tmp_dir, state, job_id, cookies=cookies, cookie_header=cookie_header
                )

            if src_path is None:
                src_path = await download_with_ytdlp(
                    url, target_format, video_quality, tmp_dir, state, job_id, cookies_file=cookies_file
                )

            if not hint:
                hint = sanitize_name(src_path.stem, "media")
            src_ext = src_path.suffix.lower()

            # Step 2: Convert or move to final destination
            state.update_job(job_id, progress=70, message=f"Đang xử lý định dạng {target_format.upper()}...")

            if target_format == "original":
                out_ext = src_ext.lstrip(".") or "bin"
                dest_path = unique_dest_path(dest_dir, hint, out_ext)
                shutil.move(str(src_path), str(dest_path))

            elif target_format == "frames_zip":
                dest_path = unique_dest_path(dest_dir, f"{hint}_frames", "zip")
                if src_ext == ".zip":
                    shutil.move(str(src_path), str(dest_path))
                else:
                    await asyncio.to_thread(extract_frames_zip_pillow, src_path, dest_path)

            elif target_format in ("png", "jpg", "webp"):
                dest_path = unique_dest_path(dest_dir, hint, target_format)
                if src_ext in IMAGE_EXTS:
                    await asyncio.to_thread(convert_image_pillow, src_path, dest_path, target_format, quality)
                else:
                    # Capture frame from video (try at 1s, fallback to 0s for short clips)
                    try:
                        await run_ffmpeg(
                            state,
                            job_id,
                            ["-y", "-ss", "00:00:01", "-i", str(src_path), "-vframes", "1", str(dest_path)],
                        )
                    except Exception:
                        pass
                    if not dest_path.exists() or dest_path.stat().st_size == 0:
                        await run_ffmpeg(
                            state,
                            job_id,
                            ["-y", "-ss", "00:00:00", "-i", str(src_path), "-vframes", "1", str(dest_path)],
                        )

            elif target_format in ("mp4", "webm"):
                dest_path = unique_dest_path(dest_dir, hint, target_format)
                if src_ext == f".{target_format}" and source_kind != "gif":
                    shutil.move(str(src_path), str(dest_path))
                elif target_format == "mp4":
                    await run_ffmpeg(
                        state,
                        job_id,
                        [
                            "-y",
                            "-i",
                            str(src_path),
                            "-map",
                            "0:v:0",
                            "-map",
                            "0:a?",
                            "-vf",
                            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-movflags",
                            "+faststart",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "192k",
                            str(dest_path),
                        ],
                    )
                else:
                    await run_ffmpeg(
                        state,
                        job_id,
                        [
                            "-y",
                            "-i",
                            str(src_path),
                            "-map",
                            "0:v:0",
                            "-map",
                            "0:a?",
                            "-c:v",
                            "libvpx",
                            "-crf",
                            "24",
                            "-b:v",
                            "1M",
                            "-c:a",
                            "libvorbis",
                            str(dest_path),
                        ],
                    )

            elif target_format in ("mp3", "m4a", "wav", "flac"):
                dest_path = unique_dest_path(dest_dir, hint, target_format)
                codec_args = {
                    "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
                    "m4a": ["-c:a", "aac", "-b:a", "192k"],
                    "wav": ["-c:a", "pcm_s16le"],
                    "flac": ["-c:a", "flac"],
                }[target_format]
                await run_ffmpeg(
                    state,
                    job_id,
                    ["-y", "-i", str(src_path), "-vn", *codec_args, str(dest_path)],
                )

            elif target_format == "gif":
                dest_path = unique_dest_path(dest_dir, hint, "gif")
                vf = "fps=12,scale='min(480,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"
                await run_ffmpeg(
                    state,
                    job_id,
                    ["-y", "-t", "15", "-i", str(src_path), "-vf", vf, str(dest_path)],
                )

            else:
                raise RuntimeError(f"Định dạng đích chưa hỗ trợ: {target_format}")

            state.update_job(
                job_id,
                status="done",
                progress=100,
                message="Hoàn tất",
                output_path=str(dest_path),
                output_ext=dest_path.suffix.lstrip("."),
            )
        except Exception as exc:
            if state.jobs[job_id]["status"] != "cancelled":
                state.update_job(
                    job_id,
                    status="error",
                    error=str(exc),
                    message=f"Lỗi: {exc}",
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# -------------------- HTTP Handlers --------------------


async def handle_health(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    return web.json_response(
        {
            "ok": True,
            "ffmpeg": bool(state.ffmpeg_path),
            "ffmpeg_path": state.ffmpeg_path or "",
            "ytdlp": bool(state.ytdlp_version),
            "ytdlp_version": state.ytdlp_version or "",
            "deno": bool(state.deno_path),
            "deno_path": state.deno_path or "",
            "output_dir": str(state.output_root),
        }
    )


async def handle_probe(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not is_valid_http_url(url):
        return web.json_response({"ok": False, "error": "URL không hợp lệ"}, status=400)
    if not state.ytdlp_version:
        return web.json_response({"ok": False, "error": "yt-dlp chưa sẵn sàng"}, status=500)

    kwargs: dict[str, Any] = {}
    if SUBPROCESS_FLAGS:
        kwargs["creationflags"] = SUBPROCESS_FLAGS
    proc = await asyncio.create_subprocess_exec(
        get_python_exe(False),
        "-m",
        "yt_dlp",
        "--dump-single-json",
        "--no-playlist",
        "--skip-download",
        "--",
        url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    assign_pid_to_job(proc.pid)
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        return web.json_response(
            {"ok": False, "error": stderr.decode("utf-8", errors="replace").strip()},
            status=400,
        )
    import json

    info = json.loads(stdout.decode("utf-8", errors="replace"))
    return web.json_response(
        {
            "ok": True,
            "title": info.get("title", ""),
            "duration": info.get("duration"),
            "ext": info.get("ext"),
            "thumbnail": info.get("thumbnail"),
        }
    )


async def handle_create_job(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON không hợp lệ"}, status=400)

    url = (payload.get("url") or "").strip()
    if not is_valid_http_url(url):
        return web.json_response(
            {"ok": False, "error": "Chỉ chấp nhận URL http:// hoặc https://"}, status=400
        )

    job_id = uuid.uuid4().hex[:12]
    state.jobs[job_id] = {
        "job_id": job_id,
        "url": url,
        "status": "queued",
        "progress": 5,
        "message": "Đang xếp hàng...",
        "output_path": "",
        "output_ext": "",
        "error": "",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    asyncio.create_task(process_job(state, job_id, payload))
    return web.json_response({"ok": True, "job_id": job_id})


async def handle_list_jobs(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    items = sorted(state.jobs.values(), key=lambda j: j["created_at"], reverse=True)[:50]
    return web.json_response({"ok": True, "jobs": items})


async def handle_get_job(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    job_id = request.match_info["job_id"]
    job = state.jobs.get(job_id)
    if not job:
        return web.json_response({"ok": False, "error": "Không tìm thấy job"}, status=404)
    return web.json_response({"ok": True, **job})


async def handle_cancel_job(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    job_id = request.match_info["job_id"]
    job = state.jobs.get(job_id)
    if not job:
        return web.json_response({"ok": False, "error": "Không tìm thấy job"}, status=404)
    state.update_job(job_id, status="cancelled", message="Đã hủy")
    proc = state.job_procs.get(job_id)
    if proc and proc.returncode is None:
        proc.terminate()
    return web.json_response({"ok": True})


async def handle_open_file(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON không hợp lệ"}, status=400)

    raw_path = body.get("path") or ""
    if not raw_path:
        return web.json_response({"ok": False, "error": "Thiếu đường dẫn file"}, status=400)

    try:
        resolved = Path(raw_path).resolve()
        is_inside = resolved.is_relative_to(state.output_root)
    except Exception:
        return web.json_response({"ok": False, "error": "Đường dẫn không hợp lệ"}, status=403)

    if not is_inside:
        return web.json_response(
            {"ok": False, "error": "Từ chối mở file ngoài thư mục OmniMediaSaver"},
            status=403,
        )
    if not resolved.exists():
        return web.json_response({"ok": False, "error": "File không tồn tại"}, status=404)

    if sys.platform == "win32":
        subprocess.Popen(["explorer", f"/select,{resolved}"])
    return web.json_response({"ok": True})


async def handle_open_output_dir(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    state.output_root.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", str(state.output_root)])
    return web.json_response({"ok": True, "output_dir": str(state.output_root)})


async def handle_set_output_dir(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "JSON không hợp lệ"}, status=400)
    raw_dir = body.get("output_dir") or ""
    try:
        resolved = validate_and_set_output_dir(state, raw_dir)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"Không thể tạo thư mục: {exc}"}, status=400)
    return web.json_response({"ok": True, "output_dir": str(resolved)})


async def handle_pick_folder(request: web.Request) -> web.Response:
    state: CompanionState = request.app["state"]
    picker_code = (
        "import sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "init_dir = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "picked = filedialog.askdirectory(initialdir=init_dir, title='Chọn thư mục lưu OmniMedia Saver')\n"
        "print(picked or '')\n"
        "root.destroy()\n"
    )
    kwargs: dict[str, Any] = {}
    if SUBPROCESS_FLAGS:
        kwargs["creationflags"] = SUBPROCESS_FLAGS
    proc = await asyncio.create_subprocess_exec(
        get_python_exe(False),
        "-c",
        picker_code,
        str(state.output_root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    assign_pid_to_job(proc.pid)
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip()
        return web.json_response(
            {"ok": False, "error": err or "Không thể mở hộp thoại chọn thư mục"}, status=500
        )
    picked = stdout.decode("utf-8", errors="replace").strip()
    if not picked:
        return web.json_response(
            {"ok": True, "cancelled": True, "output_dir": str(state.output_root)}
        )
    try:
        resolved = validate_and_set_output_dir(state, picked)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response(
        {"ok": True, "cancelled": False, "output_dir": str(resolved)}
    )


def create_app(
    output_root: Path,
    persist_config: bool = False,
    semaphore: Optional[asyncio.Semaphore] = None,
) -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    app["state"] = CompanionState(output_root, persist_config=persist_config, semaphore=semaphore)
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/probe", handle_probe)
    app.router.add_post("/api/jobs", handle_create_job)
    app.router.add_get("/api/jobs", handle_list_jobs)
    app.router.add_get("/api/jobs/{job_id}", handle_get_job)
    app.router.add_post("/api/jobs/{job_id}/cancel", handle_cancel_job)
    app.router.add_post("/api/open-file", handle_open_file)
    app.router.add_post("/api/open-output-dir", handle_open_output_dir)
    app.router.add_post("/api/set-output-dir", handle_set_output_dir)
    app.router.add_post("/api/pick-folder", handle_pick_folder)
    return app


def main():
    parser = argparse.ArgumentParser(description="OmniMedia Saver Local Companion Server")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("OMNIMEDIA_PORT", "17892")),
    )
    parser.add_argument(
        "--output-dir",
        default=None,
    )
    args = parser.parse_args()

    env_dir = os.environ.get("OMNIMEDIA_OUTPUT_DIR")
    if args.output_dir:
        output_root = Path(args.output_dir)
        persist = False
    elif env_dir:
        output_root = Path(env_dir)
        persist = False
    else:
        output_root = load_saved_output_dir() or (Path.home() / "Downloads" / "OmniMediaSaver")
        persist = True

    app = create_app(output_root, persist_config=persist)
    st: CompanionState = app["state"]
    print(f"OmniMedia Companion running at http://127.0.0.1:{args.port}")
    print(f"Output folder: {st.output_root}")
    print(f"FFmpeg: {st.ffmpeg_path or 'NOT FOUND'}")
    print(f"yt-dlp: {st.ytdlp_version or 'NOT FOUND'}")
    print(f"Deno: {st.deno_path or 'NOT FOUND'}")
    web.run_app(app, host="127.0.0.1", port=args.port, print=None)


if __name__ == "__main__":
    main()
