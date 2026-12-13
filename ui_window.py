"""Ephemeral PyWebView Desktop Window child process (terminates cleanly on X to free 100% UI RAM)."""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import urllib.request
import webbrowser

import webview

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.paths import (  # noqa: E402
    APP_NAME,
    APP_USER_MODEL_ID,
    ASSETS_DIR,
    HUB_URL,
    LUMI_DATA_DIR,
    WEBVIEW_STORAGE_DIR,
    get_python_exe,
)
from core.win_job import set_windows_app_id  # noqa: E402


def _dialog_const(name: str) -> Any:
    if hasattr(webview, "FileDialog"):
        return getattr(webview.FileDialog, name)
    return getattr(webview, f"{name}_DIALOG")


def _find_window_hwnd(title: str) -> int:
    if os.name != "nt":
        return 0
    try:
        hwnd = ctypes.windll.user32.FindWindowW(None, title)
        if not hwnd:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd or 0)
    except Exception:
        return 0


def _register_ui_process(hub_url: str, title: str) -> None:
    hwnd = _find_window_hwnd(title)
    payload = json.dumps({"pid": os.getpid(), "hwnd": hwnd}).encode("utf-8")
    req = urllib.request.Request(
        f"{hub_url.rstrip('/')}/api/hub/ui/register",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0):
            pass
    except Exception:
        pass


class HubDesktopApi:
    """JavaScript-to-Python bridge exposed as window.pywebview.api inside OmniHub."""

    def __init__(self) -> None:
        self._window: webview.Window | None = None

    def set_window(self, window: webview.Window) -> None:
        self._window = window

    def pick_folder(self, initial_dir: str = "") -> str | None:
        win = self._window or (webview.windows[0] if webview.windows else None)
        if win is None:
            return None
        start_dir = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else os.path.expanduser("~")
        result = win.create_file_dialog(_dialog_const("FOLDER"), directory=start_dir)
        if result and len(result) > 0:
            return str(result[0])
        return None

    def pick_files(self, kind: str = "all", allow_multiple: bool = False) -> list[str]:
        win = self._window or (webview.windows[0] if webview.windows else None)
        if win is None:
            return []
        type_map = {
            "images": ("Ảnh thời khóa biểu (*.png;*.jpg;*.jpeg;*.webp;*.bmp)", "Tất cả file (*.*)"),
            "excel": ("File Excel CSV (*.xlsx;*.xlsm;*.csv)", "Tất cả file (*.*)"),
            "cookies": ("Cookies file (*.txt)", "Tất cả file (*.*)"),
            "bot": ("File Bot (*.py;*.pyw;*.bat;*.cmd;*.ps1;*.js;*.ts;*.exe)", "Tất cả file (*.*)"),
            "all": ("Tất cả file (*.*)",),
        }
        filters = type_map.get(kind, type_map["all"])
        try:
            result = win.create_file_dialog(
                _dialog_const("OPEN"),
                directory=os.path.expanduser("~"),
                allow_multiple=bool(allow_multiple),
                file_types=filters,
            )
        except Exception:
            result = win.create_file_dialog(
                _dialog_const("OPEN"),
                directory=os.path.expanduser("~"),
                allow_multiple=bool(allow_multiple),
                file_types=("Tất cả file (*.*)",),
            )
        if not result:
            return []
        return [str(p) for p in result] if isinstance(result, (list, tuple)) else [str(result)]

    def save_text_file(self, content: str, default_name: str, file_type_label: str = "All (*.*)") -> dict[str, Any]:
        win = self._window or (webview.windows[0] if webview.windows else None)
        if win is None:
            return {"cancelled": True}
        try:
            paths = win.create_file_dialog(
                _dialog_const("SAVE"),
                directory=os.path.expanduser("~"),
                save_filename=default_name,
                file_types=(file_type_label,),
            )
            if not paths:
                return {"cancelled": True}
            out_path = paths[0] if isinstance(paths, (list, tuple)) else str(paths)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(content)
            return {"cancelled": False, "path": out_path}
        except Exception as exc:
            return {"cancelled": False, "error": str(exc)}

    def save_binary_base64(
        self,
        data_url: str,
        default_name: str = "LumiScan_TKB.png",
        file_type_label: str = "PNG Image (*.png)",
    ) -> dict[str, Any]:
        win = self._window or (webview.windows[0] if webview.windows else None)
        if win is None:
            return {"cancelled": True}
        try:
            paths = win.create_file_dialog(
                _dialog_const("SAVE"),
                directory=os.path.expanduser("~"),
                save_filename=default_name,
                file_types=(file_type_label,),
            )
            if not paths:
                return {"cancelled": True}
            out_path = paths[0] if isinstance(paths, (list, tuple)) else str(paths)
            b64 = data_url.split(",", 1)[1] if "," in data_url else data_url
            with open(out_path, "wb") as fh:
                fh.write(base64.b64decode(b64))
            return {"cancelled": False, "path": out_path}
        except Exception as exc:
            return {"cancelled": False, "error": str(exc)}

    def capture_screen_region(self) -> dict[str, Any]:
        win = self._window or (webview.windows[0] if webview.windows else None)
        if win is not None:
            try:
                win.minimize()
                time.sleep(0.25)
            except Exception:
                pass
        try:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            proc = subprocess.run(
                [get_python_exe(windowless=False), "-m", "workers.snip_tool"],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=120,
                **kwargs,
            )
            out = (proc.stdout or "").strip()
            if not out:
                return {"ok": False, "cancelled": True}
            return json.loads(out.splitlines()[-1])
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if win is not None:
                try:
                    win.restore()
                except Exception:
                    pass

    def open_external(self, url: str) -> None:
        clean = (url or "").strip()
        if clean.startswith("https://") or clean.startswith("http://"):
            webbrowser.open(clean)


def _resolve_initial_bg_color() -> str:
    try:
        settings_path = LUMI_DATA_DIR / "settings.json"
        if settings_path.is_file():
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("theme") == "dark":
                return "#1B1816"
    except Exception:
        pass
    return "#FAF6F0"


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniHub Ephemeral PyWebView Window")
    parser.add_argument("--url", default=HUB_URL)
    parser.add_argument("--hub-url", default=HUB_URL)
    args = parser.parse_args()

    set_windows_app_id(APP_USER_MODEL_ID)
    WEBVIEW_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    icon_path = ASSETS_DIR / "omnihub.ico"

    js_api = HubDesktopApi()
    window = webview.create_window(
        APP_NAME,
        url=args.url,
        width=1320,
        height=840,
        min_size=(960, 620),
        background_color=_resolve_initial_bg_color(),
        js_api=js_api,
    )
    assert window is not None
    js_api.set_window(window)

    def on_shown() -> None:
        _register_ui_process(args.hub_url, APP_NAME)

    window.events.shown += on_shown

    start_kwargs: dict[str, Any] = {
        "gui": "edgechromium",
        "storage_path": str(WEBVIEW_STORAGE_DIR),
        "private_mode": False,
    }
    if icon_path.is_file():
        start_kwargs["icon"] = str(icon_path)

    # Closing X destroys the window and lets this child process exit -> 0 MB WebView2 RAM!
    webview.start(**start_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
