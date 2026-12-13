from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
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


@dataclass
class ScheduleProfile:
    id: str
    name: str
    week1_monday: str = ""  # YYYY-MM-DD
    courses: list[CourseItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "week1_monday": self.week1_monday,
            "courses": [c.to_dict() for c in self.courses],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduleProfile":
        return cls(
            id=str(data.get("id", "default")),
            name=str(data.get("name", "Học kỳ hiện tại")),
            week1_monday=str(data.get("week1_monday", "") or ""),
            courses=[CourseItem.from_dict(c) for c in (data.get("courses") or [])],
        )
