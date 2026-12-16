"""Isolated OCR worker subprocess: loads RapidOCR/VieSVTR ONNX only on demand."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

# Preserve clean UTF-8 JSON-lines stdout channel before importing heavy libraries that may log to stdout
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
_PROTO_OUT = sys.stdout
sys.stdout = sys.stderr

# Cap CPU thread pools so OCR doesn't starve the system
os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")
os.environ.setdefault("MKL_NUM_THREADS", "4")
os.environ.setdefault("ORT_INTRA_OP_NUM_THREADS", "4")

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _emit(payload: dict) -> None:
    # ensure_ascii=True keeps the JSON-lines IPC 100% immune to Windows cp1252/charmap pipes
    # while json.loads() on the receiver side restores exact Unicode/Vietnamese strings.
    _PROTO_OUT.write(json.dumps(payload, ensure_ascii=True) + "\n")
    _PROTO_OUT.flush()


def main() -> int:
    try:
        from modules.lumiscan.core.image_ocr import get_ocr_engine, get_viet_recognizer, parse_image_file

        # Warm engines once inside the worker so first scan is fast and predictable
        get_ocr_engine()
        get_viet_recognizer()
        _emit({"ready": True})
    except Exception as exc:
        _emit({"ready": False, "error": str(exc)})
        return 1

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _emit({"ok": False, "error": f"Invalid JSON command: {exc}"})
            continue

        cmd = req.get("cmd")
        if cmd == "ping":
            _emit({"ok": True})
            continue
        if cmd == "quit":
            _emit({"ok": True, "bye": True})
            break
        if cmd == "scan":
            image_path = req.get("image_path") or ""
            try:
                result = parse_image_file(image_path)
                _emit({"ok": True, "result": result})
            except Exception as exc:
                _emit({"ok": False, "error": str(exc)})
            continue

        _emit({"ok": False, "error": f"Unknown command: {cmd}"})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
