from __future__ import annotations

import csv
import datetime as dt
import io
import json
import uuid
from typing import Any

from modules.lumiscan.core.models import CourseItem, DAY_LABELS, DEFAULT_PERIOD_SLOTS, ScheduleProfile
from modules.lumiscan.core.schedule_parser import format_sessions, format_weeks


def _escape_ics(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _period_time_map(period_times: list[dict[str, Any]] | None) -> dict[int, tuple[str, str]]:
    slots = period_times or DEFAULT_PERIOD_SLOTS
    mapping: dict[int, tuple[str, str]] = {}
    for item in slots:
        try:
            p = int(item["period"])
            mapping[p] = (str(item["start"]), str(item["end"]))
        except (KeyError, TypeError, ValueError):
            continue
    return mapping


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    parts = hhmm.strip().split(":")
    return int(parts[0]), int(parts[1])


def export_ics(
    courses: list[CourseItem],
    period_times: list[dict[str, Any]] | None = None,
    week1_monday: str = "",
) -> str:
    """
    Generate RFC 5545 .ics calendar file.
    Each session + each week in course.weeks produces an exact calendar event so holiday gaps
    like '22-25;29-40' are respected accurately.
    """
    if week1_monday:
        try:
            base_monday = dt.date.fromisoformat(week1_monday.strip())
        except ValueError:
            base_monday = None
    else:
        base_monday = None

    if base_monday is None:
        today = dt.date.today()
        base_monday = today - dt.timedelta(days=today.weekday())

    pmap = _period_time_map(period_times)
    now_utc = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//LumiScan//University Timetable//VI",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:LumiScan - Lịch học",
        "X-WR-TIMEZONE:Asia/Ho_Chi_Minh",
    ]

    for course in courses:
        weeks = sorted({w for w in course.weeks if w >= 1})
        if not weeks:
            weeks = [1]
        for sess in course.sessions:
            start_hhmm = pmap.get(sess.start_period, ("07:00", "07:50"))[0]
            end_hhmm = pmap.get(sess.end_period, ("07:00", "07:50"))[1]
            sh, sm = _parse_hhmm(start_hhmm)
            eh, em = _parse_hhmm(end_hhmm)
            day_offset = max(0, min(6, sess.day - 2))

            for w in weeks:
                event_date = base_monday + dt.timedelta(days=(w - 1) * 7 + day_offset)
                dt_start = dt.datetime.combine(event_date, dt.time(sh, sm))
                dt_end = dt.datetime.combine(event_date, dt.time(eh, em))
                uid = f"{uuid.uuid4().hex}@lumiscan.local"
                summary = f"{course.name}" + (f" ({sess.room})" if sess.room else "")
                desc_parts = [
                    f"Mã LHP: {course.code}" if course.code else "",
                    f"Tiết: {sess.start_period}-{sess.end_period}",
                    f"Tuần: {w} ({course.weeks_raw or format_weeks(course.weeks)})",
                    f"Giảng viên: {course.lecturer}" if course.lecturer else "",
                    f"Số TC: {course.credits:g}" if course.credits is not None else "",
                ]
                desc = "\n".join(p for p in desc_parts if p)

                lines.extend([
                    "BEGIN:VEVENT",
                    f"UID:{uid}",
                    f"DTSTAMP:{now_utc}",
                    f"DTSTART;TZID=Asia/Ho_Chi_Minh:{dt_start.strftime('%Y%m%dT%H%M%S')}",
                    f"DTEND;TZID=Asia/Ho_Chi_Minh:{dt_end.strftime('%Y%m%dT%H%M%S')}",
                    f"SUMMARY:{_escape_ics(summary)}",
                    f"LOCATION:{_escape_ics(sess.room)}",
                    f"DESCRIPTION:{_escape_ics(desc)}",
                    "END:VEVENT",
                ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def export_csv(courses: list[CourseItem]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Mã lớp học phần",
        "Tên lớp học phần",
        "Số TC",
        "Giảng viên",
        "Thời khóa biểu",
        "Tuần học",
        "Ký hiệu học phần",
    ])
    for c in courses:
        writer.writerow([
            c.code,
            c.name,
            "" if c.credits is None else f"{c.credits:g}",
            c.lecturer,
            format_sessions(c.sessions) or c.schedule_raw,
            c.weeks_raw or format_weeks(c.weeks),
            c.class_group,
        ])
    return "\ufeff" + buf.getvalue()


def export_json(profile: ScheduleProfile) -> str:
    return json.dumps(profile.to_dict(), ensure_ascii=False, indent=2)
