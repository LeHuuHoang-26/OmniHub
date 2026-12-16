"""LumiScan service with strictly separated Excel (0 MB OCR) and on-demand Capture pipelines."""

from __future__ import annotations

import base64
import difflib
import json
import mimetypes
import os
import re
import tempfile
import uuid
from typing import Any

from core.ocr_manager import OCRWorkerManager
from core.paths import LUMI_DATA_DIR
from modules.lumiscan.core.excel_parser import parse_excel_file
from modules.lumiscan.core.exporter import export_csv, export_ics, export_json
from modules.lumiscan.core.models import (
    CourseItem,
    DEFAULT_PERIOD_SLOTS,
    _sanitize_period_times,
    compute_semester_time_info,
    compute_week1_monday,
    normalize_to_monday,
    pick_course_color,
)
from modules.lumiscan.core.schedule_parser import (
    detect_conflicts,
    format_sessions,
    format_weeks,
    parse_dut_excel_schedule,
    parse_dut_text_schedule,
    parse_weeks,
    strip_accents,
)
from modules.lumiscan.core.storage import LocalStorage

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
EXCEL_EXTS = {".xlsx", ".xlsm", ".csv"}


class LumiScanService:
    """Manages LumiScan state without importing RapidOCR/OpenCV/ONNX in the daemon process."""

    def __init__(self, ocr_manager: OCRWorkerManager) -> None:
        self._ocr_manager = ocr_manager
        self._storage = LocalStorage()
        self._excel_catalog: list[dict[str, Any]] = []
        self._excel_meta: dict[str, Any] = {}
        self._last_dropped_excel: str | None = None
        self._course_dict_path = str(LUMI_DATA_DIR / "course_dict.json")
        self._course_dict: dict[str, str] = self._load_course_dict()

    @property
    def course_dict(self) -> dict[str, str]:
        return self._course_dict

    def _load_course_dict(self) -> dict[str, str]:
        if not os.path.exists(self._course_dict_path):
            return {}
        try:
            with open(self._course_dict_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _learn_courses_to_dict(self, courses: list[dict[str, Any]] | list[CourseItem]) -> None:
        changed = False
        for c in courses:
            code = c.code if isinstance(c, CourseItem) else str(c.get("code", ""))
            name = c.name if isinstance(c, CourseItem) else str(c.get("name", ""))
            m = re.match(r"^(\d{7})", code.strip())
            if m and name.strip():
                prefix = m.group(1)
                if prefix not in self._course_dict:
                    self._course_dict[prefix] = name.strip()
                    changed = True
        if changed:
            try:
                self._storage._atomic_write_json(self._course_dict_path, self._course_dict)
            except Exception:
                pass

    def _polish_image_courses_with_dict(self, courses: list[dict[str, Any]]) -> None:
        if not self._course_dict:
            return
        for c in courses:
            code = str(c.get("code", "")).strip()
            name = str(c.get("name", "")).strip()
            m = re.match(r"^(\d{7})", code)
            if not m or not name:
                continue
            official = self._course_dict.get(m.group(1))
            if not official:
                continue
            sim = difflib.SequenceMatcher(
                None,
                strip_accents(name).lower(),
                strip_accents(official).lower(),
            ).ratio()
            if sim >= 0.72:
                c["name"] = official

    def get_app_state(self) -> dict[str, Any]:
        settings = self._storage.load_settings()
        profiles = self._storage.load_profiles()
        active_id = settings.get("active_profile_id") or profiles[0].id
        active = self._storage.get_profile(profiles, active_id)
        if active.id != active_id:
            settings["active_profile_id"] = active.id
            self._storage.save_settings(settings)

        conflicts = detect_conflicts(active.courses)
        time_info = compute_semester_time_info(active, settings.get("period_times"))
        return {
            "app_name": "LumiScan",
            "version": "2.0.0",
            "offline": True,
            "settings": settings,
            "profiles": [
                {
                    "id": p.id,
                    "name": p.name,
                    "week1_monday": p.week1_monday,
                    "anchor_week": p.anchor_week,
                    "uses_custom_periods": bool(p.period_times),
                    "course_count": len(p.courses),
                }
                for p in profiles
            ],
            "active_profile": active.to_dict(),
            "conflicts": conflicts,
            "time_info": time_info,
        }

    # --- Excel Pipeline (0 MB OCR) ---

    def parse_excel_file_path(
        self,
        file_path: str,
        sheet_name: str | None = None,
        display_name: str | None = None,
    ) -> dict[str, Any]:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Không tìm thấy file: {file_path}")
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in EXCEL_EXTS:
            raise ValueError(f"File '{ext}' không phải định dạng Excel/CSV (.xlsx, .xlsm, .csv).")

        parsed = parse_excel_file(file_path, sheet_name=sheet_name)
        self._excel_catalog = parsed["courses"]
        self._excel_meta = {
            "filename": display_name or os.path.basename(file_path),
            "file_path": file_path,
            "file_size": os.path.getsize(file_path),
            "format": parsed["format"],
            "format_label": parsed["format_label"],
            "sheet_names": parsed["sheet_names"],
            "selected_sheet": parsed["selected_sheet"],
            "total_rows": parsed["total_rows"],
            "class_groups": parsed["class_groups"],
        }
        self._learn_courses_to_dict(self._excel_catalog)
        return {
            **self._excel_meta,
            "kind": "excel",
            "courses": self._excel_catalog[:200],
            "all_ids": [c["id"] for c in self._excel_catalog],
            "filtered_total": len(self._excel_catalog),
        }

    def parse_excel_bytes(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        ext = os.path.splitext(filename or "schedule.xlsx")[1].lower()
        if ext not in EXCEL_EXTS:
            raise ValueError(f"File '{ext}' không phải định dạng Excel/CSV (.xlsx, .xlsm, .csv).")
        fd, tmp_path = tempfile.mkstemp(prefix="lumiscan_xl_", suffix=ext)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw_bytes)
            res = self.parse_excel_file_path(tmp_path, display_name=filename or f"import{ext}")
            prev = self._last_dropped_excel
            self._last_dropped_excel = tmp_path
            if prev and prev != tmp_path and os.path.exists(prev):
                try:
                    os.remove(prev)
                except OSError:
                    pass
            return res
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def switch_excel_sheet(self, sheet_name: str) -> dict[str, Any]:
        file_path = self._excel_meta.get("file_path")
        if not file_path or not os.path.exists(file_path):
            raise FileNotFoundError("Vui lòng chọn lại file Excel.")
        orig_filename = self._excel_meta.get("filename")
        return self.parse_excel_file_path(file_path, sheet_name=sheet_name, display_name=orig_filename)

    def filter_excel_catalog(
        self,
        query: str = "",
        class_group: str = "",
        day: int = 0,
        limit: int = 250,
    ) -> dict[str, Any]:
        q = strip_accents(query or "").lower().strip()
        cg = (class_group or "").strip().lower()
        day_int = int(day or 0)

        matched: list[dict[str, Any]] = []
        for c in self._excel_catalog:
            if cg and str(c.get("class_group", "")).strip().lower() != cg:
                continue
            if day_int and not any(int(s.get("day", 0)) == day_int for s in c.get("sessions", [])):
                continue
            if q:
                hay = strip_accents(
                    f"{c.get('code', '')} {c.get('name', '')} {c.get('lecturer', '')} {c.get('class_group', '')} {c.get('schedule_raw', '')}"
                ).lower()
                if q not in hay:
                    continue
            matched.append(c)

        return {
            "total": len(matched),
            "courses": matched[: max(1, int(limit))],
            "all_ids": [c["id"] for c in matched],
        }

    def get_excel_courses_by_ids(self, ids: list[str]) -> list[dict[str, Any]]:
        id_set = set(ids or [])
        return [c for c in self._excel_catalog if c["id"] in id_set]

    # --- Capture & Image OCR Pipeline (On-Demand Subprocess) ---

    @staticmethod
    def _image_to_data_url(file_path: str) -> str:
        mime, _ = mimetypes.guess_type(file_path)
        if not mime:
            mime = "image/png"
        with open(file_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime};base64,{b64}"

    async def scan_image_path(
        self,
        file_path: str,
        display_name: str | None = None,
        delete_after: bool = False,
    ) -> dict[str, Any]:
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Không tìm thấy ảnh: {file_path}")
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in IMAGE_EXTS:
            raise ValueError(f"Định dạng '{ext}' không phải ảnh hợp lệ (.png, .jpg, .webp, .bmp).")

        try:
            file_size = os.path.getsize(file_path)
            result = await self._ocr_manager.scan_image(file_path)
            self._polish_image_courses_with_dict(result["courses"])
            for c in result["courses"]:
                c["source"] = "image_ocr"
            result["kind"] = "image"
            result["filename"] = display_name or os.path.basename(file_path)
            result["file_size"] = file_size
            result["preview_data_url"] = self._image_to_data_url(file_path)
            return result
        finally:
            if delete_after and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass

    async def scan_image_bytes(self, filename: str, raw_bytes: bytes) -> dict[str, Any]:
        ext = os.path.splitext(filename or "capture.png")[1].lower() or ".png"
        if ext not in IMAGE_EXTS:
            ext = ".png"
        fd, tmp_path = tempfile.mkstemp(prefix="lumiscan_img_", suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
        return await self.scan_image_path(tmp_path, display_name=filename or f"capture{ext}", delete_after=True)

    # --- Timetable & Profile Operations ---

    def parse_schedule_preview(self, schedule_text: str, weeks_text: str = "") -> dict[str, Any]:
        sessions = parse_dut_text_schedule(schedule_text or "")
        if not sessions and (schedule_text or "").count(";") >= 4:
            sessions = parse_dut_excel_schedule(schedule_text or "")
        weeks = parse_weeks(weeks_text or "")
        return {
            "sessions": [s.to_dict() for s in sessions],
            "schedule_formatted": format_sessions(sessions) if sessions else schedule_text,
            "weeks": weeks,
            "weeks_formatted": format_weeks(weeks) if weeks else weeks_text,
        }

    def save_courses(
        self,
        profile_id: str,
        courses_data: list[dict[str, Any]],
        mode: str = "smart_merge",
    ) -> dict[str, Any]:
        items: list[CourseItem] = []
        for raw in courses_data or []:
            item = CourseItem.from_dict(raw)
            if not item.id:
                item.id = f"crs_{uuid.uuid4().hex[:8]}"
            if not item.sessions and item.schedule_raw:
                parsed = parse_dut_text_schedule(item.schedule_raw)
                if not parsed and item.schedule_raw.count(";") >= 4:
                    parsed = parse_dut_excel_schedule(item.schedule_raw)
                item.sessions = parsed
            if not item.weeks and item.weeks_raw:
                item.weeks = parse_weeks(item.weeks_raw)
            if item.weeks and not item.weeks_raw:
                item.weeks_raw = format_weeks(item.weeks)
            if not item.color:
                item.color = pick_course_color(item.code or item.name)
            items.append(item)

        self._learn_courses_to_dict(items)
        self._storage.merge_courses(profile_id, items, mode=mode)
        return self.get_app_state()

    def upsert_course(self, profile_id: str, course_dict: dict[str, Any]) -> dict[str, Any]:
        item = CourseItem.from_dict(course_dict)
        if not item.id:
            item.id = f"crs_{uuid.uuid4().hex[:8]}"
        if not item.weeks and item.weeks_raw:
            item.weeks = parse_weeks(item.weeks_raw)
        if item.weeks:
            item.weeks_raw = format_weeks(item.weeks)
        if item.sessions:
            item.schedule_raw = format_sessions(item.sessions)
        elif item.schedule_raw:
            item.sessions = parse_dut_text_schedule(item.schedule_raw)

        profiles = self._storage.load_profiles()
        target = self._storage.get_profile(profiles, profile_id)
        replaced = False
        for i, existing in enumerate(target.courses):
            if existing.id == item.id:
                target.courses[i] = item
                replaced = True
                break
        if not replaced:
            target.courses.append(item)
        self._storage.save_profiles(profiles)
        self._learn_courses_to_dict([item])
        return self.get_app_state()

    def delete_course(self, profile_id: str, course_id: str) -> dict[str, Any]:
        profiles = self._storage.load_profiles()
        target = self._storage.get_profile(profiles, profile_id)
        target.courses = [c for c in target.courses if c.id != course_id]
        self._storage.save_profiles(profiles)
        return self.get_app_state()

    def create_profile(
        self,
        name: str,
        week1_monday: str = "",
        anchor_week: int | None = None,
        anchor_date: str = "",
        period_times: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        resolved_anchor_week = max(1, int(anchor_week or 1))
        if (anchor_date or "").strip():
            resolved_w1 = compute_week1_monday(anchor_date, resolved_anchor_week)
        else:
            resolved_w1 = normalize_to_monday(week1_monday)
        _, new_p = self._storage.create_profile(
            name,
            resolved_w1,
            anchor_week=resolved_anchor_week,
            period_times=_sanitize_period_times(period_times),
        )
        settings = self._storage.load_settings()
        settings["active_profile_id"] = new_p.id
        self._storage.save_settings(settings)
        return self.get_app_state()

    def update_profile_meta(
        self,
        profile_id: str,
        name: str,
        week1_monday: str = "",
        anchor_week: int | None = None,
        anchor_date: str = "",
        period_times: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        profiles = self._storage.load_profiles()
        target = self._storage.get_profile(profiles, profile_id)
        if name.strip():
            target.name = name.strip()
        if anchor_week is not None:
            target.anchor_week = max(1, int(anchor_week or 1))
        if (anchor_date or "").strip():
            target.week1_monday = compute_week1_monday(anchor_date, target.anchor_week)
        else:
            target.week1_monday = normalize_to_monday(week1_monday)
        if period_times is not None:
            target.period_times = _sanitize_period_times(period_times)
        self._storage.save_profiles(profiles)
        return self.get_app_state()

    def delete_profile(self, profile_id: str) -> dict[str, Any]:
        profiles = self._storage.load_profiles()
        if len(profiles) <= 1:
            raise ValueError("Cần giữ lại ít nhất một thời khóa biểu.")
        remaining = [p for p in profiles if p.id != profile_id]
        self._storage.save_profiles(remaining)
        settings = self._storage.load_settings()
        if settings.get("active_profile_id") == profile_id:
            settings["active_profile_id"] = remaining[0].id
            self._storage.save_settings(settings)
        return self.get_app_state()

    def switch_profile(self, profile_id: str) -> dict[str, Any]:
        settings = self._storage.load_settings()
        settings["active_profile_id"] = profile_id
        self._storage.save_settings(settings)
        return self.get_app_state()

    def update_settings(self, settings_dict: dict[str, Any]) -> dict[str, Any]:
        current = self._storage.load_settings()
        for k in ("theme", "show_sunday", "timetable_fit", "active_profile_id", "period_times"):
            if k in settings_dict:
                current[k] = settings_dict[k]
        if "notify_enabled" in settings_dict:
            current["notify_enabled"] = bool(settings_dict["notify_enabled"])
        if "notify_lead_minutes" in settings_dict:
            try:
                lead = int(settings_dict["notify_lead_minutes"])
                current["notify_lead_minutes"] = max(5, min(60, lead))
            except (TypeError, ValueError):
                pass
        if "ui_scale" in settings_dict:
            try:
                val = round(float(settings_dict["ui_scale"]), 2)
                current["ui_scale"] = max(0.85, min(1.2, val))
            except (TypeError, ValueError):
                pass
        self._storage.save_settings(current)
        return self.get_app_state()

    def reset_period_times(self) -> dict[str, Any]:
        current = self._storage.load_settings()
        current["period_times"] = DEFAULT_PERIOD_SLOTS
        self._storage.save_settings(current)
        return self.get_app_state()

    def build_export_payload(self, profile_id: str, fmt: str) -> tuple[str, str, str]:
        settings = self._storage.load_settings()
        profiles = self._storage.load_profiles()
        profile = self._storage.get_profile(profiles, profile_id)
        safe_name = re.sub(r"[^0-9A-Za-zÀ-ỹ_\-]+", "_", profile.name).strip("_") or "LumiScan"

        if fmt == "ics":
            content = export_ics(
                profile.courses,
                period_times=profile.period_times or settings.get("period_times"),
                week1_monday=profile.week1_monday,
            )
            return content, f"{safe_name}_LichHoc.ics", "text/calendar; charset=utf-8"
        if fmt == "csv":
            content = export_csv(profile.courses)
            return content, f"{safe_name}_LichHoc.csv", "text/csv; charset=utf-8"
        if fmt == "json":
            content = export_json(profile)
            return content, f"{safe_name}_Backup.json", "application/json; charset=utf-8"
        raise ValueError(f"Định dạng xuất không hợp lệ: {fmt}")
