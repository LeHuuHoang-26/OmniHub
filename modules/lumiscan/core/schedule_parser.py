from __future__ import annotations

import re
import unicodedata
from typing import Any

from modules.lumiscan.core.models import CourseItem, DAY_LABELS, Session


def strip_accents(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_header(text: str) -> str:
    s = strip_accents(str(text or "")).lower()
    s = re.sub(r"[*:\s._\-/()]+", " ", s).strip()
    return s


def _clean_digit_token(token: str) -> str:
    """Fix common OCR confusions inside numeric tokens."""
    t = str(token or "").strip()
    trans = str.maketrans({
        "O": "0",
        "o": "0",
        "Q": "0",
        "l": "1",
        "I": "1",
        "|": "1",
        "S": "5",
        "s": "5",
        "B": "8",
        "Z": "2",
        "z": "2",
    })
    return t.translate(trans)


def parse_weeks(text: str) -> list[int]:
    """Parse week expressions like '1-16', '22-25;29-40', '25-25;29-30', '1,3,5'."""
    raw = str(text or "").strip()
    if not raw:
        return []
    cleaned = _clean_digit_token(raw)
    # Normalize separators to semicolon
    cleaned = re.sub(r"[,:|/\s]+", ";", cleaned)
    cleaned = re.sub(r"[–—−_~]+", "-", cleaned)

    weeks: set[int] = set()
    for part in cleaned.split(";"):
        part = part.strip()
        if not part:
            continue
        m_range = re.match(r"^(\d{1,2})-(\d{1,2})$", part)
        if m_range:
            a, b = int(m_range.group(1)), int(m_range.group(2))
            if a > b:
                a, b = b, a
            if 1 <= a <= 60 and 1 <= b <= 60:
                weeks.update(range(a, b + 1))
            continue
        m_single = re.match(r"^(\d{1,2})$", part)
        if m_single:
            w = int(m_single.group(1))
            if 1 <= w <= 60:
                weeks.add(w)
            continue
        # Fallback: extract any range or number inside noisy token
        for a_s, b_s in re.findall(r"(\d{1,2})-(\d{1,2})", part):
            a, b = int(a_s), int(b_s)
            if a > b:
                a, b = b, a
            if 1 <= a <= 60 and 1 <= b <= 60:
                weeks.update(range(a, b + 1))

    return sorted(weeks)


def format_weeks(weeks: list[int]) -> str:
    """Compact sorted week numbers into DUT format like '22-25;29-40'."""
    if not weeks:
        return ""
    uniq = sorted({int(w) for w in weeks if 1 <= int(w) <= 60})
    if not uniq:
        return ""
    ranges: list[str] = []
    start = prev = uniq[0]
    for w in uniq[1:]:
        if w == prev + 1:
            prev = w
        else:
            ranges.append(f"{start}-{prev}" if start != prev else f"{start}-{prev}")
            start = prev = w
    ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
    # Keep single-week range consistent with DUT format if multiple segments
    return ";".join(ranges)


def _clean_room(room: str) -> str:
    r = str(room or "").strip()
    r = r.strip("/\\;,: ")
    r = re.sub(r"[/\\]+$", "", r).strip()
    # Fix common OCR confusion in DUT building prefixes (e.g. '8102' -> 'B102', '8303' -> 'B303')
    m_b = re.match(r"^8(\d{3}(?:[A-Za-z0-9.]*)?)$", r)
    if m_b:
        r = "B" + m_b.group(1)
    return r


def _parse_period_pair(text: str) -> tuple[int, int] | None:
    s = _clean_digit_token(text)
    s = re.sub(r"[–—−_~]+", "-", s)
    m = re.search(r"(\d{1,2})\s*-\s*(\d{1,2})", s)
    if m:
        sp, ep = int(m.group(1)), int(m.group(2))
        if 1 <= sp <= 16 and 1 <= ep <= 16:
            if ep < sp:
                sp, ep = ep, sp
            return sp, ep
    m1 = re.search(r"(\d{1,2})", s)
    if m1:
        p = int(m1.group(1))
        if 1 <= p <= 16:
            return p, p
    return None


def _parse_day_token(token: str) -> int | None:
    s = strip_accents(str(token or "")).lower().strip()
    s = re.sub(r"\s+", " ", s)
    if "cn" in s or "chu nhat" in s or "chunhat" in s:
        return 8
    # Handle OCR variants of "Thứ N" like "Thu 7", "1hu 2", "Th 6", "T2"
    m = re.search(r"(?:th[uứ]?|1hu|t)\s*([2-8])", s)
    if m:
        return int(m.group(1))
    m_digit = re.search(r"\b([2-8])\b", s)
    if m_digit:
        return int(m_digit.group(1))
    return None


def parse_dut_excel_schedule(text: str) -> list[Session]:
    """
    Parse DUT Excel 7-slot semicolon format:
      index 0 -> Thứ 2 (day=2)
      ...
      index 5 -> Thứ 7 (day=7)
      index 6 -> Chủ nhật (day=8)
    Examples:
      '6-7,B102;;;;;;' -> [Session(2, 6, 7, 'B102')]
      ';;;;;;1-5,I104' -> [Session(8, 1, 5, 'I104')]
      '9-10,C5.105;;2-3,C5.105;9-10,C5.105;9-10,C5.105;;' -> 4 sessions
      ';;;;;1-4,M204/;' -> [Session(7, 1, 4, 'M204')]
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    # If text uses explicit 'Thứ' wording instead of 7-slot semicolons
    if "th" in strip_accents(raw).lower() or "cn" in strip_accents(raw).lower():
        if ";" not in raw or re.search(r"th[uư]?\s*[2-8]", strip_accents(raw).lower()):
            parsed_text = parse_dut_text_schedule(raw)
            if parsed_text:
                return parsed_text

    parts = raw.split(";")
    sessions: list[Session] = []
    for idx, slot in enumerate(parts[:7]):
        slot = slot.strip()
        if not slot:
            continue
        day = idx + 2  # 0->2 .. 6->8
        # Usually '1-3,H308' or multiple entries separated by '/' or '&'
        sub_items = [x.strip() for x in re.split(r"\s*[|]\s*", slot) if x.strip()]
        for item in sub_items:
            if "," in item:
                p_part, r_part = item.split(",", 1)
            else:
                m = re.match(r"^\s*(\d{1,2}\s*-\s*\d{1,2})\s+(.+)$", item)
                if m:
                    p_part, r_part = m.group(1), m.group(2)
                else:
                    p_part, r_part = item, ""
            periods = _parse_period_pair(p_part)
            if not periods:
                continue
            sp, ep = periods
            room = _clean_room(r_part)
            sessions.append(Session(day=day, start_period=sp, end_period=ep, room=room))
    return sessions


def parse_dut_text_schedule(text: str) -> list[Session]:
    """
    Parse DUT portal text schedule formats:
      Format 1: 'Thứ 7,1-2,H302'
      Format 2: 'Thứ 2: 6-7,B102'
      Also supports multiple sessions separated by ';', '|', or newline,
      and Sunday ('CN', 'Chủ nhật').
    """
    raw = str(text or "").strip()
    if not raw:
        return []

    # Detect 7-slot Excel format if >= 4 semicolons and no 'Thứ'/'CN'
    norm = strip_accents(raw).lower()
    if raw.count(";") >= 4 and "thu" not in norm and "cn" not in norm:
        return parse_dut_excel_schedule(raw)

    chunks = [c.strip() for c in re.split(r"[;\n|]+", raw) if c.strip()]
    sessions: list[Session] = []

    for chunk in chunks:
        # Normalize common OCR dot-for-comma mistakes like 'Thứ 5: 1-5.GDTC' -> '1-5,GDTC'
        # while keeping decimal dots in room names like 'C3.304', 'E2.403', 'C1.202'.
        c = chunk.strip()
        c = re.sub(r"[–—−_~]+", "-", c)

        # Pattern A: '<day>[:, .]+<p1>-<p2>[,.;:\s]+<room>'
        m = re.match(
            r"^\s*(.+?)\s*[:,.]\s*(\d{1,2}\s*-\s*\d{1,2})\s*[,.;:\s]\s*(.+?)\s*$",
            c,
        )
        if not m:
            # Pattern B (no room): '<day>[:, .]+<p1>-<p2>'
            m2 = re.match(r"^\s*(.+?)\s*[:,.]\s*(\d{1,2}\s*-\s*\d{1,2})\s*$", c)
            if m2:
                day = _parse_day_token(m2.group(1))
                periods = _parse_period_pair(m2.group(2))
                if day and periods:
                    sessions.append(Session(day=day, start_period=periods[0], end_period=periods[1], room=""))
                continue
            # Pattern C (noisy OCR without comma before room, e.g. 'Thu 7 1-2 H302' or 'Thứ 7,1-2,H302')
            m3 = re.search(
                r"(?:th[uứ\s]*|1hu\s*|t|cn|ch[uủ]\s*nh[aậ]t)\s*([2-8])?[^0-9]*?(\d{1,2}\s*-\s*\d{1,2})\s*[,.;:\s]*([A-Za-z0-9.\-]+)?",
                strip_accents(c),
                flags=re.IGNORECASE,
            )
            if m3:
                day_tok = m3.group(1) or ("cn" if "cn" in strip_accents(c).lower() or "chu" in strip_accents(c).lower() else "")
                day = _parse_day_token(day_tok)
                periods = _parse_period_pair(m3.group(2))
                room = _clean_room(m3.group(3) or "")
                if day and periods:
                    sessions.append(Session(day=day, start_period=periods[0], end_period=periods[1], room=room))
            continue

        day_raw, period_raw, room_raw = m.group(1), m.group(2), m.group(3)
        day = _parse_day_token(day_raw)
        periods = _parse_period_pair(period_raw)
        if day and periods:
            sessions.append(
                Session(
                    day=day,
                    start_period=periods[0],
                    end_period=periods[1],
                    room=_clean_room(room_raw),
                )
            )

    return sessions


def format_sessions(sessions: list[Session]) -> str:
    if not sessions:
        return ""
    parts: list[str] = []
    for s in sessions:
        day_str = DAY_LABELS.get(s.day, f"Thứ {s.day}")
        if s.room:
            parts.append(f"{day_str}: {s.start_period}-{s.end_period},{s.room}")
        else:
            parts.append(f"{day_str}: {s.start_period}-{s.end_period}")
    return "; ".join(parts)


def detect_conflicts(courses: list[CourseItem]) -> list[dict[str, Any]]:
    """Detect schedule conflicts across courses considering weekday, period range, and active weeks."""
    conflicts: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, int]] = set()

    n = len(courses)
    for i in range(n):
        c1 = courses[i]
        w1 = set(c1.weeks)
        for j in range(i + 1, n):
            c2 = courses[j]
            w2 = set(c2.weeks)
            # If both specify weeks, they only conflict if they share at least one week.
            if w1 and w2:
                shared_weeks = sorted(w1.intersection(w2))
                if not shared_weeks:
                    continue
            else:
                shared_weeks = []

            for s1 in c1.sessions:
                for s2 in c2.sessions:
                    if s1.day != s2.day:
                        continue
                    overlap_start = max(s1.start_period, s2.start_period)
                    overlap_end = min(s1.end_period, s2.end_period)
                    if overlap_start <= overlap_end:
                        key = tuple(sorted([c1.id, c2.id])) + (s1.day,)
                        if key in seen_pairs:
                            continue
                        seen_pairs.add(key)  # type: ignore[arg-type]
                        conflicts.append({
                            "course_a_id": c1.id,
                            "course_a_name": c1.name,
                            "course_a_code": c1.code,
                            "course_b_id": c2.id,
                            "course_b_name": c2.name,
                            "course_b_code": c2.code,
                            "day": s1.day,
                            "day_label": DAY_LABELS.get(s1.day, f"Thứ {s1.day}"),
                            "overlap_periods": f"{overlap_start}-{overlap_end}" if overlap_start != overlap_end else str(overlap_start),
                            "shared_weeks": format_weeks(shared_weeks) if shared_weeks else "Tất cả tuần",
                        })
    return conflicts
