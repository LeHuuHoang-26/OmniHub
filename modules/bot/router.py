"""FastAPI router (/api/bots/*) for launching and controlling background bots."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from .manager import bot_manager

router = APIRouter(prefix="/api/bots")


class BotCreatePayload(BaseModel):
    path: str
    name: str = ""
    args: str = ""
    cwd: str = ""
    auto_start: bool = False
    start_now: bool = True


class BotUpdatePayload(BaseModel):
    name: str | None = None
    path: str | None = None
    args: str | None = None
    cwd: str | None = None
    auto_start: bool | None = None


class BotChatPayload(BaseModel):
    message: str


@router.get("")
async def list_bots() -> dict[str, Any]:
    return {"items": bot_manager.list_bots(), "running_count": bot_manager.active_count()}


@router.post("")
async def create_bot(payload: BotCreatePayload) -> dict[str, Any]:
    try:
        item = bot_manager.add_bot(
            path=payload.path,
            name=payload.name,
            args=payload.args,
            cwd=payload.cwd,
            auto_start=payload.auto_start,
        )
        if payload.start_now:
            item = await bot_manager.start_bot(item["id"])
        return {"item": item}
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/{bot_id}")
async def update_bot(bot_id: str, payload: BotUpdatePayload) -> dict[str, Any]:
    try:
        item = bot_manager.update_bot(
            bot_id,
            name=payload.name,
            path=payload.path,
            args=payload.args,
            cwd=payload.cwd,
            auto_start=payload.auto_start,
        )
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{bot_id}")
async def delete_bot(bot_id: str) -> dict[str, Any]:
    ok = await bot_manager.delete_bot(bot_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Không tìm thấy bot.")
    return {"ok": True}


@router.post("/{bot_id}/start")
async def start_bot(bot_id: str) -> dict[str, Any]:
    try:
        item = await bot_manager.start_bot(bot_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{bot_id}/stop")
async def stop_bot(bot_id: str) -> dict[str, Any]:
    try:
        item = await bot_manager.stop_bot(bot_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{bot_id}/restart")
async def restart_bot(bot_id: str) -> dict[str, Any]:
    try:
        item = await bot_manager.restart_bot(bot_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/stop-all")
async def stop_all_bots() -> dict[str, Any]:
    stopped = await bot_manager.stop_all()
    return {"ok": True, "stopped": stopped}


@router.get("/{bot_id}/logs")
async def get_bot_logs(bot_id: str, lines: int = Query(200, ge=10, le=500)) -> dict[str, Any]:
    try:
        return bot_manager.get_logs(bot_id, lines=lines)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/{bot_id}/logs/clear")
async def clear_bot_logs(bot_id: str) -> dict[str, Any]:
    if not bot_manager.clear_logs(bot_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy bot.")
    return {"ok": True}


@router.post("/{bot_id}/chat")
async def chat_with_bot(bot_id: str, payload: BotChatPayload) -> dict[str, Any]:
    try:
        return await bot_manager.send_chat(bot_id, payload.message)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{bot_id}/open-folder")
async def open_bot_folder(bot_id: str) -> dict[str, Any]:
    entry = bot_manager.get_entry(bot_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Không tìm thấy bot.")
    target = Path(entry.path)
    if target.is_file():
        subprocess.Popen(["explorer", "/select,", str(target)])
    elif target.parent.is_dir():
        os.startfile(str(target.parent))
    else:
        raise HTTPException(status_code=404, detail="Không tìm thấy thư mục bot.")
    return {"ok": True}
