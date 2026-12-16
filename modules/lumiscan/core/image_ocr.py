from __future__ import annotations

import math
import os
import re
import threading
import unicodedata
import uuid
from typing import Any

import cv2
import numpy as np
from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

from modules.lumiscan.core.models import CourseItem, pick_course_color
from modules.lumiscan.core.schedule_parser import (
    format_sessions,
    format_weeks,
    normalize_header,
    parse_dut_excel_schedule,
    parse_dut_text_schedule,
    parse_weeks,
    strip_accents,
)


_OCR_LOCK = threading.Lock()
_OCR_ENGINE: RapidOCR | None = None

# Dedicated Vietnamese + English CTC recognizer (VieSVTR v7 ONNX, 100% offline)
_VIET_LOCK = threading.Lock()
_VIET_SESS: Any = None
_VIET_CHECKED: bool = False
_VIET_HEIGHT = 64
_VIET_W_STRIDE = 4
_VIET_W_MIN = 32
_VIET_W_MAX = 1600
_VIETOCR_VOCAB = (
    "aAàÀảẢãÃáÁạẠăĂằẰẳẲẵẴắẮặẶâÂầẦẩẨẫẪấẤậẬbBcCdDđĐeEèÈẻẺẽẼéÉẹẸêÊềỀểỂễỄếẾệỆ"
    "fFgGhHiIìÌỉỈĩĨíÍịỊjJkKlLmMnNoOòÒỏỎõÕóÓọỌôÔồỒổỔỗỖốỐộỘơƠờỜởỞỡỠớỚợỢpPqQrR"
    "sStTuUùÙủỦũŨúÚụỤưƯừỪửỬữỮứỨựỰvVwWxXyYỳỲỷỶỹỸýÝỵỴzZ0123456789"
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~ "
)
_VI_I2C: dict[int, str] = {i + 1: c for i, c in enumerate(_VIETOCR_VOCAB)}


def _find_viet_onnx_path() -> str | None:
    from core.paths import BUNDLE_ROOT, DATA_DIR, MODELS_DIR

    for base in (MODELS_DIR, BUNDLE_ROOT / "models", DATA_DIR / "models"):
        candidate = base / "viesvtr_v7.onnx"
        if candidate.is_file():
            return str(candidate)
    return None


def get_viet_recognizer() -> tuple[Any, str] | None:
    """Lazy-load offline VieSVTR v7 ONNX session for Vietnamese+English text lines."""
    global _VIET_SESS, _VIET_CHECKED
    if _VIET_CHECKED:
        return _VIET_SESS
    with _VIET_LOCK:
        if not _VIET_CHECKED:
            onnx_path = _find_viet_onnx_path()
            if onnx_path and os.path.isfile(onnx_path):
                try:
                    import onnxruntime as ort

                    sess_opts = ort.SessionOptions()
                    sess_opts.intra_op_num_threads = int(os.environ.get("ORT_INTRA_OP_NUM_THREADS", "4"))
                    sess = ort.InferenceSession(
                        onnx_path,
                        sess_options=sess_opts,
                        providers=["CPUExecutionProvider"],
                    )
                    inp_name = sess.get_inputs()[0].name
                    _VIET_SESS = (sess, inp_name)
                except Exception:
                    _VIET_SESS = None
            _VIET_CHECKED = True
    return _VIET_SESS


