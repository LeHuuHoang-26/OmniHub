"""FastAPI control router (/api/companion/*) for the embedded extension backend."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core.paths import PROJECT_ROOT
from core.resource_manager import resource_manager
from .controller import companion_controller
from .extensions_manager import EXTENSIONS_VAULT_DIR, extension_manager

router = APIRouter(prefix="/api/companion")


class CompanionTogglePayload(BaseModel):
    enabled: bool | None = None


class CompanionOutputDirPayload(BaseModel):
    output_dir: str


class ExtensionCreatePayload(BaseModel):
    path: str
    name: str = ""
    copy_to_vault: bool = False
    note: str = ""


class ExtensionUpdatePayload(BaseModel):
    name: str | None = None
    note: str | None = None


class ExtensionOpenPayload(BaseModel):
    rel_path: str = ""
    select_manifest: bool = False


class ExtensionCompanionPayload(BaseModel):
    companion_mode: str
    companion_script: str = ""
    companion_args: str = ""
    companion_auto_start: bool = False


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


@router.get("/extensions")
async def list_extensions() -> dict[str, Any]:
    return {
        "items": extension_manager.list_extensions(),
        "vault_dir": str(EXTENSIONS_VAULT_DIR),
        "custom_running_count": extension_manager.active_custom_count(),
    }


@router.post("/extensions")
async def add_extension(payload: ExtensionCreatePayload) -> dict[str, Any]:
    try:
        item = extension_manager.add_extension(
            payload.path,
            name=payload.name,
            copy_to_vault=payload.copy_to_vault,
            note=payload.note,
        )
        return {"item": item}
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/extensions/{ext_id}")
async def update_extension(ext_id: str, payload: ExtensionUpdatePayload) -> dict[str, Any]:
    try:
        item = extension_manager.update_extension(ext_id, name=payload.name, note=payload.note)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/extensions/{ext_id}")
async def delete_extension(ext_id: str) -> dict[str, Any]:
    try:
        try:
            await extension_manager.stop_custom_companion(ext_id)
        except (KeyError, ValueError):
            pass
        ok = extension_manager.remove_extension(ext_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Không tìm thấy extension.")
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/extensions/{ext_id}/icon")
async def get_extension_icon(ext_id: str):
    icon_path = extension_manager.get_icon_path(ext_id)
    if not icon_path:
        raise HTTPException(status_code=404, detail="Extension không có biểu tượng.")
    return FileResponse(str(icon_path), headers={"Cache-Control": "private, max-age=3600"})


@router.post("/extensions/{ext_id}/open-folder")
async def open_extension_folder(ext_id: str, payload: ExtensionOpenPayload | None = None) -> dict[str, Any]:
    rel = "manifest.json" if (payload and payload.select_manifest and not payload.rel_path) else (payload.rel_path if payload else "")
    try:
        target = extension_manager.resolve_extension_file(ext_id, rel)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if target.is_file():
        subprocess.Popen(["explorer", "/select,", str(target)])
    else:
        os.startfile(str(target))
    return {"ok": True, "path": str(target)}


@router.post("/extensions/{ext_id}/export-zip")
async def export_extension_zip(ext_id: str) -> dict[str, Any]:
    try:
        zip_path = extension_manager.export_zip(ext_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    subprocess.Popen(["explorer", "/select,", str(zip_path)])
    return {"ok": True, "zip_path": str(zip_path)}


@router.put("/extensions/{ext_id}/companion")
async def update_extension_companion(ext_id: str, payload: ExtensionCompanionPayload) -> dict[str, Any]:
    try:
        item = await extension_manager.update_companion_config(
            ext_id,
            companion_mode=payload.companion_mode,
            companion_script=payload.companion_script,
            companion_args=payload.companion_args,
            companion_auto_start=payload.companion_auto_start,
        )
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/extensions/{ext_id}/companion/start")
async def start_extension_companion(ext_id: str) -> dict[str, Any]:
    try:
        item = await extension_manager.start_custom_companion(ext_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/extensions/{ext_id}/companion/stop")
async def stop_extension_companion(ext_id: str) -> dict[str, Any]:
    try:
        item = await extension_manager.stop_custom_companion(ext_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/extensions/{ext_id}/companion/restart")
async def restart_extension_companion(ext_id: str) -> dict[str, Any]:
    try:
        item = await extension_manager.restart_custom_companion(ext_id)
        return {"item": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/extensions/{ext_id}/companion/logs")
async def get_extension_companion_logs(ext_id: str, lines: int = Query(150, ge=10, le=500)) -> dict[str, Any]:
    try:
        return extension_manager.get_custom_companion_logs(ext_id, lines=lines)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/extensions/{ext_id}/companion/logs/clear")
async def clear_extension_companion_logs(ext_id: str) -> dict[str, Any]:
    if not extension_manager.clear_custom_companion_logs(ext_id):
        raise HTTPException(status_code=404, detail="Không tìm thấy extension.")
    return {"ok": True}
