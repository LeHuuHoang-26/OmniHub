"""Async export/download coordinator for LnkScan (Video, Image album, Markdown, Full PNG, Sliced PNG)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from core.paths import build_internal_cmd, find_deno, find_ffmpeg
from core.resource_manager import resource_manager
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job
from modules.facebook.downloader import fb_manager
from modules.facebook.preview import fb_preview_service
from modules.facebook.url_utils import is_facebook_url
from .article_extractor import build_reader_html, extract_article_from_html
from .config import LnkScanConfig, get_domain_rule, load_lnkscan_config
from .media_utils import build_httpx_cookies, process_image_bytes
from .renderer import capture_fullpage_png, slice_png_smart
from .scanner import _BROWSER_HEADERS, lnkscan_service

_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _safe_filename(name: str, fallback: str = "lnkscan_item", max_len: int = 80) -> str:
    cleaned = _SAFE_NAME_RE.sub(" ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len].strip()


@dataclass
class LnkScanTask:
    id: str
    url: str
    target: str  # video | images | article
    title: str
    status: str = "queued"  # queued | running | completed | failed
    progress: int = 0
    detail: str = "Đang chờ..."
    output_path: str = ""
    files: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))


class LnkScanExportManager:
    def __init__(self) -> None:
        self._tasks: list[LnkScanTask] = []
        self._running_jobs: dict[str, asyncio.Task[None]] = {}
        self._active_procs: set[subprocess.Popen[Any]] = set()

    def list_tasks(self) -> list[dict[str, Any]]:
        return [asdict(t) for t in reversed(self._tasks[-60:])]

    def clear_finished(self) -> int:
        before = len(self._tasks)
        self._tasks = [t for t in self._tasks if t.status in ("queued", "running")]
        return before - len(self._tasks)

    async def stop_all(self) -> None:
        for job in list(self._running_jobs.values()):
            job.cancel()
        for proc in list(self._active_procs):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        self._running_jobs.clear()

    def enqueue_export(
        self,
        *,
        token: str = "",
        url: str = "",
        target: str = "article",
        formats: list[str] | None = None,
        quality: str | None = None,
        image_quality: str | None = None,
        image_format: str | None = None,
        render_mode: str | None = None,
        download_assets: bool | None = None,
        chapter_count: int = 1,
        photo_indices: list[int] | None = None,
    ) -> dict[str, Any]:
        cfg = load_lnkscan_config()
        entry = lnkscan_service.get_token(token) if token else None
        resolved_url = str((entry or {}).get("url") or url or "").strip()
        if not resolved_url or urlparse(resolved_url).scheme not in ("http", "https"):
            raise ValueError("Thiếu đường dẫn hoặc phiên quét đã hết hạn.")

        clean_target = target if target in ("video", "images", "article") else "article"
        art = (entry or {}).get("article") or {}
        title = str(art.get("title") or Path(urlparse(resolved_url).path).name or resolved_url)[:120]

        # Facebook video downloads reuse proven fb_manager or video downloader
        task_id = uuid.uuid4().hex[:10]
        task = LnkScanTask(id=task_id, url=resolved_url, target=clean_target, title=title)
        self._tasks.append(task)

        job = asyncio.create_task(
            self._run_task(
                task,
                cfg=cfg,
                entry=entry,
                formats=formats or ["md"],
                quality=quality or cfg.quality,
                image_quality=image_quality or cfg.image_quality,
                image_format=image_format or cfg.image_format,
                render_mode=render_mode or cfg.render_mode,
                download_assets=cfg.md_download_assets if download_assets is None else bool(download_assets),
                chapter_count=max(1, min(30, int(chapter_count or 1))),
                photo_indices=photo_indices,
            ),
            name=f"lnkscan-export-{task_id}",
        )
        self._running_jobs[task_id] = job
        job.add_done_callback(lambda _t: self._running_jobs.pop(task_id, None))
        return {"task": asdict(task)}

    async def _run_task(
        self,
        task: LnkScanTask,
        *,
        cfg: LnkScanConfig,
        entry: dict[str, Any] | None,
        formats: list[str],
        quality: str,
        image_quality: str,
        image_format: str,
        render_mode: str,
        download_assets: bool,
        chapter_count: int,
        photo_indices: list[int] | None = None,
    ) -> None:
        task.status = "running"
        task.progress = 10
        out_dir = Path(cfg.download_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            if task.target == "video":
                await self._export_video(task, cfg=cfg, entry=entry, out_dir=out_dir, quality=quality)
            elif task.target == "images":
                await self._export_images(
                    task,
                    cfg=cfg,
                    entry=entry,
                    out_dir=out_dir,
                    photo_indices=photo_indices,
                    image_quality=image_quality,
                    image_format=image_format,
                )
            else:
                await self._export_article(
                    task,
                    cfg=cfg,
                    entry=entry,
                    out_dir=out_dir,
                    formats=formats,
                    render_mode=render_mode,
                    download_assets=download_assets,
                    chapter_count=chapter_count,
                )
            task.status = "completed"
            task.progress = 100
        except Exception as exc:
            task.status = "failed"
            task.detail = str(exc)

    async def _export_video(
        self,
        task: LnkScanTask,
        *,
        cfg: LnkScanConfig,
        entry: dict[str, Any] | None,
        out_dir: Path,
        quality: str,
    ) -> None:
        video_url = str((entry or {}).get("video_download_url") or task.url)
        task.detail = "Đang tải video..."
        async with resource_manager.download_sem:
            if is_facebook_url(video_url):
                res = fb_manager.enqueue_text(video_url, quality=quality)
                fb_items = res.get("tasks") or []
                task.detail = f"Đã chuyển sang tải Facebook ({quality})"
                task.output_path = str(out_dir)
                if fb_items:
                    # Wait briefly until file path is known if quick
                    task.detail = f"Đã đưa vào tải video ({fb_items[0].get('id', '')})"
                return

            fmt_map = {
                "best": "bv*+ba/b",
                "1080p": "bv*[height<=1080]+ba/b[height<=1080]/b",
                "720p": "bv*[height<=720]+ba/b[height<=720]/b",
                "audio": "ba/b",
            }
            fmt = fmt_map.get(quality, "bv*+ba/b")
            safe_base = _safe_filename(task.title, "video")
            out_tmpl = str(out_dir / f"{safe_base}.%(ext)s")
            cmd = [
                *build_internal_cmd("ytdlp"),
                "--no-playlist",
                "-f",
                fmt,
                "-o",
                out_tmpl,
            ]
            ff = find_ffmpeg()
            if ff:
                cmd.extend(["--ffmpeg-location", ff])
            deno = find_deno()
            if deno:
                cmd.extend(["--js-runtimes", f"deno:{deno}"])
            if quality == "audio":
                cmd.extend(["-x", "--audio-format", "mp3"])
            else:
                cmd.extend(["--merge-output-format", "mp4"])
            if cfg.cookies_file and Path(cfg.cookies_file).is_file():
                cmd.extend(["--cookies", cfg.cookies_file])
            cmd.append(video_url)

            def _run_yt() -> str:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    creationflags=SUBPROCESS_FLAGS,
                )
                assign_pid_to_job(proc.pid)
                self._active_procs.add(proc)
                try:
                    out, _ = proc.communicate(timeout=600)
                    if proc.returncode != 0:
                        raise RuntimeError((out or "yt-dlp thất bại").splitlines()[-1])
                    return out
                finally:
                    self._active_procs.discard(proc)

            await asyncio.to_thread(_run_yt)
            matches = sorted(out_dir.glob(f"{safe_base}.*"), key=lambda p: p.stat().st_mtime, reverse=True)
            task.output_path = str(matches[0]) if matches else str(out_dir)
            if matches:
                task.files = [str(matches[0])]
            task.detail = f"Đã tải xong video ({quality})"

    async def _export_images(
        self,
        task: LnkScanTask,
        *,
        cfg: LnkScanConfig,
        entry: dict[str, Any] | None,
        out_dir: Path,
        photo_indices: list[int] | None = None,
        image_quality: str = "original",
        image_format: str = "original",
    ) -> None:
        safe_base = _safe_filename(task.title, "images")
        album_dir = out_dir / f"{safe_base}_images"
        album_dir.mkdir(parents=True, exist_ok=True)
        task.detail = "Đang tải bộ ảnh..."
        saved: list[str] = []
        wanted_idx = set(int(i) for i in photo_indices) if photo_indices is not None else None
        eff_iq = image_quality or cfg.image_quality or "original"
        eff_ifmt = image_format or cfg.image_format or "original"

        async with resource_manager.download_sem:
            fb_tok = str((entry or {}).get("fb_token") or "")
            if fb_tok:
                fb_entry = fb_preview_service.get_token_entry(fb_tok)
                urls = list((fb_entry or {}).get("photo_urls") or [])
                if not urls and fb_entry and fb_entry.get("thumb_url"):
                    urls = [str(fb_entry["thumb_url"])]
                for i in range(len(urls)):
                    if wanted_idx is not None and i not in wanted_idx:
                        continue
                    kind = "photo" if (fb_entry and fb_entry.get("photo_urls")) else "thumb"
                    res = await fb_preview_service.get_cached_image_path(fb_tok, kind, idx=i)
                    if res:
                        src_p, mime = res
                        raw_bytes = Path(src_p).read_bytes()
                        out_bytes, ext = await asyncio.to_thread(
                            process_image_bytes,
                            raw_bytes,
                            image_quality=eff_iq,
                            image_format=eff_ifmt,
                            content_type=mime,
                        )
                        dst = album_dir / f"{len(saved) + 1:02d}{ext}"
                        dst.write_bytes(out_bytes)
                        saved.append(str(dst))
            else:
                photo_urls = list((entry or {}).get("photo_urls") or [])
                fallbacks = list((entry or {}).get("photo_fallbacks") or [])
                photo_names = list((entry or {}).get("photo_names") or [])
                selected: list[tuple[int, int, str, str, str]] = []
                for idx0, pu in enumerate(photo_urls):
                    if wanted_idx is not None and idx0 not in wanted_idx:
                        continue
                    fb = str(fallbacks[idx0]) if idx0 < len(fallbacks) else pu
                    nm = str(photo_names[idx0]) if idx0 < len(photo_names) else ""
                    selected.append((len(selected) + 1, idx0, pu, fb, nm))

                total_n = len(selected)
                cookies = build_httpx_cookies(cfg.cookies_file, (entry or {}).get("session_cookies"))
                pikpak_ctx = (entry or {}).get("pikpak_ctx") or {}
                has_resolver = bool(
                    isinstance(pikpak_ctx, dict)
                    and pikpak_ctx.get("share_id")
                    and (pikpak_ctx.get("headers") or {}).get("Authorization")
                )

                sem = asyncio.Semaphore(4)
                done_count = 0
                written_slots: dict[int, str] = {}

                async def _dl_one(cli: httpx.AsyncClient, slot: int, idx0: int, pu: str, fb: str, orig_name: str) -> None:
                    nonlocal done_count
                    async with sem:
                        entry_tok = str((entry or {}).get("_token") or "")
                        cached = lnkscan_service.get_cached_raw_photo(entry_tok, idx0) if entry_tok else None
                        if cached is not None:
                            raw_bytes, raw_ctype = cached
                            out_bytes, ext = await asyncio.to_thread(
                                process_image_bytes,
                                raw_bytes,
                                image_quality=eff_iq,
                                image_format=eff_ifmt,
                                content_type=raw_ctype,
                                filename=orig_name,
                            )
                            stem = _safe_filename(Path(orig_name).stem, "", max_len=60) if orig_name else ""
                            fname = f"{slot:03d}_{stem}{ext}" if stem else f"{slot:03d}{ext}"
                            dst = album_dir / fname
                            dst.write_bytes(out_bytes)
                            written_slots[slot] = str(dst)
                        else:
                            raw_cands = [pu, fb]
                            if entry is not None:
                                res_u, res_fb = await lnkscan_service.resolve_photo_url(entry, idx0, prefer_full=True)
                                raw_cands = [res_u, res_fb, pu, fb]
                            cands: list[str] = []
                            for c in raw_cands:
                                if c and c not in cands:
                                    cands.append(c)

                            for cand_u in cands:
                                try:
                                    parsed_c = urlparse(cand_u)
                                    is_pikpak_dl = "mypikpak.com" in (parsed_c.hostname or "").lower() and "/download" in parsed_c.path
                                    if is_pikpak_dl:
                                        dl_cli = await lnkscan_service._get_client()
                                        resp = await dl_cli.get(cand_u, headers={"User-Agent": _BROWSER_HEADERS["User-Agent"]}, timeout=45.0)
                                    else:
                                        resp = await cli.get(cand_u, headers={"Referer": task.url}, timeout=45.0)
                                    if resp.status_code < 400 and resp.content:
                                        out_bytes, ext = await asyncio.to_thread(
                                            process_image_bytes,
                                            resp.content,
                                            image_quality=eff_iq,
                                            image_format=eff_ifmt,
                                            content_type=resp.headers.get("content-type", ""),
                                            filename=orig_name,
                                        )
                                        stem = _safe_filename(Path(orig_name).stem, "", max_len=60) if orig_name else ""
                                        fname = f"{slot:03d}_{stem}{ext}" if stem else f"{slot:03d}{ext}"
                                        dst = album_dir / fname
                                        dst.write_bytes(out_bytes)
                                        written_slots[slot] = str(dst)
                                        break
                                except Exception:
                                    continue
                        done_count += 1
                        if total_n > 0:
                            task.progress = min(98, 10 + int(88 * done_count / total_n))
                            label = "Đang tải ảnh gốc" if has_resolver else "Đang tải ảnh"
                            task.detail = f"{label} {done_count}/{total_n}..."

                async with httpx.AsyncClient(follow_redirects=True, headers=_BROWSER_HEADERS, cookies=cookies, timeout=45.0) as cli:
                    await asyncio.gather(*(_dl_one(cli, sl, idx0, u, f, nm) for sl, idx0, u, f, nm in selected))
                saved = [written_slots[k] for k in sorted(written_slots)]

        if not saved:
            raise RuntimeError("Không tải được ảnh nào từ liên kết này.")
        task.files = saved
        task.output_path = str(album_dir)
        task.detail = f"Đã tải {len(saved)} ảnh vào {album_dir.name}"

    async def _export_article(
        self,
        task: LnkScanTask,
        *,
        cfg: LnkScanConfig,
        entry: dict[str, Any] | None,
        out_dir: Path,
        formats: list[str],
        render_mode: str,
        download_assets: bool,
        chapter_count: int,
    ) -> None:
        wanted = {f for f in formats if f in ("md", "full_png", "sliced_png")} or {"md"}
        art = dict((entry or {}).get("article") or {})
        if not art:
            # Scan fresh if token wasn't kept
            scanned = await lnkscan_service.scan_single(task.url)
            tok = str(scanned.get("token") or "")
            fresh_entry = lnkscan_service.get_token(tok) if tok else None
            art = dict((fresh_entry or {}).get("article") or {})
        if not art:
            raise RuntimeError("Liên kết này không có nội dung bài viết để xuất.")

        safe_base = _safe_filename(str(art.get("title") or task.title), "article")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        work_dir = out_dir / f"{safe_base}_{stamp}"
        work_dir.mkdir(parents=True, exist_ok=True)

        # Multi-chapter accumulation for webnovels (preserving user visual region or domain rule)
        domain_rule = get_domain_rule(task.url) or {}
        eff_selectors = list((entry or {}).get("custom_selectors") or domain_rule.get("selectors") or [])
        eff_start = str((entry or {}).get("start_selector") or domain_rule.get("start_selector") or "")
        eff_end = str((entry or {}).get("end_selector") or domain_rule.get("end_selector") or "")
        eff_crop = (entry or {}).get("crop_box") or domain_rule.get("crop_box")

        chapters_md: list[str] = [str(art.get("markdown") or "")]
        chapters_body_html: list[str] = [str(art.get("body_html") or "")]
        next_u = str(art.get("next_chapter_url") or "")
        all_photo_urls: list[str] = list(art.get("photo_urls") or [])

        if chapter_count > 1 and next_u:
            visited = {task.url}
            async with httpx.AsyncClient(follow_redirects=True, headers=_BROWSER_HEADERS, timeout=20.0) as cli:
                for ch_idx in range(2, chapter_count + 1):
                    if not next_u or next_u in visited:
                        break
                    visited.add(next_u)
                    task.detail = f"Đang quét chương {ch_idx}/{chapter_count}..."
                    task.progress = min(45, 10 + int(35 * ch_idx / chapter_count))
                    try:
                        resp = await cli.get(next_u)
                        if resp.status_code >= 400:
                            break
                        ch_art = extract_article_from_html(
                            resp.text,
                            str(resp.url),
                            custom_selectors=eff_selectors,
                            start_selector=eff_start,
                            end_selector=eff_end,
                        )
                        chapters_md.append(f"\n---\n\n# {ch_art['title']}\n\n{ch_art['body_markdown']}\n")
                        chapters_body_html.append(f"<hr /><h2>{ch_art['title']}</h2>" + str(ch_art.get("body_html") or ""))
                        for pu in ch_art.get("photo_urls") or []:
                            if pu not in all_photo_urls:
                                all_photo_urls.append(pu)
                        next_u = str(ch_art.get("next_chapter_url") or "")
                        await asyncio.sleep(0.7)
                    except Exception:
                        break

        merged_md = "\n".join(chapters_md).strip() + "\n"
        merged_reader_html = build_reader_html(
            str(art.get("title") or task.title),
            body_html="".join(chapters_body_html),
            url=task.url,
            author=str(art.get("author") or ""),
            published_at=str(art.get("published_at") or ""),
            site_name=str(art.get("site_name") or ""),
            description=str(art.get("description") or ""),
        )

        # Optionally download images into assets/ and rewrite Markdown URLs locally
        if "md" in wanted and download_assets and all_photo_urls:
            task.detail = "Đang tải ảnh đính kèm cho Markdown..."
            assets_dir = work_dir / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            async with httpx.AsyncClient(follow_redirects=True, headers=_BROWSER_HEADERS, timeout=18.0) as cli:
                for idx, pu in enumerate(all_photo_urls[:60], start=1):
                    if pu.startswith("/api/"):
                        continue
                    try:
                        r_img = await cli.get(pu, headers={"Referer": task.url})
                        if r_img.status_code >= 400 or not r_img.content:
                            continue
                        ctype = r_img.headers.get("content-type", "").lower()
                        ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
                        h_tag = hashlib.sha1(pu.encode("utf-8")).hexdigest()[:8]
                        fname = f"img_{idx:02d}_{h_tag}{ext}"
                        (assets_dir / fname).write_bytes(r_img.content)
                        merged_md = merged_md.replace(pu, f"./assets/{fname}")
                    except Exception:
                        continue

        created_files: list[str] = []
        if "md" in wanted:
            md_path = work_dir / f"{safe_base}.md"
            md_path.write_text(merged_md, encoding="utf-8")
            created_files.append(str(md_path))
            task.progress = max(task.progress, 55)

        if "full_png" in wanted or "sliced_png" in wanted:
            task.detail = "Đang chụp ảnh toàn bài bằng Edge/Chrome headless..."
            if render_mode == "original" and len(chapters_md) == 1 and urlparse(task.url).scheme in ("http", "https") and not is_facebook_url(task.url):
                full_png_bytes = await capture_fullpage_png(
                    task.url,
                    is_html=False,
                    viewport_width=cfg.viewport_width,
                    hide_sticky=True,
                    crop_box=eff_crop if isinstance(eff_crop, dict) else None,
                    use_auth_profile=cfg.use_auth_profile,
                    auth_browser=cfg.auth_browser,
                )
            else:
                full_png_bytes = await capture_fullpage_png(
                    merged_reader_html,
                    is_html=True,
                    viewport_width=cfg.viewport_width,
                    hide_sticky=False,
                )
            task.progress = 85

            if "full_png" in wanted:
                full_path = work_dir / f"{safe_base}_full.png"
                full_path.write_bytes(full_png_bytes)
                created_files.append(str(full_path))

            if "sliced_png" in wanted:
                task.detail = "Đang cắt chuỗi ảnh theo khoảng trắng..."
                pages = await asyncio.to_thread(slice_png_smart, full_png_bytes, target_height=cfg.slice_height)
                pages_dir = work_dir / "pages"
                pages_dir.mkdir(parents=True, exist_ok=True)
                for p_idx, p_bytes in enumerate(pages, start=1):
                    p_file = pages_dir / f"{p_idx:02d}.png"
                    p_file.write_bytes(p_bytes)
                    created_files.append(str(p_file))

        task.files = created_files
        task.output_path = str(work_dir)
        summary_parts = []
        if "md" in wanted:
            summary_parts.append("Markdown")
        if "full_png" in wanted:
            summary_parts.append("Ảnh Full")
        if "sliced_png" in wanted:
            summary_parts.append("Chuỗi ảnh")
        if len(chapters_md) > 1:
            summary_parts.append(f"{len(chapters_md)} chương")
        task.detail = f"Đã xuất ({', '.join(summary_parts)}) vào {work_dir.name}"


lnkscan_manager = LnkScanExportManager()
