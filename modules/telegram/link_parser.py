"""Telegram message link parser and Windows-safe filename builder."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlparse

_VALID_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_VALID_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv"}
_VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".avif"}
_MIME_TO_EXT = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-msvideo": ".avi",
    "video/x-m4v": ".m4v",
    "video/mp2t": ".ts",
    "video/x-flv": ".flv",
}
_IMAGE_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/avif": ".avif",
}


@dataclass(frozen=True)
class ParsedLink:
    """Represents a parsed Telegram message link or range."""

    raw: str
    kind: Literal["public", "private"]
    chat_ref: str | int
    message_ids: list[int]
    single: bool = False


def _parse_id_or_range(segment: str, max_range: int) -> tuple[list[int] | None, str | None]:
    """Parse `<id>` or `<start>-<end>` into a list of positive message IDs."""
    if re.fullmatch(r"\d+", segment):
        msg_id = int(segment)
        if msg_id <= 0:
            return None, f"ID tin nhắn không hợp lệ: {segment}"
        return [msg_id], None

    match = re.fullmatch(r"(\d+)-(\d+)", segment)
    if match:
        start = int(match.group(1))
        end = int(match.group(2))
        if start <= 0 or end <= 0:
            return None, f"Khoảng ID không hợp lệ: {segment}"
        if end < start:
            start, end = end, start
        count = end - start + 1
        if count > max_range:
            return None, f"Khoảng link quá lớn ({count} tin nhắn, tối đa {max_range}): {segment}"
        return list(range(start, end + 1)), None

    return None, f"Không nhận diện được ID tin nhắn: {segment}"


def parse_telegram_links(text: str, max_range: int = 200) -> tuple[list[ParsedLink], list[str]]:
    """Parse multiline/whitespace-separated Telegram message links.

    Supports:
    - https://t.me/c/<channel_id>/<msg_id>
    - https://t.me/c/<channel_id>/<topic_id>/<msg_id>
    - https://t.me/<username>/<msg_id>
    - https://t.me/<username>/<topic_id>/<msg_id>
    - Ranges on the last segment, e.g. 10-25
    - ?single query parameter
    """
    parsed_items: list[ParsedLink] = []
    errors: list[str] = []

    tokens = [tok.strip() for tok in re.split(r"[\s,;]+", text or "") if tok.strip()]
    for raw in tokens:
        candidate = raw
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
            candidate = "https://" + candidate

        url = urlparse(candidate)
        host = (url.hostname or "").lower()
        if host not in _VALID_HOSTS:
            errors.append(f"Link không phải Telegram: {raw}")
            continue

        parts = [p for p in url.path.split("/") if p]
        query = parse_qs(url.query, keep_blank_values=True)
        single = "single" in query

        if len(parts) in (3, 4) and parts[0] == "c":
            if not re.fullmatch(r"\d+", parts[1]):
                errors.append(f"Channel ID không hợp lệ: {raw}")
                continue
            if len(parts) == 4 and not re.fullmatch(r"\d+", parts[2]):
                errors.append(f"Topic ID không hợp lệ: {raw}")
                continue
            msg_ids, err = _parse_id_or_range(parts[-1], max_range)
            if err or not msg_ids:
                errors.append(f"{err} ({raw})")
                continue
            parsed_items.append(
                ParsedLink(
                    raw=raw,
                    kind="private",
                    chat_ref=int(parts[1]),
                    message_ids=msg_ids,
                    single=single,
                )
            )
            continue

        if len(parts) in (2, 3) and parts[0] != "c":
            username = parts[0]
            if not _USERNAME_RE.match(username):
                errors.append(f"Username không hợp lệ: {raw}")
                continue
            if len(parts) == 3 and not re.fullmatch(r"\d+", parts[1]):
                errors.append(f"Topic ID không hợp lệ: {raw}")
                continue
            msg_ids, err = _parse_id_or_range(parts[-1], max_range)
            if err or not msg_ids:
                errors.append(f"{err} ({raw})")
                continue
            parsed_items.append(
                ParsedLink(
                    raw=raw,
                    kind="public",
                    chat_ref=username,
                    message_ids=msg_ids,
                    single=single,
                )
            )
            continue

        errors.append(f"Thiếu ID tin nhắn trong link (hãy dùng Copy Message Link): {raw}")

    return parsed_items, errors


def sanitize_filename(name: str, max_len: int = 100) -> str:
    """Sanitize a string for safe use as a Windows file or directory name."""
    cleaned = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', " ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return "untitled"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned:
        return "untitled"
    if cleaned.upper() in _RESERVED_WINDOWS_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def build_media_filename(
    msg_id: int,
    media_type: Literal["video", "photo"],
    original_name: str | None,
    caption: str | None,
    mime_type: str | None,
) -> str:
    """Build a readable, unique, Windows-safe filename for a video or photo message."""
    ext = ""
    stem = ""

    valid_exts = _VALID_IMAGE_EXTS if media_type == "photo" else _VALID_VIDEO_EXTS
    mime_map = _IMAGE_MIME_TO_EXT if media_type == "photo" else _MIME_TO_EXT
    default_ext = ".jpg" if media_type == "photo" else ".mp4"
    default_stem = "photo" if media_type == "photo" else "video"
    generic_stems = {"photo", "image", "video", "document", "file"}

    if original_name:
        orig_path = Path(original_name)
        suffix = orig_path.suffix.lower()
        if suffix in valid_exts:
            ext = suffix
        cand_stem = orig_path.stem.strip()
        if cand_stem and cand_stem.lower() not in generic_stems:
            stem = cand_stem

    if not ext:
        mime_clean = (mime_type or "").split(";")[0].strip().lower()
        ext = mime_map.get(mime_clean, default_ext)

    if not stem and caption:
        first_line = next((line.strip() for line in caption.splitlines() if line.strip()), "")
        if first_line:
            stem = first_line

    if not stem:
        stem = default_stem

    safe_stem = sanitize_filename(stem, max_len=90)
    return f"[{msg_id}] {safe_stem}{ext}"


def build_video_filename(
    msg_id: int,
    original_name: str | None,
    caption: str | None,
    mime_type: str | None,
) -> str:
    """Build a readable, unique, Windows-safe filename for a video message."""
    return build_media_filename(msg_id, "video", original_name, caption, mime_type)


def parse_range_header(range_header: str | None, file_size: int) -> tuple[int, int] | None:
    """Parse an HTTP Range header (bytes=...) against file_size.

    Returns None when range_header is empty/absent.
    Raises ValueError for invalid or unsatisfiable ranges (HTTP 416) or invalid file_size.
    """
    if file_size <= 0:
        raise ValueError("Invalid file size")
    if not range_header or not range_header.strip():
        return None

    spec = range_header.strip()
    if not spec.lower().startswith("bytes="):
        raise ValueError("Unsupported range unit")

    range_part = spec[6:].split(",", 1)[0].strip()
    match = re.fullmatch(r"(\d*)-(\d*)", range_part)
    if not match:
        raise ValueError("Malformed byte range")

    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        raise ValueError("Empty byte range")

    if not start_str:
        suffix_len = int(end_str)
        if suffix_len <= 0:
            raise ValueError("Invalid suffix byte range")
        start = max(0, file_size - suffix_len)
        end = file_size - 1
    elif not end_str:
        start = int(start_str)
        end = file_size - 1
    else:
        start = int(start_str)
        end = min(int(end_str), file_size - 1)

    if start < 0 or start >= file_size or end < start:
        raise ValueError("Range not satisfiable")

    return start, end
