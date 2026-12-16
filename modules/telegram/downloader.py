"""Queued Telegram video/photo download manager governed by OmniHub ResourceManager."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, AsyncGenerator, Literal

import aiofiles

from core.resource_manager import resource_manager
from .config import load_config
from .link_parser import sanitize_filename
from .telegram_service import TelegramService
from .video_converter import (
    classify_compatibility,
    convert_to_h264_mp4,
    is_ffmpeg_available,
    probe_video,
)

CHUNK_SIZE = 512 * 1024

DownloadStatus = Literal[
    "queued",
    "downloading",
    "converting",
    "completed",
    "skipped",
    "cancelled",
    "failed",
]


@dataclass
class DownloadItem:
    id: str
    chat_id: int
    chat_title: str
    msg_id: int
    filename: str
    file_path: str
    total_bytes: int
    media_type: str = "video"
    downloaded_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: float | None = None
    status: DownloadStatus = "queued"
    error: str | None = None
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    convert_progress: float | None = None
    note: str | None = None
    force: bool = False
    local_source_path: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("force", None)
        data.pop("local_source_path", None)
        pct = 0.0
        if self.status == "converting" and self.convert_progress is not None:
            pct = min(100.0, max(0.0, round(self.convert_progress, 2)))
        elif self.total_bytes > 0:
            pct = min(100.0, round((self.downloaded_bytes / self.total_bytes) * 100.0, 2))
        elif self.status in ("completed", "skipped"):
            pct = 100.0
        data["progress"] = pct
        return data


class DownloadManager:
    def __init__(self, telegram_service: TelegramService) -> None:
        self.tg = telegram_service
        self.items: dict[str, DownloadItem] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._wake_event = asyncio.Event()
        self._coordinator_task: asyncio.Task[None] | None = None
        self._stopping = False

    def active_job_count(self) -> int:
        return sum(1 for it in self.items.values() if it.status in ("queued", "downloading", "converting"))

    def has_active_jobs(self) -> bool:
        return self.active_job_count() > 0

    def has_subscribers(self) -> bool:
        return bool(self._subscribers)

    async def start(self) -> None:
        self._stopping = False
        if self._coordinator_task is None or self._coordinator_task.done():
            self._coordinator_task = asyncio.create_task(self._coordinator_loop())

    async def stop(self) -> None:
        self._stopping = True
        self._wake_event.set()
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        if self._coordinator_task:
            self._coordinator_task.cancel()
            await asyncio.gather(self._coordinator_task, return_exceptions=True)
            self._coordinator_task = None

    def notify_settings_changed(self) -> None:
        self._wake_event.set()

    @staticmethod
    def _compute_destination(chat_title: str, filename: str, media_type: str = "video") -> tuple[Path, Path]:
        cfg = load_config()
        base_dir = Path(cfg.download_dir)
        dest_dir = (base_dir / sanitize_filename(chat_title, max_len=60)) if cfg.organize_by_chat else base_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix or (".jpg" if media_type == "photo" else ".mp4")
        if media_type == "video" and cfg.ensure_h264_mp4 and is_ffmpeg_available():
            suffix = ".mp4"
        safe_filename = sanitize_filename(Path(filename).stem, max_len=110) + suffix
        final_path = dest_dir / safe_filename
        return dest_dir, final_path

    def list_items(self) -> list[dict[str, Any]]:
        return [item.to_public_dict() for item in self.items.values()]

    def enqueue(self, videos: list[dict[str, Any]], force: bool = False) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        active_keys = {
            (it.chat_id, it.msg_id)
            for it in self.items.values()
            if it.status in ("queued", "downloading", "converting")
        }

        for v in videos:
            chat_id = int(v["chat_id"])
            msg_id = int(v["msg_id"])
            if (chat_id, msg_id) in active_keys:
                continue

            chat_title = str(v.get("chat_title") or f"Chat {chat_id}")
            media_type = str(v.get("media_type") or "video")
            default_name = f"[{msg_id}] photo.jpg" if media_type == "photo" else f"[{msg_id}] video.mp4"
            filename = str(v.get("suggested_filename") or default_name)
            total_bytes = int(v.get("size") or 0)

            _, final_path = self._compute_destination(chat_title, filename, media_type)
            item_id = uuid.uuid4().hex[:12]
            item = DownloadItem(
                id=item_id,
                chat_id=chat_id,
                chat_title=chat_title,
                msg_id=msg_id,
                filename=final_path.name,
                file_path=str(final_path),
                total_bytes=total_bytes,
                media_type=media_type,
                status="queued",
                created_at=time.time(),
                force=force,
            )
            self.items[item_id] = item
            active_keys.add((chat_id, msg_id))
            added.append(item.to_public_dict())

        if added:
            self._broadcast("snapshot", {"items": self.list_items()})
            self._wake_event.set()
        return added

    async def cancel(self, item_id: str) -> dict[str, Any] | None:
        item = self.items.get(item_id)
        if not item:
            return None

        if item.status == "queued":
            item.status = "cancelled"
            item.speed_bps = 0.0
            item.eta_seconds = None
            item.finished_at = time.time()
            self._broadcast("update", {"item": item.to_public_dict()})
            return item.to_public_dict()

        task = self._tasks.get(item_id)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        return item.to_public_dict()

    def retry(self, item_id: str) -> dict[str, Any] | None:
        item = self.items.get(item_id)
        if not item:
            return None
        if item.status in ("queued", "downloading", "converting"):
            return item.to_public_dict()

        if not item.local_source_path:
            _, final_path = self._compute_destination(item.chat_title, item.filename, item.media_type)
            item.file_path = str(final_path)
            item.filename = final_path.name
        item.status = "queued"
        item.error = None
        item.note = None
        item.convert_progress = None
        item.speed_bps = 0.0
        item.eta_seconds = None
        item.finished_at = None
        self._broadcast("update", {"item": item.to_public_dict()})
        self._wake_event.set()
        return item.to_public_dict()

    async def enqueue_local_fixes(self) -> dict[str, Any]:
        if not is_ffmpeg_available():
            raise RuntimeError("Không tìm thấy FFmpeg trên máy.")

        cfg = load_config()
        root_dir = Path(cfg.download_dir)
        if not root_dir.exists():
            return {"scanned": 0, "queued": 0, "items": []}

        video_exts = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv"}
        active_paths = {
            str(Path(it.file_path).resolve())
            for it in self.items.values()
            if it.status in ("queued", "downloading", "converting")
        }

        scanned = 0
        added: list[dict[str, Any]] = []
        for path in sorted(root_dir.rglob("*")):
            if not path.is_file():
                continue
            name_lower = path.name.lower()
            if name_lower.endswith(".part") or ".converting." in name_lower:
                continue
            if path.suffix.lower() not in video_exts:
                continue

            scanned += 1
            target_mp4 = path.with_suffix(".mp4")
            if str(target_mp4.resolve()) in active_paths or str(path.resolve()) in active_paths:
                continue

            probe = await probe_video(path)
            if classify_compatibility(path, probe) == "compatible":
                continue

            item_id = uuid.uuid4().hex[:12]
            size = path.stat().st_size
            item = DownloadItem(
                id=item_id,
                chat_id=0,
                chat_title=path.parent.name or "Thư mục lưu",
                msg_id=0,
                filename=target_mp4.name,
                file_path=str(target_mp4),
                total_bytes=size,
                downloaded_bytes=size,
                media_type="video",
                status="queued",
                note="Chờ sửa codec → MP4 (H.264)",
                created_at=time.time(),
                local_source_path=str(path),
            )
            self.items[item_id] = item
            active_paths.add(str(target_mp4.resolve()))
            added.append(item.to_public_dict())

        if added:
            self._broadcast("snapshot", {"items": self.list_items()})
            self._wake_event.set()

        return {"scanned": scanned, "queued": len(added), "items": added}

    async def remove(self, item_id: str) -> bool:
        item = self.items.get(item_id)
        if not item:
            return False

        task = self._tasks.get(item_id)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        part_path = Path(item.file_path + ".part")
        if part_path.exists():
            try:
                part_path.unlink()
            except OSError:
                pass

        self.items.pop(item_id, None)
        self._broadcast("snapshot", {"items": self.list_items()})
        return True

    def clear_finished(self) -> int:
        to_remove = [
            item_id
            for item_id, it in self.items.items()
            if it.status in ("completed", "skipped", "cancelled", "failed")
        ]
        for item_id in to_remove:
            self.items.pop(item_id, None)
        if to_remove:
            self._broadcast("snapshot", {"items": self.list_items()})
        return len(to_remove)

    async def _coordinator_loop(self) -> None:
        while not self._stopping:
            cfg = load_config()
            max_conc = max(1, min(5, cfg.max_concurrent))

            for tid, task in list(self._tasks.items()):
                if task.done():
                    self._tasks.pop(tid, None)

            active_count = len(self._tasks)
            if active_count < max_conc:
                for item_id, item in self.items.items():
                    if item.status == "queued" and item_id not in self._tasks:
                        item.status = "downloading"
                        item.started_at = time.time()
                        item.error = None
                        self._tasks[item_id] = asyncio.create_task(self._run_download(item))
                        active_count += 1
                        if active_count >= max_conc:
                            break

            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

    async def _run_download(self, item: DownloadItem) -> None:
        try:
            await self._download_item(item)
        except asyncio.CancelledError:
            item.status = "cancelled"
            item.speed_bps = 0.0
            item.eta_seconds = None
            item.finished_at = time.time()
            self._broadcast("update", {"item": item.to_public_dict()})
        except Exception as exc:
            item.status = "failed"
            item.error = str(exc)
            item.speed_bps = 0.0
            item.eta_seconds = None
            item.finished_at = time.time()
            self._broadcast("update", {"item": item.to_public_dict()})
        finally:
            self._tasks.pop(item.id, None)
            self._wake_event.set()

    async def _run_conversion(self, item: DownloadItem, src: Path, dst: Path, note_prefix: str) -> str:
        item.status = "converting"
        item.speed_bps = 0.0
        item.eta_seconds = None
        item.convert_progress = 0.0
        item.note = note_prefix
        self._broadcast("update", {"item": item.to_public_dict()})

        last_emit = 0.0

        def on_conv_progress(pct: float) -> None:
            nonlocal last_emit
            item.convert_progress = pct
            now = time.monotonic()
            if now - last_emit >= 0.3:
                last_emit = now
                self._broadcast("update", {"item": item.to_public_dict()})

        async with resource_manager.ffmpeg_sem:
            return await convert_to_h264_mp4(src, dst, on_progress=on_conv_progress)

    async def _download_item(self, item: DownloadItem) -> None:
        final_path = Path(item.file_path)
        final_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = Path(str(final_path) + ".part")

        if item.local_source_path:
            src_path = Path(item.local_source_path)
            if not src_path.exists():
                raise FileNotFoundError(f"Không tìm thấy file gốc: {src_path}")

            mode = await self._run_conversion(
                item,
                src_path,
                final_path,
                "Đang chuyển đổi sang MP4 (H.264)...",
            )
            if src_path.resolve() != final_path.resolve() and src_path.exists() and final_path.exists():
                try:
                    src_path.unlink()
                except OSError:
                    pass

            final_size = final_path.stat().st_size
            item.status = "completed"
            item.downloaded_bytes = final_size
            item.total_bytes = final_size
            item.convert_progress = 100.0
            item.note = (
                "Đã sửa codec → MP4 (H.264)"
                if mode == "transcode"
                else ("Đã đóng gói lại → MP4" if mode == "remux" else "Đã tương thích sẵn")
            )
            item.error = None
            item.finished_at = time.time()
            self._broadcast("update", {"item": item.to_public_dict()})
            return

        async with resource_manager.download_sem:
            self.tg.touch()
            msg = await self.tg.get_message(item.chat_id, item.msg_id)
            client = self.tg.client
            if client is None:
                raise RuntimeError("Telegram client chưa kết nối.")

            if getattr(msg, "photo", None) is not None and getattr(msg, "document", None) is None:
                _, _, photo_size = self.tg.get_photo_dimensions_and_size(msg.photo)
                if photo_size > 0:
                    item.total_bytes = photo_size

                if final_path.exists() and not item.force:
                    existing_final = final_path.stat().st_size
                    if item.total_bytes == 0 or existing_final == item.total_bytes:
                        item.downloaded_bytes = existing_final
                        item.status = "skipped"
                        item.speed_bps = 0.0
                        item.eta_seconds = 0.0
                        item.finished_at = time.time()
                        self._broadcast("update", {"item": item.to_public_dict()})
                        return

                from telethon.errors import FileReferenceExpiredError, FloodWaitError

                retries = 0
                while True:
                    last_emit = time.monotonic()
                    started_ts = time.monotonic()

                    def on_progress(received: int, total: int) -> None:
                        nonlocal last_emit
                        self.tg.touch()
                        item.downloaded_bytes = int(received)
                        if total and total > 0:
                            item.total_bytes = int(total)
                        now = time.monotonic()
                        elapsed = max(0.05, now - started_ts)
                        item.speed_bps = received / elapsed
                        if item.total_bytes > 0 and item.speed_bps > 0:
                            item.eta_seconds = max(0, item.total_bytes - received) / item.speed_bps
                        if now - last_emit >= 0.2:
                            last_emit = now
                            self._broadcast("update", {"item": item.to_public_dict()})

                    try:
                        with open(part_path, "wb") as fh:
                            await client.download_media(msg, file=fh, progress_callback=on_progress)
                        break
                    except FileReferenceExpiredError:
                        retries += 1
                        if retries > 3:
                            raise
                        msg = await self.tg.get_message(item.chat_id, item.msg_id)
                    except FloodWaitError as exc:
                        retries += 1
                        if retries > 3:
                            raise
                        wait_s = min(int(exc.seconds) + 1, 60)
                        item.error = f"Telegram yêu cầu đợi {wait_s}s..."
                        self._broadcast("update", {"item": item.to_public_dict()})
                        await asyncio.sleep(wait_s)
                        item.error = None

                os.replace(part_path, final_path)
                item.status = "completed"
                item.downloaded_bytes = final_path.stat().st_size
                if item.total_bytes == 0:
                    item.total_bytes = item.downloaded_bytes
                item.speed_bps = 0.0
                item.eta_seconds = 0.0
                item.error = None
                item.finished_at = time.time()
                self._broadcast("update", {"item": item.to_public_dict()})
                return

            doc = msg.document
            actual_total = int(getattr(doc, "size", 0) or item.total_bytes or 0)
            if actual_total > 0:
                item.total_bytes = actual_total

            cfg = load_config()
            should_ensure_h264 = (
                item.media_type == "video" and cfg.ensure_h264_mp4 and is_ffmpeg_available()
            )

            if final_path.exists() and not item.force:
                existing_final = final_path.stat().st_size
                if should_ensure_h264:
                    probe = await probe_video(final_path)
                    compat = classify_compatibility(final_path, probe)
                    if compat == "compatible":
                        item.downloaded_bytes = existing_final
                        item.total_bytes = existing_final
                        item.status = "skipped"
                        item.note = "Đã có sẵn (MP4 H.264)"
                        item.speed_bps = 0.0
                        item.eta_seconds = 0.0
                        item.finished_at = time.time()
                        self._broadcast("update", {"item": item.to_public_dict()})
                        return
                    if item.total_bytes == 0 or existing_final == item.total_bytes:
                        mode = await self._run_conversion(
                            item,
                            final_path,
                            final_path,
                            "Đang chuyển đổi file có sẵn sang MP4 (H.264)...",
                        )
                        final_size = final_path.stat().st_size
                        item.status = "completed"
                        item.downloaded_bytes = final_size
                        item.total_bytes = final_size
                        item.convert_progress = 100.0
                        item.note = "Đã sửa codec → MP4 (H.264)" if mode == "transcode" else "Đã đóng gói lại → MP4"
                        item.finished_at = time.time()
                        self._broadcast("update", {"item": item.to_public_dict()})
                        return
                elif item.total_bytes == 0 or existing_final == item.total_bytes:
                    item.downloaded_bytes = existing_final
                    item.status = "skipped"
                    item.speed_bps = 0.0
                    item.eta_seconds = 0.0
                    item.finished_at = time.time()
                    self._broadcast("update", {"item": item.to_public_dict()})
                    return

            resume_offset = 0
            if part_path.exists():
                existing_part = part_path.stat().st_size
                resume_offset = (existing_part // CHUNK_SIZE) * CHUNK_SIZE

            item.downloaded_bytes = resume_offset
            self._broadcast("update", {"item": item.to_public_dict()})

            from telethon.errors import FileReferenceExpiredError, FloodWaitError

            retries = 0
            while True:
                mode = "r+b" if (resume_offset > 0 and part_path.exists()) else "wb"
                last_emit = time.monotonic()
                speed_window_start = time.monotonic()
                speed_window_bytes = 0

                try:
                    async with aiofiles.open(part_path, mode) as fh:
                        if mode == "r+b":
                            await fh.seek(resume_offset)
                            await fh.truncate(resume_offset)

                        async for chunk in client.iter_download(
                            doc,
                            offset=resume_offset,
                            request_size=CHUNK_SIZE,
                        ):
                            self.tg.touch()
                            await fh.write(chunk)
                            chunk_len = len(chunk)
                            resume_offset += chunk_len
                            item.downloaded_bytes = resume_offset
                            speed_window_bytes += chunk_len

                            now = time.monotonic()
                            elapsed = now - speed_window_start
                            if elapsed >= 0.4:
                                inst_speed = speed_window_bytes / elapsed
                                item.speed_bps = (
                                    inst_speed
                                    if item.speed_bps == 0
                                    else (0.35 * inst_speed + 0.65 * item.speed_bps)
                                )
                                speed_window_start = now
                                speed_window_bytes = 0
                                if item.total_bytes > 0 and item.speed_bps > 0:
                                    remaining = max(0, item.total_bytes - item.downloaded_bytes)
                                    item.eta_seconds = remaining / item.speed_bps
                                else:
                                    item.eta_seconds = None

                            if now - last_emit >= 0.25:
                                last_emit = now
                                self._broadcast("update", {"item": item.to_public_dict()})
                    break
                except FileReferenceExpiredError:
                    retries += 1
                    if retries > 3:
                        raise
                    msg = await self.tg.get_message(item.chat_id, item.msg_id)
                    doc = msg.document
                    resume_offset = (resume_offset // CHUNK_SIZE) * CHUNK_SIZE
                except FloodWaitError as exc:
                    retries += 1
                    if retries > 3:
                        raise
                    wait_s = min(int(exc.seconds) + 1, 60)
                    item.error = f"Telegram yêu cầu đợi {wait_s}s..."
                    self._broadcast("update", {"item": item.to_public_dict()})
                    await asyncio.sleep(wait_s)
                    item.error = None
                    resume_offset = (resume_offset // CHUNK_SIZE) * CHUNK_SIZE

        if should_ensure_h264:
            mode = await self._run_conversion(
                item,
                part_path,
                final_path,
                "Đang kiểm tra & chuyển về MP4 (H.264)...",
            )
            if part_path.exists():
                try:
                    part_path.unlink()
                except OSError:
                    pass
            final_size = final_path.stat().st_size
            item.downloaded_bytes = final_size
            item.total_bytes = final_size
            item.convert_progress = 100.0
            if mode == "transcode":
                item.note = "Đã chuyển đổi → MP4 (H.264)"
            elif mode == "remux":
                item.note = "Đã đóng gói lại → MP4"
            else:
                item.note = "MP4 (H.264) nguyên bản"
        else:
            os.replace(part_path, final_path)
            if item.total_bytes == 0:
                item.total_bytes = item.downloaded_bytes

        item.status = "completed"
        item.speed_bps = 0.0
        item.eta_seconds = 0.0
        item.error = None
        item.finished_at = time.time()
        self._broadcast("update", {"item": item.to_public_dict()})

    def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        frame = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for q in self._subscribers:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(frame)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    async def subscribe(self) -> AsyncGenerator[str, None]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        try:
            initial = json.dumps({"items": self.list_items()}, ensure_ascii=False)
            yield f"event: snapshot\ndata: {initial}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)
