"""FastAPI control router (/api/companion/*) for the embedded extension backend."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.paths import PROJECT_ROOT
from core.resource_manager import resource_manager
from .controller import companion_controller

router = APIRouter(prefix="/api/companion")


class CompanionTogglePayload(BaseModel):
    enabled: bool | None = None


class CompanionOutputDirPayload(BaseModel):
    output_dir: str


@router.get("/status")
async def companion_status() -> dict[str, Any]:
    return companion_controller.get_status()


@router.post("/toggle")
async def companion_toggle(payload: CompanionTogglePayload | None = None) -> dict[str, Any]:
    currently = companion_controller.is_running()
    target = (not currently) if (payload is None or payload.enabled is None) else bool(payload.enabled)
    if target and not currently:
        ok = await companion_controller.start()
        resource_manager.update_config({"companion_enabled": ok})
        if not ok:
            raise HTTPException(status_code=500, detail=companion_controller.get_status().get("error") or "Không bật được Companion")
    elif not target and currently:
        await companion_controller.stop()
        resource_manager.update_config({"companion_enabled": False})
    return companion_controller.get_status()


@router.get("/jobs")
async def companion_jobs() -> dict[str, Any]:
    return {"items": companion_controller.list_jobs()}


@router.post("/jobs/{job_id}/cancel")
async def companion_cancel_job(job_id: str) -> dict[str, Any]:
    job = companion_controller.cancel_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ Companion.")
    return {"job": job}


@router.put("/output-dir")
async def companion_set_output_dir(payload: CompanionOutputDirPayload) -> dict[str, Any]:
    try:
        out = companion_controller.set_output_dir(payload.output_dir)
        return {"ok": True, "output_dir": out}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/open-output-dir")
async def companion_open_output_dir() -> dict[str, Any]:
    st = companion_controller.get_status()
    p = Path(st["output_dir"])
    p.mkdir(parents=True, exist_ok=True)
    os.startfile(str(p))
    return {"ok": True, "output_dir": str(p)}


@router.post("/open-extension-dir")
async def companion_open_extension_dir() -> dict[str, Any]:
    ext_dir = (PROJECT_ROOT / "extension").resolve()
    if not ext_dir.is_dir():
        raise HTTPException(status_code=404, detail="Không tìm thấy thư mục extension trong OmniHub.")
    os.startfile(str(ext_dir))
    return {"ok": True, "extension_dir": str(ext_dir)}
