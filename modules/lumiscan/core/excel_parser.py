from __future__ import annotations

import csv
import os
import uuid
from typing import Any

from modules.lumiscan.core.models import CourseItem, pick_course_color
from modules.lumiscan.core.schedule_parser import (
    format_sessions,
    format_weeks,
    normalize_header,
    parse_dut_excel_schedule,
    parse_dut_text_schedule,
    parse_weeks,
)


HEADER_SYNONYMS: dict[str, set[str]] = {
    "code": {"ma lop hoc phan", "ma lhp", "ma hoc phan", "ma hp"},
    "name": {"ten lop hoc phan", "ten hoc phan", "ten mon hoc", "mon hoc"},
    "max_students": {"si so toi da", "si so"},
    "class_group": {"ky hieu hoc phan", "ky hieu", "nhom lop", "lop"},
    "lecturer": {"ma giang vien", "giang vien", "ten giang vien", "gv"},
    "schedule": {"thoi khoa bieu", "lich hoc", "tkb"},
    "weeks": {"tuan hoc", "tuan"},
    "group_code": {"nhom thoi khoa bieu", "nhom tkb"},
    "credits": {"so tc", "t chi", "so tin chi", "tin chi", "tc"},
}


def _map_headers(header_row: list[Any]) -> dict[str, int]:
    col_map: dict[str, int] = {}
    for idx, cell_val in enumerate(header_row):
        norm = normalize_header(str(cell_val or ""))
        if not norm:
            continue
        for field_name, aliases in HEADER_SYNONYMS.items():
            if field_name in col_map:
                continue
            if norm in aliases:
                col_map[field_name] = idx
                break
        # Soft substring fallback
        if "code" not in col_map and "ma lop" in norm:
            col_map["code"] = idx
        elif "name" not in col_map and "ten lop" in norm:
            col_map["name"] = idx
        elif "schedule" not in col_map and "thoi khoa bieu" in norm and "nhom" not in norm:
            col_map["schedule"] = idx
        elif "weeks" not in col_map and "tuan" in norm:
            col_map["weeks"] = idx
        elif "class_group" not in col_map and "ky hieu" in norm:
            col_map["class_group"] = idx
        elif "lecturer" not in col_map and "giang vien" in norm:
            col_map["lecturer"] = idx
    return col_map


def _row_to_course(row_vals: list[Any], col_map: dict[str, int], idx: int) -> CourseItem | None:
    def get_val(key: str) -> str:
        c_idx = col_map.get(key)
        if c_idx is None or c_idx >= len(row_vals):
            return ""
        v = row_vals[c_idx]
        return "" if v is None else str(v).strip()

    code = get_val("code")
    name = get_val("name")
    if not code and not name:
        return None

    schedule_raw = get_val("schedule")
    weeks_raw = get_val("weeks")
    lecturer = get_val("lecturer")
    class_group = get_val("class_group")
    max_students_raw = get_val("max_students")
    credits_raw = get_val("credits")

    sessions = parse_dut_excel_schedule(schedule_raw)
    if not sessions and schedule_raw:
        sessions = parse_dut_text_schedule(schedule_raw)

    weeks = parse_weeks(weeks_raw)
    if weeks and not weeks_raw:
        weeks_raw = format_weeks(weeks)

    credits: float | None = None
    if credits_raw:
        try:
            credits = float(credits_raw.replace(",", "."))
        except ValueError:
            credits = None

    max_students: int | None = None
    if max_students_raw:
        try:
            max_students = int(float(max_students_raw))
        except ValueError:
            max_students = None

    warnings: list[str] = []
    if schedule_raw and schedule_raw.replace(";", "").strip() and not sessions:
        warnings.append("Chưa tách được thứ/tiết từ cột Thời khóa biểu")

    return CourseItem(
        id=f"xl_{idx}_{uuid.uuid4().hex[:6]}",
        code=code,
        name=name,
        credits=credits,
        lecturer=lecturer,
        sessions=sessions,
        weeks=weeks,
        weeks_raw=weeks_raw,
        schedule_raw=format_sessions(sessions) if sessions else schedule_raw,
        class_group=class_group,
        max_students=max_students,
        color=pick_course_color(code or name),
        source="dut_excel",
        confidence=1.0 if not warnings else 0.7,
        warnings=warnings,
    )


def parse_excel_file(file_path: str, sheet_name: str | None = None) -> dict[str, Any]:
    """Parse DUT LopHocPhan .xlsx or .csv timetable catalog completely offline."""
    ext = os.path.splitext(file_path)[1].lower()
    courses: list[CourseItem] = []
    visible_sheets: list[str] = []
    selected_sheet = ""

    if ext == ".csv":
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = list(csv.reader(f))
        if not reader:
            raise ValueError("File CSV trống.")
        header_idx = 0
        col_map: dict[str, int] = {}
        for r_i, r in enumerate(reader[:15]):
            m = _map_headers(r)
            if "code" in m and "name" in m:
                header_idx = r_i
                col_map = m
                break
        if not col_map:
            raise ValueError("Không nhận diện được cột tiêu đề trong file CSV.")
        for i, row in enumerate(reader[header_idx + 1 :], start=1):
            item = _row_to_course(row, col_map, i)
            if item:
                courses.append(item)
        selected_sheet = os.path.basename(file_path)
        visible_sheets = [selected_sheet]
    else:
        import openpyxl

        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        try:
            visible_sheets = [
                ws.title for ws in wb.worksheets if getattr(ws, "sheet_state", "visible") == "visible"
            ]
            if not visible_sheets:
                visible_sheets = list(wb.sheetnames)
            selected_sheet = sheet_name if sheet_name in visible_sheets else visible_sheets[0]
            ws = wb[selected_sheet]

            col_map = {}
            header_found = False
            row_idx = 0
            for raw_row in ws.iter_rows(values_only=True):
                row_idx += 1
                row_vals = list(raw_row)
                if not header_found:
                    if row_idx > 20:
                        break
                    candidate = _map_headers(row_vals)
                    if "code" in candidate and "name" in candidate and "schedule" in candidate:
                        col_map = candidate
                        header_found = True
                    continue
                item = _row_to_course(row_vals, col_map, row_idx)
                if item:
                    courses.append(item)
            if not header_found:
                raise ValueError(
                    f"Không tìm thấy bảng học phần (Mã lớp học phần / Tên lớp học phần / Thời khóa biểu) trong sheet '{selected_sheet}'."
                )
        finally:
            wb.close()

    class_groups = sorted({c.class_group for c in courses if c.class_group})
    return {
        "format": "dut_excel",
        "format_label": "File Excel phòng đào tạo (DUT)",
        "sheet_names": visible_sheets,
        "selected_sheet": selected_sheet,
        "total_rows": len(courses),
        "class_groups": class_groups,
        "courses": [c.to_dict() for c in courses],
    }
