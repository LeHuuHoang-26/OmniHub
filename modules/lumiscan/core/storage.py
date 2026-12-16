"""Local JSON storage for LumiScan with Smart Merge course accumulation."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from typing import Any

from core.paths import LUMI_DATA_DIR
from modules.lumiscan.core.models import CourseItem, DEFAULT_PERIOD_SLOTS, ScheduleProfile, Session
from modules.lumiscan.core.schedule_parser import format_sessions, format_weeks

DEFAULT_SETTINGS: dict[str, Any] = {
    "theme": "light",
    "show_sunday": False,
    "timetable_fit": True,
    "active_profile_id": "default",
    "ui_scale": 1.0,
    "notify_enabled": True,
    "notify_lead_minutes": 15,
    "period_times": DEFAULT_PERIOD_SLOTS,
}


def _merge_sessions(existing: list[Session], incoming: list[Session]) -> list[Session]:
    merged: list[Session] = []
    seen: set[tuple[int, int, int, str]] = set()
    for s in list(existing) + list(incoming):
        key = (int(s.day), int(s.start_period), int(s.end_period), (s.room or "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        merged.append(
            Session(
                day=int(s.day),
                start_period=int(s.start_period),
                end_period=int(s.end_period),
                room=(s.room or "").strip(),
            )
        )
    merged.sort(key=lambda s: (s.day, s.start_period, s.end_period, s.room))
    return merged


def smart_merge_course_pair(existing: CourseItem, incoming: CourseItem) -> CourseItem:
    """Merge an incoming course into an existing course with the same code without losing data."""
    merged_sessions = _merge_sessions(existing.sessions, incoming.sessions)
    merged_weeks = sorted(set(existing.weeks) | set(incoming.weeks))

    # Prefer Excel authoritative fields when available, otherwise keep existing & fill missing
    incoming_is_excel = incoming.source == "excel"
    existing_is_excel = existing.source == "excel"

    if incoming_is_excel and not existing_is_excel:
        name = incoming.name.strip() or existing.name
        lecturer = incoming.lecturer.strip() or existing.lecturer
        credits = incoming.credits if incoming.credits is not None else existing.credits
        class_group = incoming.class_group.strip() or existing.class_group
        max_students = incoming.max_students if incoming.max_students is not None else existing.max_students
    else:
        name = existing.name.strip() or incoming.name
        lecturer = existing.lecturer.strip() or incoming.lecturer
        credits = existing.credits if existing.credits is not None else incoming.credits
        class_group = existing.class_group.strip() or incoming.class_group
        max_students = existing.max_students if existing.max_students is not None else incoming.max_students

    if existing.source == incoming.source:
        merged_source = existing.source
    else:
        merged_source = "merged"

    # Drop OCR warnings if an Excel record supplied clean metadata
    if incoming_is_excel:
        warnings = [w for w in incoming.warnings if w]
    else:
        warnings = list(dict.fromkeys([*existing.warnings, *incoming.warnings]))

    schedule_raw = format_sessions(merged_sessions) if merged_sessions else (existing.schedule_raw or incoming.schedule_raw)
    weeks_raw = format_weeks(merged_weeks) if merged_weeks else (existing.weeks_raw or incoming.weeks_raw)

    return CourseItem(
        id=existing.id,
        code=existing.code or incoming.code,
        name=name,
        credits=credits,
        lecturer=lecturer,
        sessions=merged_sessions,
        weeks=merged_weeks,
        weeks_raw=weeks_raw,
        schedule_raw=schedule_raw,
        class_group=class_group,
        max_students=max_students,
        color=existing.color or incoming.color,
        source=merged_source,
        confidence=max(float(existing.confidence), float(incoming.confidence)),
        warnings=warnings,
    )


class LocalStorage:
    def __init__(self, base_dir: str | None = None) -> None:
        self.base_dir = base_dir or str(LUMI_DATA_DIR.parent)
        self.data_dir = str(LUMI_DATA_DIR) if base_dir is None else os.path.join(base_dir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.data_file = os.path.join(self.data_dir, "lumiscan_data.json")
        self.settings_file = os.path.join(self.data_dir, "settings.json")

    def _atomic_write_json(self, target_path: str, payload: Any) -> None:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".tmp_", suffix=".json", dir=os.path.dirname(target_path)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, target_path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def load_settings(self) -> dict[str, Any]:
        if not os.path.exists(self.settings_file):
            settings = json.loads(json.dumps(DEFAULT_SETTINGS))
            self.save_settings(settings)
            return settings
        try:
            with open(self.settings_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
        merged = json.loads(json.dumps(DEFAULT_SETTINGS))
        if isinstance(raw, dict):
            for k in ("theme", "show_sunday", "timetable_fit", "active_profile_id"):
                if k in raw:
                    merged[k] = raw[k]
            if "ui_scale" in raw:
                try:
                    val = round(float(raw["ui_scale"]), 2)
                    merged["ui_scale"] = max(0.85, min(1.2, val))
                except (TypeError, ValueError):
                    pass
            if isinstance(raw.get("period_times"), list) and len(raw["period_times"]) >= 10:
                merged["period_times"] = raw["period_times"]
        return merged

    def save_settings(self, settings: dict[str, Any]) -> None:
        self._atomic_write_json(self.settings_file, settings)

    def load_profiles(self) -> list[ScheduleProfile]:
        if not os.path.exists(self.data_file):
            default_profile = ScheduleProfile(
                id="default",
                name="Học kỳ hiện tại",
                week1_monday="",
                courses=[],
            )
            self.save_profiles([default_profile])
            return [default_profile]
        try:
            with open(self.data_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            profiles = [ScheduleProfile.from_dict(p) for p in raw.get("profiles", [])]
            if profiles:
                return profiles
        except Exception:
            pass
        fallback = ScheduleProfile(id="default", name="Học kỳ hiện tại", week1_monday="", courses=[])
        self.save_profiles([fallback])
        return [fallback]

    def save_profiles(self, profiles: list[ScheduleProfile]) -> None:
        payload = {"version": 1, "profiles": [p.to_dict() for p in profiles]}
        self._atomic_write_json(self.data_file, payload)

    def get_profile(self, profiles: list[ScheduleProfile], profile_id: str) -> ScheduleProfile:
        for p in profiles:
            if p.id == profile_id:
                return p
        return profiles[0]

    def create_profile(
        self,
        name: str,
        week1_monday: str = "",
        anchor_week: int = 1,
        period_times: list[dict[str, Any]] | None = None,
    ) -> tuple[list[ScheduleProfile], ScheduleProfile]:
        profiles = self.load_profiles()
        new_p = ScheduleProfile(
            id=f"sem_{uuid.uuid4().hex[:8]}",
            name=(name or "Học kỳ mới").strip(),
            week1_monday=(week1_monday or "").strip(),
            anchor_week=max(1, int(anchor_week or 1)),
            period_times=list(period_times or []),
            courses=[],
        )
        profiles.append(new_p)
        self.save_profiles(profiles)
        return profiles, new_p

    def merge_courses(
        self,
        profile_id: str,
        incoming: list[CourseItem],
        mode: str = "smart_merge",
    ) -> list[ScheduleProfile]:
        """Merge incoming courses into profile.

        Modes:
        - smart_merge (default): accumulate distinct codes; union sessions/weeks & enrich metadata on matching codes.
        - append: accumulate everything separately without merging matching codes.
        - replace: replace the profile's courses completely.
        """
        profiles = self.load_profiles()
        target = self.get_profile(profiles, profile_id)
        normalized_mode = (mode or "smart_merge").lower()

        if normalized_mode == "replace":
            target.courses = list(incoming)
        elif normalized_mode == "append":
            existing_ids = {c.id for c in target.courses}
            for item in incoming:
                if not item.id or item.id in existing_ids:
                    item.id = f"crs_{uuid.uuid4().hex[:8]}"
                existing_ids.add(item.id)
                target.courses.append(item)
        else:
            by_code: dict[str, int] = {
                c.code.strip().lower(): idx
                for idx, c in enumerate(target.courses)
                if c.code.strip()
            }
            existing_ids = {c.id for c in target.courses}
            for item in incoming:
                key = item.code.strip().lower()
                if key and key in by_code:
                    idx = by_code[key]
                    target.courses[idx] = smart_merge_course_pair(target.courses[idx], item)
                else:
                    if not item.id or item.id in existing_ids:
                        item.id = f"crs_{uuid.uuid4().hex[:8]}"
                    existing_ids.add(item.id)
                    target.courses.append(item)
                    if key:
                        by_code[key] = len(target.courses) - 1

        self.save_profiles(profiles)
        return profiles
