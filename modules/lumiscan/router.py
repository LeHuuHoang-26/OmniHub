"""FastAPI router for LumiScan (separated Excel & Capture + Smart Merge + on-demand OCR)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from core.ocr_manager import OCRWorkerManager
from core.paths import BUNDLE_ROOT
from core.resource_manager import resource_manager
from .service import LumiScanService

STATIC_DIR = BUNDLE_ROOT / "modules" / "lumiscan" / "static"

ocr_manager = OCRWorkerManager(ocr_semaphore=resource_manager.ocr_sem)
lumiscan_service = LumiScanService(ocr_manager)
resource_manager.bind(ocr_manager=ocr_manager)

router = APIRouter()


class PathScanPayload(BaseModel):
    file_path: str
    sheet_name: str | None = None
    delete_after: bool = False


class SheetSwitchPayload(BaseModel):
    sheet_name: str


class IdsPayload(BaseModel):
    ids: list[str] = Field(default_factory=list)


class SchedulePreviewPayload(BaseModel):
    schedule_text: str = ""
    weeks_text: str = ""


class SaveCoursesPayload(BaseModel):
    profile_id: str
    courses: list[dict[str, Any]] = Field(default_factory=list)
    mode: str = "smart_merge"


class UpsertCoursePayload(BaseModel):
    profile_id: str
    course: dict[str, Any]


class ProfileCreatePayload(BaseModel):
    name: str
    week1_monday: str = ""
    anchor_week: int | None = None
    anchor_date: str = ""
    period_times: list[dict[str, Any]] | None = None


class ProfileUpdatePayload(BaseModel):
    name: str
    week1_monday: str = ""
    anchor_week: int | None = None
    anchor_date: str = ""
    period_times: list[dict[str, Any]] | None = None


@router.get("/modules/lumiscan/", include_in_schema=False)
async def serve_lumiscan_index() -> HTMLResponse:
    try:
        saved_theme = lumiscan_service._storage.load_settings().get("theme")
    except Exception:
        saved_theme = "light"
    theme = "dark" if saved_theme == "dark" else "light"
    html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html_text = html_text.replace('data-theme="light"', f'data-theme="{theme}"', 1)
    return HTMLResponse(
        html_text,
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@router.get("/api/lumiscan/state")
async def lumiscan_state() -> dict[str, Any]:
    return lumiscan_service.get_app_state()


@router.post("/api/lumiscan/excel/upload")
async def lumiscan_excel_upload(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        return lumiscan_service.parse_excel_bytes(file.filename or "schedule.xlsx", raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/lumiscan/excel/path")
async def lumiscan_excel_path(payload: PathScanPayload) -> dict[str, Any]:
    try:
        return lumiscan_service.parse_excel_file_path(payload.file_path, sheet_name=payload.sheet_name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/lumiscan/excel/sheet")
async def lumiscan_excel_sheet(payload: SheetSwitchPayload) -> dict[str, Any]:
    try:
        return lumiscan_service.switch_excel_sheet(payload.sheet_name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/lumiscan/excel/filter")
async def lumiscan_excel_filter(
    query: str = "",
    class_group: str = "",
    day: int = Query(0, ge=0, le=8),
    limit: int = Query(250, ge=1, le=2000),
) -> dict[str, Any]:
    return lumiscan_service.filter_excel_catalog(
        query=query,
        class_group=class_group,
        day=day,
        limit=limit,
    )


@router.post("/api/lumiscan/excel/by-ids")
async def lumiscan_excel_by_ids(payload: IdsPayload) -> dict[str, Any]:
    return {"courses": lumiscan_service.get_excel_courses_by_ids(payload.ids)}


@router.post("/api/lumiscan/capture/upload")
async def lumiscan_capture_upload(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        return await lumiscan_service.scan_image_bytes(file.filename or "capture.png", raw)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/lumiscan/capture/path")
async def lumiscan_capture_path(payload: PathScanPayload) -> dict[str, Any]:
    try:
        return await lumiscan_service.scan_image_path(
            payload.file_path,
            delete_after=payload.delete_after,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/lumiscan/schedule/preview")
async def lumiscan_schedule_preview(payload: SchedulePreviewPayload) -> dict[str, Any]:
    return lumiscan_service.parse_schedule_preview(payload.schedule_text, payload.weeks_text)


@router.post("/api/lumiscan/courses/save")
async def lumiscan_save_courses(payload: SaveCoursesPayload) -> dict[str, Any]:
    return lumiscan_service.save_courses(payload.profile_id, payload.courses, mode=payload.mode)


@router.post("/api/lumiscan/courses/upsert")
async def lumiscan_upsert_course(payload: UpsertCoursePayload) -> dict[str, Any]:
    return lumiscan_service.upsert_course(payload.profile_id, payload.course)


@router.delete("/api/lumiscan/courses/{profile_id}/{course_id}")
async def lumiscan_delete_course(profile_id: str, course_id: str) -> dict[str, Any]:
    return lumiscan_service.delete_course(profile_id, course_id)


@router.post("/api/lumiscan/profiles")
async def lumiscan_create_profile(payload: ProfileCreatePayload) -> dict[str, Any]:
    return lumiscan_service.create_profile(
        payload.name,
        payload.week1_monday,
        anchor_week=payload.anchor_week,
        anchor_date=payload.anchor_date,
        period_times=payload.period_times,
    )


@router.put("/api/lumiscan/profiles/{profile_id}")
async def lumiscan_update_profile(profile_id: str, payload: ProfileUpdatePayload) -> dict[str, Any]:
    return lumiscan_service.update_profile_meta(
        profile_id,
        payload.name,
        payload.week1_monday,
        anchor_week=payload.anchor_week,
        anchor_date=payload.anchor_date,
        period_times=payload.period_times,
    )


@router.delete("/api/lumiscan/profiles/{profile_id}")
async def lumiscan_delete_profile(profile_id: str) -> dict[str, Any]:
    try:
        return lumiscan_service.delete_profile(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/lumiscan/profiles/{profile_id}/switch")
async def lumiscan_switch_profile(profile_id: str) -> dict[str, Any]:
    return lumiscan_service.switch_profile(profile_id)


@router.put("/api/lumiscan/settings")
async def lumiscan_update_settings(payload: dict[str, Any]) -> dict[str, Any]:
    return lumiscan_service.update_settings(payload)


@router.post("/api/lumiscan/settings/reset-periods")
async def lumiscan_reset_periods() -> dict[str, Any]:
    return lumiscan_service.reset_period_times()


@router.post("/api/lumiscan/notify/test")
async def lumiscan_test_notify() -> dict[str, Any]:
    from modules.lumiscan.core.notifier import lumiscan_notifier

    storage = lumiscan_service._storage
    settings = storage.load_settings()
    profiles = storage.load_profiles()
    profile = storage.get_profile(profiles, str(settings.get("active_profile_id") or ""))
    return lumiscan_notifier.send_test_notification(profile, settings)


@router.get("/api/lumiscan/export/{profile_id}/{fmt}")
async def lumiscan_export(profile_id: str, fmt: str) -> Response:
    try:
        content, default_name, mime = lumiscan_service.build_export_payload(profile_id, fmt)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=content.encode("utf-8"),
        media_type=mime,
        headers={
            "Content-Disposition": f'attachment; filename="{default_name}"',
            "X-Suggested-Filename": default_name,
        },
    )
