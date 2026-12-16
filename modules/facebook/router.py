"""FastAPI router for the manual-paste Facebook downloader module."""

from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from .config import load_fb_config, save_fb_config
from .downloader import fb_manager
from .preview import fb_preview_service

router = APIRouter(prefix="/api/fb")


class FBDownloadPayload(BaseModel):
    text: str
    quality: str | None = None


class FBPreviewPayload(BaseModel):
    text: str


class FBSettingsPayload(BaseModel):
    download_dir: str
    quality: str = "best"
    cookies_file: str = ""


class FBOpenFolderPayload(BaseModel):
    path: str | None = None
    select_file: bool = False


@router.post("/preview")
async def fb_preview(payload: FBPreviewPayload) -> dict[str, Any]:
    try:
        return await fb_preview_service.preview_text(payload.text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/preview-media")
async def fb_preview_media(
    request: Request,
    token: str = Query(...),
    kind: str = Query("thumb", pattern="^(thumb|photo|video)$"),
    idx: int = Query(0, ge=0),
    q: str = Query("sd", pattern="^(sd|hd)$"),
):
    if not fb_preview_service.get_token_entry(token):
        raise HTTPException(status_code=404, detail="Bản xem trước đã hết hạn hoặc không hợp lệ.")

    if kind in ("thumb", "photo"):
        res = await fb_preview_service.get_cached_image_path(token, kind, idx=idx)
        if not res:
            raise HTTPException(status_code=404, detail="Không tìm thấy ảnh xem trước.")
        path, mime = res
        return FileResponse(
            str(path),
            media_type=mime,
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    range_header = request.headers.get("range")
    upstream = await fb_preview_service.open_video_stream(token, range_header=range_header, quality=q)
    if upstream is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy luồng video xem trước.")

    if upstream.status_code >= 400:
        status = upstream.status_code
        await upstream.aclose()
        raise HTTPException(status_code=status, detail="Không phát được luồng video từ Facebook.")

    headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=300",
    }
    for h_key, out_key in (("content-length", "Content-Length"), ("content-range", "Content-Range")):
        val = upstream.headers.get(h_key)
        if val:
            headers[out_key] = val

    media_type = upstream.headers.get("content-type", "video/mp4").split(";")[0].strip() or "video/mp4"

    async def _stream_body():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=131072):
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        _stream_body(),
        status_code=upstream.status_code,
        media_type=media_type,
        headers=headers,
    )


@router.post("/download")
async def fb_download(payload: FBDownloadPayload) -> dict[str, Any]:
    try:
        return fb_manager.enqueue_text(payload.text, quality=payload.quality)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tasks")
async def fb_list_tasks() -> dict[str, Any]:
    return {"items": fb_manager.list_tasks()}


@router.post("/tasks/{task_id}/cancel")
async def fb_cancel_task(task_id: str) -> dict[str, Any]:
    item = await fb_manager.cancel(task_id)
    if not item:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ Facebook.")
    return {"item": item}


@router.delete("/tasks/{task_id}")
async def fb_remove_task(task_id: str) -> dict[str, Any]:
    ok = await fb_manager.remove(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ Facebook.")
    return {"ok": True}


@router.post("/tasks/clear")
async def fb_clear_tasks() -> dict[str, Any]:
    return {"cleared": fb_manager.clear_finished()}


@router.get("/settings")
async def fb_get_settings() -> dict[str, Any]:
    cfg = load_fb_config()
    return {"settings": asdict(cfg)}


@router.put("/settings")
async def fb_update_settings(payload: FBSettingsPayload) -> dict[str, Any]:
    clean_dir = (payload.download_dir or "").strip()
    if not clean_dir:
        raise HTTPException(status_code=400, detail="Thư mục lưu không được trống.")
    target = Path(clean_dir).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Không tạo được thư mục: {exc}") from exc

    cfg = load_fb_config()
    cfg.download_dir = str(target.resolve())
    cfg.quality = payload.quality
    cfg.cookies_file = payload.cookies_file
    saved = save_fb_config(cfg)
    return {"settings": asdict(saved)}


@router.post("/open-folder")
async def fb_open_folder(payload: FBOpenFolderPayload) -> dict[str, Any]:
    cfg = load_fb_config()
    root_dir = Path(cfg.download_dir).resolve()
    root_dir.mkdir(parents=True, exist_ok=True)
    target = Path(payload.path).resolve() if payload.path else root_dir
    if not target.exists():
        target = root_dir
    if payload.select_file and target.is_file():
        subprocess.Popen(["explorer", "/select,", str(target)])
    else:
        os.startfile(str(target if target.is_dir() else target.parent))
    return {"ok": True}