def get_ocr_engine() -> RapidOCR:
    """Lazy-initialize the offline RapidOCR engine (PP-OCRv5 Latin)."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        with _OCR_LOCK:
            if _OCR_ENGINE is None:
                _OCR_ENGINE = RapidOCR(
                    params={
                        "Det.ocr_version": OCRVersion.PPOCRV5,
                        "Det.model_type": ModelType.MOBILE,
                        "Rec.ocr_version": OCRVersion.PPOCRV5,
                        "Rec.lang_type": LangRec.LATIN,
                        "Rec.model_type": ModelType.MOBILE,
                    }
                )
    return _OCR_ENGINE


def _cluster_indices(indices: np.ndarray | list[int], max_gap: int = 3) -> list[tuple[int, int, int]]:
    """Group sorted pixel indices into (start, end, center) runs."""
    arr = sorted(int(x) for x in indices)
    if not arr:
        return []
    runs: list[tuple[int, int, int]] = []
    s = prev = arr[0]
    for x in arr[1:]:
        if x - prev <= max_gap:
            prev = x
        else:
            runs.append((s, prev, (s + prev) // 2))
            s = prev = x
    runs.append((s, prev, (s + prev) // 2))
    return runs


def _ocr_line_crop(engine: RapidOCR, crop_bgr: np.ndarray) -> tuple[str, float]:
    """Scale a tight ink crop to ~48px height and run rec-only RapidOCR (ideal for codes/digits)."""
    h, w = crop_bgr.shape[:2]
    if h <= 1 or w <= 1:
        return "", 0.0
    scale = min(max(48.0 / float(h), 2.0), 4.0)
    up = cv2.resize(crop_bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    padded = cv2.copyMakeBorder(up, 4, 4, 8, 8, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    res = engine(padded, use_det=False, use_cls=False, use_rec=True)
    if not res or not res.txts:
        return "", 0.0
    txts = [str(t).strip() for t in res.txts if str(t).strip()]
    scores = [float(s) for s in (res.scores or [])]
    avg_score = sum(scores) / len(scores) if scores else 0.85
    return " ".join(txts), avg_score


def _ocr_line_crop_viet(
    viet_pair: tuple[Any, str],
    rapid_engine: RapidOCR,
    crop_bgr: np.ndarray,
) -> tuple[str, float]:
    """Recognize Vietnamese + English line with VieSVTR v7 ONNX, keeping crisp ASCII fallback."""
    h, w = crop_bgr.shape[:2]
    if h <= 1 or w <= 1:
        return "", 0.0
    sess, inp_name = viet_pair
    rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
    bg = tuple(int(min(255, v + 8)) for v in np.percentile(rgb, 85, axis=(0, 1)))
    rgb = cv2.copyMakeBorder(rgb, 3, 3, 6, 6, cv2.BORDER_CONSTANT, value=bg)
    ph, pw = rgb.shape[:2]
    nw = int(math.ceil(_VIET_HEIGHT * float(pw) / float(ph)))
    nw = int(math.ceil(nw / _VIET_W_STRIDE) * _VIET_W_STRIDE)
    tw = max(_VIET_W_MIN, min(nw, _VIET_W_MAX))
    interp = cv2.INTER_AREA if ph > _VIET_HEIGHT else cv2.INTER_CUBIC
    resized = cv2.resize(rgb, (tw, _VIET_HEIGHT), interpolation=interp)

    x = resized.astype(np.float32).transpose(2, 0, 1)[None] / 255.0
    x = (x - 0.5) / 0.5
    logits = sess.run(None, {inp_name: x})[0][0]
    exp = np.exp(logits - logits.max(-1, keepdims=True))
    probs = exp / exp.sum(-1, keepdims=True)
    ids = probs.argmax(-1)
    conf = probs.max(-1)
    keep = ids != 0

    out: list[int] = []
    prev = -1
    for i in ids.tolist():
        if i != prev and i != 0:
            out.append(i)
        prev = i
    v_txt = unicodedata.normalize("NFC", "".join(_VI_I2C.get(i, "") for i in out)).strip()
    v_sc = float(conf[keep].mean()) if keep.any() else 0.0

    # If the text is pure ASCII / code-like (e.g. "B25-GDTC4-BC-06") or uncertain, check RapidOCR
    if not v_txt or (not any(ord(ch) > 127 for ch in v_txt) and (v_sc < 0.92 or re.match(r"^[A-Z0-9][A-Z0-9\-_.]{3,}$", v_txt))):
        r_txt, r_sc = _ocr_line_crop(rapid_engine, crop_bgr)
        if r_txt and re.match(r"^[A-Za-z0-9\-_. ]+$", r_txt):
            return r_txt, r_sc
    return v_txt, v_sc


def _ocr_cell(
    engine: RapidOCR,
    cell_bgr: np.ndarray,
    join_sep: str = " ",
    mode: str = "alnum",
) -> tuple[str, float]:
    """Segment ink lines inside a cell crop and recognize each line with specialist OCR."""
    if cell_bgr is None or cell_bgr.size == 0:
        return "", 0.0
    h, w = cell_bgr.shape[:2]
    if h > 6 and w > 6:
        cell_bgr = cell_bgr[2 : h - 2, 2 : w - 2]
    ch, cw = cell_bgr.shape[:2]
    if ch <= 2 or cw <= 2:
        return "", 0.0

    gray = cv2.cvtColor(cell_bgr, cv2.COLOR_BGR2GRAY)
    bg = float(np.percentile(gray, 90))
    ink = gray < (bg - 24.0)
    if int(np.sum(ink)) < 3:
        return "", 1.0

    # Split into horizontal text bands if wrapped across multiple lines
    row_has_ink = np.any(ink, axis=1)
    y_runs = _cluster_indices(np.where(row_has_ink)[0], max_gap=2)
    bands = [(y0, y1) for y0, y1, _ in y_runs if (y1 - y0 + 1) >= 4]
    if not bands:
        ys, xs = np.where(ink)
        bands = [(int(ys.min()), int(ys.max()))]

    viet_pair = get_viet_recognizer() if mode == "vi" else None

    texts: list[str] = []
    scores: list[float] = []
    for y0, y1 in bands:
        sub_ink = ink[y0 : y1 + 1, :]
        _, xs = np.where(sub_ink)
        if len(xs) == 0:
            continue
        x0 = max(0, int(xs.min()) - 3)
        x1 = min(cw, int(xs.max()) + 4)
        ry0 = max(0, y0 - 2)
        ry1 = min(ch, y1 + 3)
        line_crop = cell_bgr[ry0:ry1, x0:x1]
        if viet_pair is not None:
            txt, sc = _ocr_line_crop_viet(viet_pair, engine, line_crop)
        else:
            txt, sc = _ocr_line_crop(engine, line_crop)
        if txt:
            texts.append(txt)
            scores.append(sc)

    if not texts:
        return "", 0.0
    return join_sep.join(texts), sum(scores) / len(scores)


def _clean_course_code(raw: str) -> str:
    s = str(raw or "").strip()
    s = re.sub(r"\s+", "", s)
    # Fix OCR colon/comma/semicolon where a dot belongs (e.g. cursor over dot: 1022830.2610.25:12)
    s = re.sub(r"(?<=\d)[:;,](?=\d)", ".", s)
    # Fix trailing/leading punctuation
    s = s.strip(".,;:-")
    # Fix O/o -> 0 inside numeric groups
    parts = s.split(".")
    cleaned_parts: list[str] = []
    for i, part in enumerate(parts):
        if i == len(parts) - 1:
            # Last part may end with section suffix letter like 12A or 12B
            m = re.match(r"^([0-9OoIl|]+)([A-Za-z]{0,2})$", part)
            if m:
                digits = (
                    m.group(1)
                    .replace("O", "0")
                    .replace("o", "0")
                    .replace("I", "1")
                    .replace("l", "1")
                    .replace("|", "1")
                )
                cleaned_parts.append(digits + m.group(2).upper())
                continue
        if re.match(r"^[0-9OoIl|]+$", part):
            part = (
                part.replace("O", "0")
                .replace("o", "0")
                .replace("I", "1")
                .replace("l", "1")
                .replace("|", "1")
            )
        cleaned_parts.append(part)
    return ".".join(cleaned_parts)


def _clean_credits(raw: str) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    s = s.replace("o", "0").replace("O", "0").replace(",", ".").replace("I", "1").replace("l", "1")
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    try:
        val = float(m.group(1))
        if 0.0 <= val <= 20.0:
            return val
    except ValueError:
        pass
    return None


def _clean_vn_ocr_text(raw: str) -> str:
    """Gently repair obvious foreign Latin diacritic noise from PP-OCRv5 Latin model."""
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not s:
        return ""

    # Replace foreign diacritic letters that do NOT exist in Vietnamese
    char_map = str.maketrans({
        "å": "â",
        "Å": "Â",
        "ě": "ê",
        "Ě": "Ê",
        "ū": "ư",
        "Ū": "Ư",
        "ü": "ư",
        "Ü": "Ư",
        "ö": "ô",
        "Ö": "Ô",
        "ā": "a",
        "Ā": "A",
        "ē": "ê",
        "Ē": "Ê",
        "ī": "i",
        "Ī": "I",
        "ō": "ô",
        "Ō": "Ô",
        "ő": "ơ",
        "Ő": "Ơ",
        "ű": "ư",
        "Ű": "Ư",
        "ä": "a",
        "Ä": "A",
        "ć": "c",
        "č": "c",
        "ř": "r",
        "š": "s",
        "ž": "z",
        "ņ": "n",
        "ļ": "l",
        "ķ": "k",
        "ģ": "g",
        "–": "-",
        "—": "-",
    })
    s = s.translate(char_map)

    # Contextual fixes observed in Vietnamese university tables
    s = re.sub(r"\bPBL\s*(\d+)\s*;", r"PBL \1:", s)
    s = re.sub(r"\bThj\b", "Thị", s)
    s = re.sub(r"\bVδ\b", "Võ", s)
    s = re.sub(r"\bDδ\b", "Đồ", s)
    s = re.sub(r"\bsδ\b", "sở", s)
    s = re.sub(r"\bδ(?=[a-zà-ỹ])", "đ", s, flags=re.IGNORECASE)
    s = s.replace("δ", "o")
    s = re.sub(r"\bOHDN\b", "ĐHĐN", s)
    s = re.sub(r"\bDHDN\b", "ĐHĐN", s)
    s = re.sub(r"\bLập trình\s+NET\b", "Lập trình .NET", s)
    s = re.sub(r"\bLập trình\s+java\b", "Lập trình Java", s)
    s = re.sub(r"\bthế chất\b", "thể chất", s, flags=re.IGNORECASE)
    s = re.sub(r"\bhưởng đối tượng\b", "hướng đối tượng", s, flags=re.IGNORECASE)
    s = re.sub(r"\bphần măm\b", "phần mềm", s, flags=re.IGNORECASE)
    s = unicodedata.normalize("NFC", re.sub(r"\s+", " ", s).strip())
    return s


def _map_ocr_headers(headers: list[str], fallback: dict[str, int]) -> dict[str, int]:
    col_map: dict[str, int] = {}
    for idx, h in enumerate(headers):
        norm = normalize_header(h)
        if not norm:
            continue
        if "code" not in col_map and (
            "ma lop" in norm or "ma lhp" in norm or "ma hp" in norm or ("ma" in norm and "hoc phan" in norm)
        ):
            col_map["code"] = idx
        elif "name" not in col_map and ("ten lop" in norm or "ten hp" in norm or "ten hoc" in norm):
            col_map["name"] = idx
        elif "credits" not in col_map and (
            "so tc" in norm or "t chi" in norm or "tin chi" in norm or norm == "tc"
        ):
            col_map["credits"] = idx
        elif "lecturer" not in col_map and ("giang vien" in norm or norm == "gv"):
            col_map["lecturer"] = idx
        elif "schedule" not in col_map and ("thoi khoa" in norm or "khoa bieu" in norm or "tkb" in norm):
            col_map["schedule"] = idx
        elif "weeks" not in col_map and ("tuan" in norm):
            col_map["weeks"] = idx

    deltas = [col_map[k] - fallback[k] for k in col_map if k in fallback]
    shift = max(set(deltas), key=deltas.count) if deltas else 0
    used = set(col_map.values())
    for k, v in fallback.items():
        if k not in col_map:
            cand = max(0, v + shift)
            if cand in used and v not in used:
                cand = v
            col_map[k] = cand
            used.add(cand)
    return col_map


def _refine_col_map_from_rows(
    img_bgr: np.ndarray,
    data_ys: list[int],
    col_xs: list[int],
    col_map: dict[str, int],
    engine: RapidOCR,
) -> dict[str, int]:
    """Verify code & schedule columns from data rows; recover if grid shifted or headers missed."""
    num_cols = len(col_xs) - 1
    if num_cols < 4 or len(data_ys) < 2:
        return col_map

    vals = [col_map.get(k) for k in ("code", "name", "lecturer", "schedule") if col_map.get(k) is not None]
    has_collision = len(vals) != len(set(vals))

    probe_rows = [
        (data_ys[r], data_ys[r + 1])
        for r in range(min(3, len(data_ys) - 1))
        if data_ys[r + 1] - data_ys[r] >= 12
    ]
    if not probe_rows:
        return col_map

    def _looks_like_code(txt: str) -> bool:
        c = _clean_course_code(txt)
        return bool(re.match(r"^\d{6,}(?:\.\d+){1,3}[A-Z]{0,2}$", c))

    def _looks_like_sched(txt: str) -> bool:
        return bool(parse_dut_text_schedule(_clean_vn_ocr_text(txt)))

    code_ok = False
    sched_ok = False
    if not has_collision:
        c_idx = col_map.get("code", -1)
        s_idx = col_map.get("schedule", -1)
        for y0, y1 in probe_rows:
            if 0 <= c_idx < num_cols and not code_ok:
                t_code, _ = _ocr_cell(engine, img_bgr[y0:y1, col_xs[c_idx] : col_xs[c_idx + 1]])
                if _looks_like_code(t_code):
                    code_ok = True
            if 0 <= s_idx < num_cols and not sched_ok:
                t_sched, _ = _ocr_cell(engine, img_bgr[y0:y1, col_xs[s_idx] : col_xs[s_idx + 1]], join_sep="\n")
                if _looks_like_sched(t_sched):
                    sched_ok = True
            if code_ok and sched_ok:
                return col_map

    # Scan candidate columns on probe rows to locate true code & schedule columns
    found_code: int | None = None
    found_sched: int | None = None
    for y0, y1 in probe_rows:
        for ci in range(num_cols):
            if col_xs[ci + 1] - col_xs[ci] < 14:
                continue
            if found_code is None:
                txt, _ = _ocr_cell(engine, img_bgr[y0:y1, col_xs[ci] : col_xs[ci + 1]])
                if _looks_like_code(txt):
                    found_code = ci
                    continue
            if found_sched is None:
                txt_s, _ = _ocr_cell(engine, img_bgr[y0:y1, col_xs[ci] : col_xs[ci + 1]], join_sep="\n")
                if _looks_like_sched(txt_s):
                    found_sched = ci
        if found_code is not None and found_sched is not None:
            break

    healed = dict(col_map)
    if found_code is not None:
        healed["code"] = found_code
        if found_code + 1 < num_cols:
            healed["name"] = found_code + 1
        if found_code + 2 < num_cols:
            healed["credits"] = found_code + 2
    if found_sched is not None:
        healed["schedule"] = found_sched
        if found_sched - 1 >= 0:
            healed["lecturer"] = found_sched - 1
        if found_sched + 1 < num_cols:
            healed["weeks"] = found_sched + 1
    return healed


def _build_course_item(
    row_cells: dict[str, str],
    row_scores: list[float],
    source: str,
    idx: int,
) -> CourseItem | None:
    code = _clean_course_code(row_cells.get("code", ""))
    name = _clean_vn_ocr_text(row_cells.get("name", ""))
    lecturer = _clean_vn_ocr_text(row_cells.get("lecturer", ""))
    credits = _clean_credits(row_cells.get("credits", ""))
    schedule_text = _clean_vn_ocr_text(row_cells.get("schedule", ""))
    weeks_text = str(row_cells.get("weeks", "") or "").strip()

    # Skip summary / footer rows like "Tổng cộng: 16"
    combined_norm = strip_accents(f"{code} {name}").lower()
    if "tong cong" in combined_norm or (not code and not name):
        return None
    if not code and not schedule_text and not weeks_text:
        return None

    sessions = parse_dut_text_schedule(schedule_text)
    if not sessions and schedule_text.count(";") >= 4:
        sessions = parse_dut_excel_schedule(schedule_text)

    weeks = parse_weeks(weeks_text)
    weeks_clean = format_weeks(weeks) if weeks else weeks_text

    warnings: list[str] = []
    if not code:
        warnings.append("Thiếu mã học phần")
    if not name:
        warnings.append("Thiếu tên học phần")
    if schedule_text and not sessions:
        warnings.append(f"Chưa đọc được TKB: '{schedule_text}'")
    elif not schedule_text and not sessions:
        warnings.append("Chưa có lịch học")
    if weeks_text and not weeks:
        warnings.append(f"Chưa đọc được tuần học: '{weeks_text}'")

    avg_conf = sum(row_scores) / len(row_scores) if row_scores else 0.85
    if warnings:
        avg_conf = min(avg_conf, 0.72)

    return CourseItem(
        id=f"img_{idx}_{uuid.uuid4().hex[:6]}",
        code=code,
        name=name,
        credits=credits,
        lecturer=lecturer,
        sessions=sessions,
        weeks=weeks,
        weeks_raw=weeks_clean,
        schedule_raw=format_sessions(sessions) if sessions else schedule_text,
        color=pick_course_color(code or name),
        source=source,
        confidence=avg_conf,
        warnings=warnings,
    )


def _detect_blue_header(img_bgr: np.ndarray) -> tuple[int, int, int, int] | None:
    """Detect Format 2 solid blue header band: returns (x0, y0, x1, y1) or None."""
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    mask = (hsv[:, :, 0] >= 95) & (hsv[:, :, 0] <= 128) & (hsv[:, :, 1] > 80) & (hsv[:, :, 2] > 95)
    row_frac = np.mean(mask, axis=1)
    rows = np.where(row_frac > 0.50)[0]
    if len(rows) < 12:
        return None
    runs = _cluster_indices(rows, max_gap=2)
    # Pick widest contiguous band between 16px and 90px tall
    best = None
    for y0, y1, _ in runs:
        if 15 <= (y1 - y0 + 1) <= 90:
            best = (y0, y1)
            break
    if best is None:
        return None
    y0, y1 = best
    col_frac = np.mean(mask[y0 : y1 + 1, :], axis=0)
    cols = np.where(col_frac > 0.50)[0]
    if len(cols) < 100:
        return None
    return int(cols.min()), int(y0), int(cols.max()), int(y1)


def _parse_format2_registered(img_bgr: np.ndarray, blue_rect: tuple[int, int, int, int], engine: RapidOCR) -> dict[str, Any]:
    """Format 2: 'Các lớp bạn đã đăng ký' blue-header table."""
    tx0, hy0, tx1, hy1 = blue_rect
    h, w = img_bgr.shape[:2]

    # 1. Column X dividers from vertical bright separators inside the blue header
    band_y0 = min(hy1, hy0 + 2)
    band_y1 = max(band_y0 + 2, hy1 - 1)
    bh_gray = cv2.cvtColor(img_bgr[band_y0:band_y1, :], cv2.COLOR_BGR2GRAY)
    col_p25 = np.percentile(bh_gray, 25, axis=0).astype(np.uint8)
    med = cv2.medianBlur(col_p25.reshape(1, -1), 15).flatten().astype(np.float32)
    diff = col_p25.astype(np.float32) - med
    div_idx = np.where((diff > 7.5) & (np.arange(w) > tx0 + 8) & (np.arange(w) < tx1 - 8))[0]
    div_centers = [c for _, _, c in _cluster_indices(div_idx, max_gap=2)]

    # Build clean column boundaries [tx0, ..., tx1]
    col_xs = [tx0]
    for c in div_centers:
        if c - col_xs[-1] >= 12:
            col_xs.append(c)
    if tx1 - col_xs[-1] >= 12:
        col_xs.append(tx1)

    # 2. Row Y boundaries below blue header
    data_top = hy1 + 1
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    sub_x0 = min(w - 10, tx0 + 10)
    sub_x1 = max(sub_x0 + 20, tx1 - 10)
    sub_gray = gray[data_top:, sub_x0:sub_x1]

    row_med = np.median(sub_gray, axis=1).astype(np.float32)
    # Sharp 1-3px horizontal separator dip (distinguishes thin borders from zebra stripes & text lines)
    sep_ys: list[int] = []
    sh = len(row_med)
    for y in range(12, sh - 2):
        # A real horizontal border sits in the whitespace gap between text rows (almost no dark ink < 205)
        if np.mean(sub_gray[y] < 205) >= 0.08:
            continue
        ref = min(float(row_med[max(0, y - 3)]), float(row_med[min(sh - 1, y + 3)]))
        if (ref - float(row_med[y]) >= 3.0) or (row_med[y] < 245.0 and np.mean(sub_gray[y] < 246) > 0.65):
            sep_ys.append(data_top + y)

    # Filter out text bands (where text median stays <248 across 5+ rows, though text doesn't span >50% width)
    sep_runs = [c for _, _, c in _cluster_indices(sep_ys, max_gap=3)]
    row_ys = [data_top]
    for cy in sep_runs:
        if cy - row_ys[-1] >= 18:
            row_ys.append(cy)
    # Add final bottom edge if there's an unclosed trailing row with ink
    if h - row_ys[-1] >= 18:
        tail_ink = np.mean(gray[row_ys[-1] + 4 : h - 2, sub_x0 : min(sub_x1, col_xs[min(3, len(col_xs)-1)])] < 220)
        if tail_ink > 0.005:
            row_ys.append(h - 1)

    # Fallback: if line detection found too few rows, cluster horizontal ink rows in col 1 (Mã LHP)
    if len(row_ys) <= 2 and len(col_xs) >= 3:
        c1_x0, c1_x1 = col_xs[1] + 2, col_xs[2] - 2
        ink_rows = np.where(np.any(gray[data_top:, c1_x0:c1_x1] < 200, axis=1))[0] + data_top
        text_runs = _cluster_indices(ink_rows, max_gap=4)
        if text_runs:
            row_ys = [max(data_top, text_runs[0][0] - 8)]
            for i in range(len(text_runs) - 1):
                row_ys.append((text_runs[i][1] + text_runs[i + 1][0]) // 2)
            row_ys.append(min(h - 1, text_runs[-1][1] + 8))

    # OCR header labels on blue bar (invert white-on-blue text to dark-on-white)
    headers: list[str] = []
    for c in range(len(col_xs) - 1):
        patch = img_bgr[hy0:hy1, col_xs[c] : col_xs[c + 1]]
        inv = 255 - patch
        htxt, _ = _ocr_cell(engine, inv)
        headers.append(htxt)

    fallback = {"code": 1, "name": 2, "credits": 3, "lecturer": 4, "schedule": 5, "weeks": 6}
    col_map = _map_ocr_headers(headers, fallback)
    col_map = _refine_col_map_from_rows(img_bgr, row_ys, col_xs, col_map, engine)

    courses: list[CourseItem] = []
    for r in range(len(row_ys) - 1):
        y0, y1 = row_ys[r], row_ys[r + 1]
        if y1 - y0 < 14:
            continue
        # Check if row has meaningful ink in code or name columns
        c_code_idx = col_map.get("code", 1)
        if c_code_idx + 1 >= len(col_xs):
            continue
        row_cells: dict[str, str] = {}
        row_scores: list[float] = []
        for field in ("code", "name", "credits", "lecturer", "schedule", "weeks"):
            ci = col_map.get(field)
            if ci is None or ci + 1 >= len(col_xs):
                row_cells[field] = ""
                continue
            cell_img = img_bgr[y0:y1, col_xs[ci] : col_xs[ci + 1]]
            sep = "\n" if field == "schedule" else " "
            mode = "vi" if field in ("name", "lecturer") else "alnum"
            txt, sc = _ocr_cell(engine, cell_img, join_sep=sep, mode=mode)
            row_cells[field] = txt
            if txt:
                row_scores.append(sc)
        item = _build_course_item(row_cells, row_scores, "dut_registered_img", len(courses) + 1)
        if item:
            courses.append(item)

    return {
        "format": "dut_registered_img",
        "format_label": "Ảnh bảng ĐKTC (DUT)",
        "courses": [c.to_dict() for c in courses],
        "row_count": len(courses),
    }


def _parse_format1_schedule(img_bgr: np.ndarray, engine: RapidOCR) -> dict[str, Any] | None:
    """Format 1: 'Lịch học' gray-grid HTML table with 2-row header and optional yellow footer."""
    h, w = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)

    # Detect horizontal grid lines across central 80% width
    x_probe0, x_probe1 = int(w * 0.05), int(w * 0.90)
    h_frac = np.mean(gray[:, x_probe0:x_probe1] < 248, axis=1)
    h_runs = _cluster_indices(np.where(h_frac > 0.65)[0], max_gap=1)
    if len(h_runs) < 4:
        return None

    # Thin grid lines (height <= 3px) vs thick header/footer bars
    # Find the end of the header block (usually a thick band or two header rows)
    thin_h_lines = [c for s, e, c in h_runs if (e - s + 1) <= 3]
    # Also include boundary edges of thick header/footer bands
    all_h_bounds: list[int] = []
    for s, e, c in h_runs:
        if (e - s + 1) <= 3:
            all_h_bounds.append(c)
        else:
            all_h_bounds.append(s)
            all_h_bounds.append(e)
    all_h_bounds = sorted(set(all_h_bounds))

    # Find yellow footer band (Tổng cộng) if present
    b_ch, g_ch, r_ch = cv2.split(img_bgr)
    yellow_mask = (r_ch.astype(int) - b_ch.astype(int) > 15) & (g_ch > 195) & (r_ch > 195)
    yellow_rows = np.where(np.mean(yellow_mask[:, x_probe0:x_probe1], axis=1) > 0.50)[0]
    footer_y = int(yellow_rows.min()) if len(yellow_rows) > 0 else h

    # Find data region start: look for consecutive thin lines spaced ~17-35px apart above footer_y
    candidate_ys = [y for y in all_h_bounds if y <= footer_y + 2]
    # Header rows typically have bluish/gray fill (< 249 median); data rows are white (> 250 median)
    # Find the sub-header row (bottom of header) -> first boundary where row below is mostly white
    header_bottom = None
    header_top = None
    for idx in range(len(candidate_ys) - 1):
        y0, y1 = candidate_ys[idx], candidate_ys[idx + 1]
        if y1 - y0 < 14:
            continue
        row_bg = float(np.percentile(gray[y0 + 2 : y1 - 1, x_probe0:x_probe1], 80))
        if row_bg < 251:
            header_top = y0
            header_bottom = y1
        elif header_bottom is not None:
            break

    if header_bottom is None:
        # Fallback: first row with ~20px height
        header_bottom = candidate_ys[1] if len(candidate_ys) > 2 else candidate_ys[0]
        header_top = candidate_ys[0]

    # Collect data row boundaries from header_bottom down to footer_y
    data_ys = [header_bottom]
    for y in candidate_ys:
        if y > header_bottom and y <= footer_y + 2 and (y - data_ys[-1]) >= 14:
            data_ys.append(y)

    if len(data_ys) < 2:
        return None

    # Find vertical grid lines inside data rows
    dy0, dy1 = data_ys[0] + 2, data_ys[-1] - 2
    if dy1 <= dy0:
        return None
    v_frac = np.mean(gray[dy0:dy1, :] < 248, axis=0)
    v_runs = _cluster_indices(np.where(v_frac > 0.65)[0], max_gap=1)
    col_xs: list[int] = []
    for _, _, c in v_runs:
        if not col_xs or (c - col_xs[-1]) >= 12:
            col_xs.append(c)

    if len(col_xs) < 7:
        return None

    # Read sub-header labels to confirm column positions
    headers: list[str] = []
    hy0 = header_top if header_top is not None else max(0, header_bottom - 24)
    for c in range(len(col_xs) - 1):
        htxt, _ = _ocr_cell(engine, img_bgr[hy0:header_bottom, col_xs[c] : col_xs[c + 1]])
        headers.append(htxt)

    fallback = {"code": 1, "name": 2, "credits": 3, "lecturer": 6, "schedule": 7, "weeks": 8}
    col_map = _map_ocr_headers(headers, fallback)
    col_map = _refine_col_map_from_rows(img_bgr, data_ys, col_xs, col_map, engine)

    courses: list[CourseItem] = []
    for r in range(len(data_ys) - 1):
        y0, y1 = data_ys[r], data_ys[r + 1]
        if y1 - y0 < 12:
            continue
        # Double-check yellow footer exclusion
        if int(np.mean(yellow_mask[y0 + 2 : y1 - 1, x_probe0:x_probe1]) > 0.4):
            continue
        row_cells: dict[str, str] = {}
        row_scores: list[float] = []
        for field in ("code", "name", "credits", "lecturer", "schedule", "weeks"):
            ci = col_map.get(field)
            if ci is None or ci + 1 >= len(col_xs):
                row_cells[field] = ""
                continue
            cell_img = img_bgr[y0:y1, col_xs[ci] : col_xs[ci + 1]]
            sep = "\n" if field == "schedule" else " "
            mode = "vi" if field in ("name", "lecturer") else "alnum"
            txt, sc = _ocr_cell(engine, cell_img, join_sep=sep, mode=mode)
            row_cells[field] = txt
            if txt:
                row_scores.append(sc)
        item = _build_course_item(row_cells, row_scores, "dut_schedule_img", len(courses) + 1)
        if item:
            courses.append(item)

    if not courses:
        return None

    return {
        "format": "dut_schedule_img",
        "format_label": "Ảnh bảng Lịch học (DUT)",
        "courses": [c.to_dict() for c in courses],
        "row_count": len(courses),
    }


def _parse_generic_image(img_bgr: np.ndarray, engine: RapidOCR) -> dict[str, Any]:
    """Generic fallback using full-image detection + Y-row grouping."""
    scale = 2.5 if img_bgr.shape[1] < 1500 else 1.5
    up = cv2.resize(img_bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    res = engine(up, use_cls=False)
    if not res or res.boxes is None or not res.txts:
        return {
            "format": "generic_img",
            "format_label": "Ảnh bảng (Nhận diện tổng quát)",
            "courses": [],
            "row_count": 0,
        }

    tokens: list[tuple[float, float, str, float]] = []
    scores = res.scores or [0.8] * len(res.txts)
    viet_pair = get_viet_recognizer()
    ih, iw = img_bgr.shape[:2]
    for box, txt, sc in zip(res.boxes, res.txts, scores):
        pts = np.array(box)
        cy = float(np.mean(pts[:, 1])) / scale
        cx = float(np.mean(pts[:, 0])) / scale
        tok_txt = str(txt).strip()
        tok_sc = float(sc)
        if viet_pair is not None and re.search(r"[A-Za-zÀ-ỹ]{2,}", tok_txt):
            bx0 = max(0, int(np.min(pts[:, 0]) / scale) - 2)
            by0 = max(0, int(np.min(pts[:, 1]) / scale) - 2)
            bx1 = min(iw, int(np.max(pts[:, 0]) / scale) + 3)
            by1 = min(ih, int(np.max(pts[:, 1]) / scale) + 3)
            if (by1 - by0) >= 8 and (bx1 - bx0) >= 12:
                v_txt, v_sc = _ocr_line_crop_viet(viet_pair, engine, img_bgr[by0:by1, bx0:bx1])
                if v_txt:
                    tok_txt, tok_sc = v_txt, v_sc
        tokens.append((cy, cx, tok_txt, tok_sc))
    tokens.sort()

    # Cluster into visual rows by Y proximity
    rows: list[list[tuple[float, float, str, float]]] = []
    for tok in tokens:
        if not rows or abs(tok[0] - rows[-1][0][0]) > 14:
            rows.append([tok])
        else:
            rows[-1].append(tok)

    courses: list[CourseItem] = []
    for row in rows:
        row.sort(key=lambda t: t[1])
        texts = [t[2] for t in row]
        row_scores = [t[3] for t in row]
        line = " | ".join(texts)
        norm = strip_accents(line).lower()
        if "ma lop" in norm or "ten lop" in norm or "tong cong" in norm:
            continue
        code = ""
        schedule_str = ""
        weeks_str = ""
        credits_str = ""
        others: list[str] = []
        for t in texts:
            tn = strip_accents(t).lower()
            if not code and re.match(r"^\d{6,}(?:[.\s]\d+){1,3}[A-Za-z]?$", t.strip()):
                code = t
            elif not schedule_str and (re.search(r"(?:thu|cn)\s*[2-8]?", tn) and re.search(r"\d+\s*-\s*\d+", t)):
                schedule_str = t
            elif not weeks_str and re.match(r"^[\d\-;,\s]{2,20}$", t.strip()) and "-" in t:
                weeks_str = t
            elif not credits_str and re.match(r"^\d+(?:[.,]\d+)?$", t.strip()):
                credits_str = t
            else:
                others.append(t)
        if code or schedule_str:
            row_cells = {
                "code": code,
                "name": others[0] if others else "",
                "credits": credits_str,
                "lecturer": others[1] if len(others) > 1 else "",
                "schedule": schedule_str,
                "weeks": weeks_str,
            }
            item = _build_course_item(row_cells, row_scores, "generic_img", len(courses) + 1)
            if item:
                courses.append(item)

    return {
        "format": "generic_img",
        "format_label": "Ảnh bảng (Nhận diện tổng quát)",
        "courses": [c.to_dict() for c in courses],
        "row_count": len(courses),
    }


def _decode_image_unicode(file_path: str) -> np.ndarray:
    """Read image safely on Windows even when path contains Unicode characters."""
    data = np.fromfile(file_path, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Không thể đọc file ảnh: {os.path.basename(file_path)}")
    return img


def parse_image_file(file_path: str) -> dict[str, Any]:
    """Detect format (DUT Lịch học / DUT ĐKTC / generic) and extract courses offline."""
    img_bgr = _decode_image_unicode(file_path)
    engine = get_ocr_engine()

    blue_rect = _detect_blue_header(img_bgr)
    if blue_rect is not None:
        result = _parse_format2_registered(img_bgr, blue_rect, engine)
        if result["row_count"] > 0:
            return result

    fmt1 = _parse_format1_schedule(img_bgr, engine)
    if fmt1 is not None and fmt1["row_count"] > 0:
        return fmt1

    return _parse_generic_image(img_bgr, engine)
