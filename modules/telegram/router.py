"""FastAPI router for the Telegram Media Downloader module."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
import logging
import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from core.paths import BUNDLE_ROOT
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job
from .config import get_preset_download_dirs, load_config, save_config
from .downloader import DownloadManager
from .link_parser import parse_range_header
from .telegram_service import TelegramService
from .video_converter import find_ffmpeg

STATIC_DIR = BUNDLE_ROOT / "modules" / "telegram" / "static"
logger = logging.getLogger(__name__)

tg_service = TelegramService()
download_manager = DownloadManager(tg_service)

router = APIRouter()


class ApiConfigPayload(BaseModel):
    api_id: int
    api_hash: str


class PhonePayload(BaseModel):
    phone: str


class CodePayload(BaseModel):
    code: str


class PasswordPayload(BaseModel):
    password: str


class ResolveLinksPayload(BaseModel):
    text: str
    include_album: bool = True


class EnqueueDownloadsPayload(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list)
    force: bool = False


class SettingsPayload(BaseModel):
    download_dir: str
    max_concurrent: int = 2
    organize_by_chat: bool = True
    include_album: bool = True
    ensure_h264_mp4: bool = True


class OpenFolderPayload(BaseModel):
    path: str | None = None
    select_file: bool = False


def _handle_service_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@router.get("/modules/telegram/", include_in_schema=False)
async def serve_telegram_index() -> FileResponse:
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@router.get("/api/auth/status")
async def auth_status() -> dict[str, Any]:
    return await tg_service.get_auth_status(connect=True)


@router.post("/api/auth/config")
async def auth_config(payload: ApiConfigPayload) -> dict[str, Any]:
    try:
        return await tg_service.configure_api(payload.api_id, payload.api_hash)
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.post("/api/auth/send-code")
async def auth_send_code(payload: PhonePayload) -> dict[str, Any]:
    try:
        return await tg_service.send_code(payload.phone)
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.post("/api/auth/verify-code")
async def auth_verify_code(payload: CodePayload) -> dict[str, Any]:
    try:
        return await tg_service.verify_code(payload.code)
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.post("/api/auth/verify-password")
async def auth_verify_password(payload: PasswordPayload) -> dict[str, Any]:
    try:
        return await tg_service.verify_password(payload.password)
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.post("/api/auth/logout")
async def auth_logout() -> dict[str, Any]:
    try:
        return await tg_service.logout()
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/dialogs")
async def get_dialogs(
    search: str = "",
    filter: str = Query("all", pattern="^(all|channel|group|user|restricted)$"),
    refresh: bool = False,
) -> dict[str, Any]:
    try:
        items = await tg_service.list_dialogs(search=search, filter_type=filter, refresh=refresh)
        return {"items": items}
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/chats/{chat_id}/media")
async def get_chat_media(
    chat_id: int,
    limit: int = Query(30, ge=1, le=100),
    offset_id: int = Query(0, ge=0),
    search: str = "",
    include_docs: bool = False,
    media_type: str = Query("all", pattern="^(all|video|photo)$"),
) -> dict[str, Any]:
    try:
        return await tg_service.list_chat_media(
            chat_id=chat_id,
            limit=limit,
            offset_id=offset_id,
            search=search,
            include_docs=include_docs,
            media_type=media_type,
        )
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/chats/{chat_id}/videos")
async def get_chat_videos(
    chat_id: int,
    limit: int = Query(30, ge=1, le=100),
    offset_id: int = Query(0, ge=0),
    search: str = "",
    include_docs: bool = False,
    media_type: str = Query("video", pattern="^(all|video|photo)$"),
) -> dict[str, Any]:
    try:
        return await tg_service.list_chat_media(
            chat_id=chat_id,
            limit=limit,
            offset_id=offset_id,
            search=search,
            include_docs=include_docs,
            media_type=media_type,
        )
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/chats/{chat_id}/messages/{msg_id}/thumb")
async def get_message_thumb(chat_id: int, msg_id: int) -> Response:
    thumb_path = await tg_service.get_thumbnail_path(chat_id, msg_id)
    if thumb_path and thumb_path.exists():
        return FileResponse(
            str(thumb_path),
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )
    return Response(status_code=204)


@router.get("/api/chats/{chat_id}/messages/{msg_id}/preview")
async def get_message_preview(chat_id: int, msg_id: int) -> FileResponse:
    try:
        preview_path, mime_type = await tg_service.get_preview_path(chat_id, msg_id)
        return FileResponse(
            str(preview_path),
            media_type=mime_type,
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )
    except Exception as exc:
        raise _handle_service_error(exc) from exc


def build_compat_stream_command(ffmpeg_bin: str, source_url: str) -> list[str]:
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-rw_timeout",
        "15000000",
        "-i",
        source_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-vf",
        "scale=min(1280\\,iw):-2,scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-pix_fmt",
        "yuv420p",
        "-tag:v",
        "avc1",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-f",
        "mp4",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "pipe:1",
    ]


@router.api_route("/api/chats/{chat_id}/messages/{msg_id}/stream", methods=["GET", "HEAD"])
async def stream_message_media(
    chat_id: int,
    msg_id: int,
    request: Request,
    compat: bool = False,
) -> Response:
    try:
        msg = await tg_service.get_message(chat_id, msg_id)
    except Exception as exc:
        raise _handle_service_error(exc) from exc

    doc = getattr(msg, "document", None)
    if doc is None:
        raise HTTPException(
            status_code=400,
            detail="Tin nhắn này là ảnh tĩnh, hãy dùng endpoint /preview.",
        )

    client = tg_service.client
    if client is None:
        raise HTTPException(status_code=503, detail="Telegram client chưa kết nối.")

    file_size = int(getattr(doc, "size", 0) or 0)
    mime_type = getattr(doc, "mime_type", None) or "video/mp4"

    if request.method == "HEAD" and not compat:
        headers = {"Accept-Ranges": "bytes"}
        if file_size > 0:
            headers["Content-Length"] = str(file_size)
        return Response(status_code=200, media_type=mime_type, headers=headers)

    if compat:
        ffmpeg_bin = find_ffmpeg()
        if not ffmpeg_bin:
            raise HTTPException(status_code=503, detail="Không tìm thấy FFmpeg trên máy.")

        base_url = str(request.base_url).rstrip("/")
        source_url = f"{base_url}/api/chats/{chat_id}/messages/{msg_id}/stream"
        cmd = build_compat_stream_command(ffmpeg_bin, source_url)
        popen_kwargs: dict[str, Any] = {}
        if SUBPROCESS_FLAGS:
            popen_kwargs["creationflags"] = SUBPROCESS_FLAGS

        async def compat_stream():
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **popen_kwargs,
            )
            assign_pid_to_job(proc.pid)
            try:
                assert proc.stdout is not None
                while True:
                    out = await proc.stdout.read(65536)
                    if not out:
                        break
                    yield out
                if proc.stderr is not None:
                    err_bytes = await proc.stderr.read()
                    await proc.wait()
                    if proc.returncode and proc.returncode != 0:
                        err_text = err_bytes.decode("utf-8", errors="replace").strip()
                        if err_text:
                            logger.warning("Compat preview FFmpeg exited %s: %s", proc.returncode, err_text)
            except asyncio.CancelledError:
                pass
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

        return StreamingResponse(
            compat_stream(),
            status_code=200,
            media_type="video/mp4",
            headers={"Cache-Control": "no-store"},
        )

    range_header = request.headers.get("range")

    if file_size <= 0:
        async def full_unknown_stream():
            try:
                async for chunk in client.iter_download(doc, offset=0, request_size=512 * 1024):
                    tg_service.touch()
                    yield bytes(chunk)
            except (asyncio.CancelledError, ValueError, TimeoutError, OSError):
                return

        return StreamingResponse(
            full_unknown_stream(),
            status_code=200,
            media_type=mime_type,
            headers={"Accept-Ranges": "bytes"},
        )

    try:
        parsed_range = parse_range_header(range_header, file_size)
    except ValueError:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    if parsed_range is None:
        start, end = 0, file_size - 1
        status_code = 200
    else:
        start, end = parsed_range
        status_code = 206

    content_length = end - start + 1
    head_limit = tg_service._STREAM_HEAD_BYTES
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "private, max-age=300",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    # Fast path: serve probes and playback start directly from RAM head cache (0 ms)
    if start < head_limit:
        try:
            head_chunk = await tg_service.get_stream_head_chunk(chat_id, msg_id, doc)
        except Exception:
            head_chunk = b""

        if head_chunk and end < len(head_chunk):
            return Response(
                content=head_chunk[start : end + 1],
                status_code=status_code,
                media_type=mime_type,
                headers=headers,
            )

        if head_chunk and start < len(head_chunk):
            head_slice = head_chunk[start:]
            next_offset = len(head_chunk)
            rem_after_head = content_length - len(head_slice)

            async def head_plus_stream():
                yield head_slice
                remaining = rem_after_head
                if remaining <= 0:
                    return
                try:
                    async for chunk in client.iter_download(doc, offset=next_offset, request_size=512 * 1024):
                        tg_service.touch()
                        if remaining <= 0:
                            break
                        data = bytes(chunk)
                        if len(data) > remaining:
                            data = data[:remaining]
                        remaining -= len(data)
                        yield data
                        if remaining <= 0:
                            break
                except (asyncio.CancelledError, ValueError, TimeoutError, OSError):
                    return

            return StreamingResponse(
                head_plus_stream(),
                status_code=status_code,
                media_type=mime_type,
                headers=headers,
            )

    async def ranged_stream():
        remaining = content_length
        try:
            async for chunk in client.iter_download(doc, offset=start, request_size=512 * 1024):
                tg_service.touch()
                if remaining <= 0:
                    break
                data = bytes(chunk)
                if len(data) > remaining:
                    data = data[:remaining]
                remaining -= len(data)
                yield data
                if remaining <= 0:
                    break
        except (asyncio.CancelledError, ValueError, TimeoutError, OSError):
            return

    return StreamingResponse(
        ranged_stream(),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )


@router.post("/api/links/resolve")
async def resolve_links(payload: ResolveLinksPayload) -> dict[str, Any]:
    try:
        return await tg_service.resolve_links(payload.text, include_album=payload.include_album)
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/downloads")
async def list_downloads() -> dict[str, Any]:
    return {"items": download_manager.list_items()}


@router.get("/api/downloads/events")
async def download_events() -> StreamingResponse:
    return StreamingResponse(
        download_manager.subscribe(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/downloads")
async def enqueue_downloads(payload: EnqueueDownloadsPayload) -> dict[str, Any]:
    if not payload.items:
        raise HTTPException(status_code=400, detail="Không có video hoặc ảnh nào để tải.")
    added = download_manager.enqueue(payload.items, force=payload.force)
    return {"added": added, "count": len(added)}


@router.post("/api/downloads/{item_id}/cancel")
async def cancel_download(item_id: str) -> dict[str, Any]:
    item = await download_manager.cancel(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ tải.")
    return {"item": item}


@router.post("/api/downloads/{item_id}/retry")
async def retry_download(item_id: str) -> dict[str, Any]:
    item = download_manager.retry(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ tải.")
    return {"item": item}


@router.delete("/api/downloads/{item_id}")
async def remove_download(item_id: str) -> dict[str, Any]:
    removed = await download_manager.remove(item_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ tải.")
    return {"ok": True}


@router.post("/api/downloads/clear")
async def clear_downloads() -> dict[str, Any]:
    cleared = download_manager.clear_finished()
    return {"cleared": cleared}


@router.post("/api/downloads/fix-existing")
async def fix_existing_videos() -> dict[str, Any]:
    try:
        return await download_manager.enqueue_local_fixes()
    except Exception as exc:
        raise _handle_service_error(exc) from exc


@router.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    cfg = load_config()
    dl_dir = Path(cfg.download_dir)
    return {
        "settings": {
            "download_dir": cfg.download_dir,
            "max_concurrent": cfg.max_concurrent,
            "organize_by_chat": cfg.organize_by_chat,
            "include_album": cfg.include_album,
            "ensure_h264_mp4": cfg.ensure_h264_mp4,
        },
        "presets": get_preset_download_dirs(),
        "download_dir_exists": dl_dir.exists(),
    }


@router.put("/api/settings")
async def update_settings(payload: SettingsPayload) -> dict[str, Any]:
    clean_dir = (payload.download_dir or "").strip()
    if not clean_dir:
        raise HTTPException(status_code=400, detail="Thư mục lưu không được để trống.")

    target_dir = Path(clean_dir).expanduser()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Không thể tạo thư mục lưu: {exc}") from exc

    cfg = load_config()
    cfg.download_dir = str(target_dir.resolve())
    cfg.max_concurrent = max(1, min(5, payload.max_concurrent))
    cfg.organize_by_chat = payload.organize_by_chat
    cfg.include_album = payload.include_album
    cfg.ensure_h264_mp4 = payload.ensure_h264_mp4
    saved = save_config(cfg)
    download_manager.notify_settings_changed()

    data = asdict(saved)
    data.pop("api_id", None)
    data.pop("api_hash", None)
    return {"settings": data}


@router.post("/api/system/open-folder")
async def open_folder(payload: OpenFolderPayload) -> dict[str, Any]:
    cfg = load_config()
    root_dir = Path(cfg.download_dir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)

    if not payload.path:
        target = root_dir
    else:
        target = Path(payload.path).resolve()
        if target != root_dir and root_dir not in target.parents:
            raise HTTPException(status_code=403, detail="Đường dẫn nằm ngoài thư mục tải về.")

    if not target.exists():
        if target.parent.exists() and (target.parent == root_dir or root_dir in target.parents):
            target = target.parent
        else:
            target = root_dir

    if payload.select_file and target.is_file():
        subprocess.Popen(["explorer", "/select,", str(target)])
    else:
        open_target = target if target.is_dir() else target.parent
        os.startfile(str(open_target))
    return {"ok": True, "opened": str(target)}
