"""Unified FastAPI Hub application combining Telegram, Facebook, Companion :17892, LumiScan, and Local AI."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import logging
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.paths import LOG_PATH, WEB_DIR, ensure_base_dirs
from core.resource_manager import resource_manager
from core.win_job import get_job_object
from modules.bot.manager import bot_manager
from modules.bot.router import router as bot_router
from modules.companion.controller import companion_controller
from modules.companion.router import router as companion_router
from modules.facebook.downloader import fb_manager
from modules.facebook.preview import fb_preview_service
from modules.facebook.router import router as facebook_router
from modules.lumiscan.router import lumiscan_service, ocr_manager, router as lumiscan_router
from modules.telegram.router import download_manager, router as telegram_router, tg_service
from workers.ai_worker import AIWorkerManager

logger = logging.getLogger(__name__)

ai_manager = AIWorkerManager(resource_manager)
resource_manager.bind(
    ai_manager=ai_manager,
    tg_service=tg_service,
    tg_downloader=download_manager,
    fb_manager=fb_manager,
    fb_preview_service=fb_preview_service,
    bot_manager=bot_manager,
    companion_controller=companion_controller,
)

_ui_show_callback: Callable[[str | None], bool] | None = None
_ui_register_callback: Callable[[int, int], None] | None = None
_pending_tab: str | None = None


def set_ui_callbacks(
    show_cb: Callable[[str | None], bool] | None,
    register_cb: Callable[[int, int], None] | None,
) -> None:
    global _ui_show_callback, _ui_register_callback
    _ui_show_callback = show_cb
    _ui_register_callback = register_cb


@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_base_dirs()
    # Start lightweight queue coordinator only (Telethon remains disconnected until used)
    await download_manager.start()
    if resource_manager.config.companion_enabled:
        await companion_controller.start()
    await bot_manager.start_autostart_bots()
    resource_manager.start_watchdog()
    try:
        yield
    finally:
        await resource_manager.stop_watchdog()
        await bot_manager.stop_all()
        await companion_controller.stop()
        await fb_manager.stop_all()
        await fb_preview_service.close()
        await ocr_manager.unload()
        await ai_manager.unload()
        await download_manager.stop()
        await tg_service.shutdown()
        get_job_object().close()


app = FastAPI(title="OmniHub", lifespan=lifespan)


@app.middleware("http")
async def no_cache_ui_middleware(request: Request, call_next):
    response = await call_next(request)
    p = request.url.path
    if p == "/" or p.startswith("/static/") or p.startswith("/modules/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


# Static assets for Shell and sub-modules
WEB_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="hub_static")
app.mount(
    "/modules/telegram/static",
    StaticFiles(directory=str(Path(__file__).resolve().parent / "modules" / "telegram" / "static")),
    name="tg_static",
)
app.mount(
    "/modules/lumiscan/static",
    StaticFiles(directory=str(Path(__file__).resolve().parent / "modules" / "lumiscan" / "static")),
    name="lumi_static",
)

# Domain routers
app.include_router(telegram_router)
app.include_router(facebook_router)
app.include_router(lumiscan_router)
app.include_router(companion_router)
app.include_router(bot_router)


# --- Hub & AI Schemas ---


class WindowShowPayload(BaseModel):
    tab: str | None = None


class UIRegisterPayload(BaseModel):
    pid: int
    hwnd: int = 0


class HubConfigPayload(BaseModel):
    max_downloads: int | None = None
    max_ffmpeg: int | None = None
    ocr_ttl_sec: int | None = None
    ai_ttl_sec: int | None = None
    tg_idle_sec: int | None = None
    thumb_cache_max_mb: int | None = None
    companion_enabled: bool | None = None
    ai_model_path: str | None = None
    ai_vram_guard_mb: int | None = None
    ai_cpu_threads: int | None = None


class AiFixCoursesPayload(BaseModel):
    courses: list[dict[str, Any]] = Field(default_factory=list)


class AiAskPayload(BaseModel):
    question: str
    profile_id: str | None = None


# --- Hub Shell & Resource Governance Routes ---


@app.get("/", include_in_schema=False)
async def serve_hub_shell() -> FileResponse:
    return FileResponse(str(WEB_DIR / "index.html"))


@app.get("/api/hub/status")
async def hub_status(gpu: bool = False) -> dict[str, Any]:
    if gpu:
        return await asyncio.to_thread(resource_manager.get_telemetry, True)
    return resource_manager.get_telemetry(include_gpu=False)


@app.get("/api/hub/config")
async def hub_get_config() -> dict[str, Any]:
    return {"config": asdict(resource_manager.config)}


@app.put("/api/hub/config")
async def hub_update_config(payload: HubConfigPayload) -> dict[str, Any]:
    updates = payload.model_dump(exclude_none=True)
    cfg = resource_manager.update_config(updates)
    if "companion_enabled" in updates:
        if cfg.companion_enabled and not companion_controller.is_running():
            await companion_controller.start()
        elif not cfg.companion_enabled and companion_controller.is_running():
            await companion_controller.stop()
    return {"config": asdict(cfg)}


@app.post("/api/hub/release-ram")
async def hub_release_ram() -> dict[str, Any]:
    return await resource_manager.release_memory_now()


@app.post("/api/hub/prune-cache")
async def hub_prune_cache() -> dict[str, Any]:
    return await asyncio.to_thread(resource_manager.prune_cache_now)


@app.post("/api/hub/ocr/unload")
async def hub_unload_ocr() -> dict[str, Any]:
    await ocr_manager.unload()
    return {"ok": True, "ocr": ocr_manager.get_status()}


@app.post("/api/hub/window/show")
async def hub_show_window(payload: WindowShowPayload | None = None) -> dict[str, Any]:
    global _pending_tab
    tab = payload.tab if payload else None
    if tab:
        _pending_tab = tab
    if _ui_show_callback is None:
        return {"ok": False, "mode": "web"}
    ok = _ui_show_callback(tab)
    return {"ok": ok, "mode": "desktop"}


@app.get("/api/hub/ui/pending-tab")
async def hub_consume_pending_tab() -> dict[str, Any]:
    global _pending_tab
    tab = _pending_tab
    _pending_tab = None
    return {"tab": tab}


@app.post("/api/hub/ui/register")
async def hub_register_ui(payload: UIRegisterPayload) -> dict[str, Any]:
    if _ui_register_callback is not None:
        _ui_register_callback(payload.pid, payload.hwnd)
    return {"ok": True}


@app.get("/api/hub/logs")
async def hub_logs(lines: int = Query(100, ge=10, le=500)) -> dict[str, Any]:
    if not LOG_PATH.is_file():
        return {"lines": [], "text": ""}
    try:
        all_lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = all_lines[-lines:]
        return {"lines": tail, "text": "\n".join(tail)}
    except OSError as exc:
        return {"lines": [], "text": f"Không đọc được log: {exc}"}


# --- Local AI Worker Routes ---


@app.get("/api/ai/status")
async def ai_status() -> dict[str, Any]:
    return ai_manager.get_status()


@app.post("/api/ai/unload")
async def ai_unload() -> dict[str, Any]:
    await ai_manager.unload()
    return {"ok": True, "ai": ai_manager.get_status()}


@app.post("/api/ai/lumiscan/fix")
async def ai_lumiscan_fix(payload: AiFixCoursesPayload) -> dict[str, Any]:
    if not payload.courses:
        raise HTTPException(status_code=400, detail="Không có môn học nào để chuẩn hóa.")
    try:
        return await ai_manager.fix_lumiscan_courses(payload.courses, lumiscan_service.course_dict)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/ai/lumiscan/ask")
async def ai_lumiscan_ask(payload: AiAskPayload) -> dict[str, Any]:
    q = (payload.question or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="Câu hỏi không được trống.")
    app_state = lumiscan_service.get_app_state()
    profile = app_state["active_profile"]
    if payload.profile_id:
        profiles = lumiscan_service._storage.load_profiles()
        profile = lumiscan_service._storage.get_profile(profiles, payload.profile_id).to_dict()
    try:
        return await ai_manager.ask_lumiscan(q, profile)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/ai/diagnose-logs")
async def ai_diagnose_logs() -> dict[str, Any]:
    log_data = await hub_logs(lines=60)
    telemetry = resource_manager.get_telemetry(include_gpu=False)
    try:
        return await ai_manager.diagnose_cluster_logs(log_data["text"], telemetry)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
