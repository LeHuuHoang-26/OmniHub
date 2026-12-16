from __future__ import annotations

from dataclasses import asdict, dataclass, field
import datetime as dt
import hashlib
import re
from typing import Any


COURSE_COLORS: list[str] = [
    "#E58B73",  # Peach Coral
    "#6FAAD8",  # Sky Pastel
    "#64B59A",  # Mint Sage
    "#9B8AD8",  # Lavender Mist
    "#DFA85A",  # Honey Butter
    "#DF85A5",  # Soft Rose
    "#5EB5B2",  # Seafoam
    "#7E93DF",  # Periwinkle
    "#8CB872",  # Pistachio
    "#E49B6B",  # Dusty Apricot
    "#C58AD4",  # Lilac Blush
    "#D47E8E",  # Berry Cream
]


DEFAULT_PERIOD_SLOTS: list[dict[str, Any]] = [
    {"period": 1, "start": "07:00", "end": "07:50"},
    {"period": 2, "start": "08:00", "end": "08:50"},
    {"period": 3, "start": "09:00", "end": "09:50"},
    {"period": 4, "start": "10:00", "end": "10:50"},
    {"period": 5, "start": "11:00", "end": "11:50"},
    {"period": 6, "start": "12:30", "end": "13:20"},
    {"period": 7, "start": "13:30", "end": "14:20"},
    {"period": 8, "start": "14:30", "end": "15:20"},
    {"period": 9, "start": "15:30", "end": "16:20"},
    {"period": 10, "start": "16:30", "end": "17:20"},
    {"period": 11, "start": "17:30", "end": "18:20"},
    {"period": 12, "start": "18:30", "end": "19:20"},
    {"period": 13, "start": "19:30", "end": "20:20"},
]


DAY_LABELS: dict[int, str] = {
    2: "Thứ 2",
    3: "Thứ 3",
    4: "Thứ 4",
    5: "Thứ 5",
    6: "Thứ 6",
    7: "Thứ 7",
    8: "Chủ nhật",
}


def pick_course_color(key: str) -> str:
    """Deterministically assign a pleasant color based on course code or name."""
    norm = (key or "course").strip().lower().encode("utf-8")
    digest = hashlib.md5(norm).hexdigest()
    idx = int(digest[:8], 16) % len(COURSE_COLORS)
    return COURSE_COLORS[idx]


@dataclass
class Session:
    day: int  # 2=Mon .. 7=Sat, 8=Sun
    start_period: int
    end_period: int
    room: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Session":
        day = int(data.get("day", 2))
        sp = int(data.get("start_period", 1))
        ep = int(data.get("end_period", sp))
        if ep < sp:
            sp, ep = ep, sp
        return cls(
            day=day,
            start_period=sp,
            end_period=ep,
            room=str(data.get("room", "") or "").strip(),
        )


@dataclass
class CourseItem:
    id: str
    code: str
    name: str
    credits: float | None = None
    lecturer: str = ""
    sessions: list[Session] = field(default_factory=list)
    weeks: list[int] = field(default_factory=list)
    weeks_raw: str = ""
    schedule_raw: str = ""
    class_group: str = ""
    max_students: int | None = None
    color: str = ""
    source: str = "manual"
    confidence: float = 1.0
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.color:
            self.color = pick_course_color(self.code or self.name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "credits": self.credits,
            "lecturer": self.lecturer,
            "sessions": [s.to_dict() for s in self.sessions],
            "weeks": list(self.weeks),
            "weeks_raw": self.weeks_raw,
            "schedule_raw": self.schedule_raw,
            "class_group": self.class_group,
            "max_students": self.max_students,
            "color": self.color,
            "source": self.source,
            "confidence": round(float(self.confidence), 3),
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CourseItem":
        raw_sessions = data.get("sessions") or []
        sessions = [
            s if isinstance(s, Session) else Session.from_dict(s)
            for s in raw_sessions
        ]
        raw_credits = data.get("credits")
        credits: float | None = None
        if raw_credits not in (None, ""):
            try:
                credits = float(raw_credits)
            except (TypeError, ValueError):
                credits = None

        raw_max = data.get("max_students")
        max_students: int | None = None
        if raw_max not in (None, ""):
            try:
                max_students = int(raw_max)
            except (TypeError, ValueError):
                max_students = None

        return cls(
            id=str(data.get("id", "")),
            code=str(data.get("code", "") or "").strip(),
            name=str(data.get("name", "") or "").strip(),
            credits=credits,
            lecturer=str(data.get("lecturer", "") or "").strip(),
            sessions=sessions,
            weeks=[int(w) for w in (data.get("weeks") or [])],
            weeks_raw=str(data.get("weeks_raw", "") or "").strip(),
            schedule_raw=str(data.get("schedule_raw", "") or "").strip(),
            class_group=str(data.get("class_group", "") or "").strip(),
            max_students=max_students,
            color=str(data.get("color", "") or "").strip(),
            source=str(data.get("source", "manual") or "manual"),
            confidence=float(data.get("confidence", 1.0)),
            warnings=[str(w) for w in (data.get("warnings") or [])],
        )


def _parse_hhmm_minutes(hhmm: str) -> int | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(hhmm or "").strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def normalize_to_monday(date_str: str) -> str:
    """Parse YYYY-MM-DD and snap it to the Monday of that week."""
    raw = str(date_str or "").strip()
    if not raw:
        return ""
    try:
        d = dt.date.fromisoformat(raw)
    except ValueError:
        return ""
    monday = d - dt.timedelta(days=d.weekday())
    return monday.isoformat()


def compute_week1_monday(anchor_date: str, anchor_week: int = 1) -> str:
    """Given any date inside anchor_week (1-based), compute Monday of Week 1."""
    mon_str = normalize_to_monday(anchor_date)
    if not mon_str:
        return ""
    w = max(1, int(anchor_week or 1))
    mon = dt.date.fromisoformat(mon_str)
    return (mon - dt.timedelta(days=(w - 1) * 7)).isoformat()


def _sanitize_period_times(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            period = int(item.get("period", 0))
        except (TypeError, ValueError):
            continue
        if not (1 <= period <= 15):
            continue
        start = str(item.get("start", "") or "").strip()
        end = str(item.get("end", "") or "").strip()
        if _parse_hhmm_minutes(start) is None or _parse_hhmm_minutes(end) is None:
            continue
        cleaned.append({"period": period, "start": start, "end": end})
    cleaned.sort(key=lambda x: x["period"])
    return cleaned


def compute_semester_time_info(
    profile: "ScheduleProfile",
    fallback_period_times: list[dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compute live clock, semester date boundaries, current week, and active/next class."""
    now_dt = now or dt.datetime.now()
    today = now_dt.date()
    today_day_num = 8 if today.weekday() == 6 else today.weekday() + 2
    now_min = now_dt.hour * 60 + now_dt.minute

    course_weeks = sorted({int(w) for c in profile.courses for w in (c.weeks or []) if int(w) >= 1})
    min_week = course_weeks[0] if course_weeks else 1
    max_week = course_weeks[-1] if course_weeks else 16
    anchor_week = max(1, int(profile.anchor_week or min_week or 1))

    week1_monday = normalize_to_monday(profile.week1_monday)
    eff_periods = list(profile.period_times) if profile.period_times else list(fallback_period_times or DEFAULT_PERIOD_SLOTS)

    pmap: dict[int, tuple[str, str, int, int]] = {}
    for item in eff_periods:
        try:
            p = int(item.get("period", 0))
            st = str(item.get("start", "")).strip()
            en = str(item.get("end", "")).strip()
            s_min = _parse_hhmm_minutes(st)
            e_min = _parse_hhmm_minutes(en)
            if p >= 1 and s_min is not None and e_min is not None:
                pmap[p] = (st, en, s_min, e_min)
        except Exception:
            continue

    configured = bool(week1_monday)
    start_date_str = ""
    end_date_str = ""
    start_date_display = ""
    end_date_display = ""
    anchor_monday = ""
    current_week: int | None = None
    days_until_start: int | None = None
    days_since_end: int | None = None

    if configured:
        w1 = dt.date.fromisoformat(week1_monday)
        start_date = w1 + dt.timedelta(days=(min_week - 1) * 7)
        end_date = w1 + dt.timedelta(days=(max_week - 1) * 7 + 6)
        start_date_str = start_date.isoformat()
        end_date_str = end_date.isoformat()
        start_date_display = start_date.strftime("%d/%m/%Y")
        end_date_display = end_date.strftime("%d/%m/%Y")
        anchor_monday = (w1 + dt.timedelta(days=(anchor_week - 1) * 7)).isoformat()
        current_week = ((today - w1).days // 7) + 1
        if today < start_date:
            status = "upcoming"
            days_until_start = (start_date - today).days
        elif today > end_date:
            status = "ended"
            days_since_end = (today - end_date).days
        elif course_weeks and current_week not in course_weeks:
            status = "break"
        else:
            status = "active"
    else:
        status = "unconfigured"

    current_period: int | None = None
    for p in sorted(pmap):
        _, _, s_min, e_min = pmap[p]
        if s_min <= now_min <= e_min:
            current_period = p
            break

    active_session: dict[str, Any] | None = None
    next_session: dict[str, Any] | None = None
    can_evaluate_today = (status == "active") if configured else (len(course_weeks) == 0)

    if can_evaluate_today:
        applicable_courses = [
            c
            for c in profile.courses
            if (not configured or not c.weeks or (current_week is not None and current_week in c.weeks))
        ]
        today_sessions: list[tuple[int, int, str, str, CourseItem, Session]] = []
        for c in applicable_courses:
            for s in c.sessions:
                if int(s.day) != today_day_num:
                    continue
                st_slot = pmap.get(int(s.start_period))
                en_slot = pmap.get(int(s.end_period))
                if not st_slot or not en_slot:
                    continue
                today_sessions.append((st_slot[2], en_slot[3], st_slot[0], en_slot[1], c, s))
        today_sessions.sort(key=lambda x: (x[0], x[1]))

        for s_min, e_min, st_str, en_str, c, s in today_sessions:
            if s_min <= now_min <= e_min and active_session is None:
                active_session = {
                    "course_id": c.id,
                    "course_name": c.name,
                    "room": s.room,
                    "start_period": s.start_period,
                    "end_period": s.end_period,
                    "start_time": st_str,
                    "end_time": en_str,
                    "minutes_left": e_min - now_min,
                }
            elif s_min > now_min and next_session is None:
                next_session = {
                    "course_id": c.id,
                    "course_name": c.name,
                    "room": s.room,
                    "start_period": s.start_period,
                    "end_period": s.end_period,
                    "start_time": st_str,
                    "end_time": en_str,
                    "minutes_until": s_min - now_min,
                }

    return {
        "now": {
            "iso": now_dt.isoformat(timespec="seconds"),
            "date": today.isoformat(),
            "date_display": today.strftime("%d/%m/%Y"),
            "time": now_dt.strftime("%H:%M:%S"),
            "day_num": today_day_num,
            "day_label": DAY_LABELS.get(today_day_num, ""),
        },
        "configured": configured,
        "week1_monday": week1_monday,
        "anchor_week": anchor_week,
        "anchor_monday": anchor_monday,
        "min_week": min_week,
        "max_week": max_week,
        "study_week_count": len(course_weeks),
        "start_date": start_date_str,
        "end_date": end_date_str,
        "start_date_display": start_date_display,
        "end_date_display": end_date_display,
        "current_week": current_week,
        "status": status,
        "days_until_start": days_until_start,
        "days_since_end": days_since_end,
        "current_period": current_period,
        "can_evaluate_today": can_evaluate_today,
        "active_session": active_session,
        "next_session": next_session,
        "uses_custom_periods": bool(profile.period_times),
        "effective_period_times": eff_periods,
    }


@dataclass
class ScheduleProfile:
    id: str
    name: str
    week1_monday: str = ""  # YYYY-MM-DD
    anchor_week: int = 1
    period_times: list[dict[str, Any]] = field(default_factory=list)
    courses: list[CourseItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "week1_monday": self.week1_monday,
            "anchor_week": max(1, int(self.anchor_week or 1)),
            "period_times": list(self.period_times),
            "courses": [c.to_dict() for c in self.courses],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduleProfile":
        try:
            anchor_w = max(1, int(data.get("anchor_week") or 1))
        except (TypeError, ValueError):
            anchor_w = 1
        return cls(
            id=str(data.get("id", "default")),
            name=str(data.get("name", "Học kỳ hiện tại")),
            week1_monday=str(data.get("week1_monday", "") or ""),
            anchor_week=anchor_w,
            period_times=_sanitize_period_times(data.get("period_times")),
            courses=[CourseItem.from_dict(c) for c in (data.get("courses") or [])],
        )
