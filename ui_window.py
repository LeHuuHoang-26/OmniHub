"""Ephemeral PyWebView Desktop Window child process (terminates cleanly on X to free 100% UI RAM)."""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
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
    DATA_DIR,
    HUB_URL,
    LUMI_DATA_DIR,
    PROJECT_ROOT as CORE_PROJECT_ROOT,
    WEBVIEW_STORAGE_DIR,
    build_internal_cmd,
)
from core.win_job import (  # noqa: E402
    find_hwnd_by_pid,
    focus_hwnd,
    get_foreground_hwnd,
    get_work_area,
    is_hwnd_maximized,
    set_windows_app_id,
    trim_working_set,
)


def should_auto_show_mini(
    bg_mode: str,
    mini_url: str,
    bot_state: dict[str, Any] | None,
    *,
    require_playing: bool = True,
) -> bool:
    """Show Mini-Player automatically only in mini mode when a music track is active (and playing)."""
    if bg_mode != "mini" or not (mini_url or "").strip():
        return False
    if not isinstance(bot_state, dict) or not (bot_state.get("current_track") or bot_state.get("track_id")):
        return False
    if require_playing and not bot_state.get("playing"):
        return False
    return True


def resolve_mini_on_main_hide(
    bg_mode: str,
    mini_url: str,
    bot_state: dict[str, Any] | None,
    *,
    mini_already_visible: bool,
) -> str:
    """Decide 'keep' | 'show' | 'hide' for Mini-Player when main window hides to tray.

    If user explicitly detached Mini-Player while OmniHub was open (mini_already_visible=True),
    keep it open regardless of bg_mode='audio' or paused/transient clock state, unless no track exists.
    """
    if mini_already_visible:
        if isinstance(bot_state, dict) and not (bot_state.get("current_track") or bot_state.get("track_id")):
            return "hide"
        return "keep"
    if should_auto_show_mini(bg_mode, mini_url, bot_state, require_playing=True):
        return "show"
    return "hide"


def parse_ipc_command(raw_line: str) -> dict[str, Any] | None:
    """Parse a JSON-line command sent over stdin from the parent daemon."""
    text = (raw_line or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict) or not obj.get("cmd"):
        return None
    return obj


def make_closing_handler(
    window: Any,
    state_dict: dict[str, Any],
    trim_fn: Callable[[], Any] = trim_working_set,
) -> Callable[[], bool]:
    """Intercept close button to hide to tray instead of destroying WebView2 unless force_close."""

    def _on_closing() -> bool:
        if state_dict.get("force_close"):
            return True
        try:
            window.hide()
        except Exception:
            pass
        try:
            trim_fn()
        except Exception:
            pass
        return False

    return _on_closing


def _dialog_const(name: str) -> Any:
    if hasattr(webview, "FileDialog"):
        return getattr(webview.FileDialog, name)
    return getattr(webview, f"{name}_DIALOG")


def _find_window_hwnd(title: str, window: Any = None) -> int:
    if os.name != "nt":
        return 0
    try:
        native = getattr(window, "native", None) if window is not None else None
        handle = getattr(native, "Handle", None) if native is not None else None
        if handle is not None:
            to_i64 = getattr(handle, "ToInt64", None)
            hwnd_val = int(to_i64()) if callable(to_i64) else int(handle)
            if hwnd_val:
                return hwnd_val
    except Exception:
        pass
    try:
        return int(find_hwnd_by_pid(os.getpid(), title) or 0)
    except Exception:
        return 0


def _register_ui_process(hub_url: str, title: str, window: Any = None) -> None:
    hwnd = _find_window_hwnd(title, window)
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
        self._overlay_cb: dict[str, Callable[..., Any]] = {}

    def set_window(self, window: webview.Window) -> None:
        self._window = window

    def set_overlay_handlers(self, handlers: dict[str, Callable[..., Any]]) -> None:
        self._overlay_cb = dict(handlers)

    def show_mini_player(self, url: str = "") -> None:
        fn = self._overlay_cb.get("show_mini")
        if fn:
            fn(url)

    def hide_mini_player(self) -> None:
        fn = self._overlay_cb.get("hide_mini")
        if fn:
            fn()

    def hide_quick_chat(self) -> None:
        fn = self._overlay_cb.get("hide_chat")
        if fn:
            fn()

    def resize_quick_chat(self, height: int) -> None:
        fn = self._overlay_cb.get("resize_chat")
        if fn:
            fn(height)

    def show_main_window(self, tab: str = "bot") -> None:
        fn = self._overlay_cb.get("show_main")
        if fn:
            fn(tab)

    def set_bot_bg_mode(self, mode: str, mini_url: str = "") -> None:
        fn = self._overlay_cb.get("set_bg_mode")
        if fn:
            fn(mode, mini_url)

    def sync_mini_if_hidden(self, url: str = "") -> None:
        fn = self._overlay_cb.get("sync_mini_if_hidden")
        if fn:
            fn(url)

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
            "extension": ("Tệp Extension JSON ZIP (*.json;*.zip)", "Tất cả file (*.*)"),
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
        was_max = is_hwnd_maximized(_find_window_hwnd(APP_NAME, win)) if win is not None else False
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
                build_internal_cmd("snip"),
                cwd=str(CORE_PROJECT_ROOT),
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
                    if was_max:
                        hwnd = _find_window_hwnd(APP_NAME, win)
                        if hwnd:
                            focus_hwnd(hwnd, maximize=True)
                        else:
                            win.restore()
                    else:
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
    parser = argparse.ArgumentParser(description="OmniHub Warm-Resident PyWebView Window")
    parser.add_argument("--url", default=HUB_URL)
    parser.add_argument("--hub-url", default=HUB_URL)
    parser.add_argument("--hidden", action="store_true", help="Khởi tạo ẩn sẵn để mở lại tức thì")
    args = parser.parse_args()

    set_windows_app_id(APP_USER_MODEL_ID)
    WEBVIEW_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    icon_path = ASSETS_DIR / "omnihub.ico"

    js_api = HubDesktopApi()
    bg_color = _resolve_initial_bg_color()
    window = webview.create_window(
        APP_NAME,
        url=args.url,
        width=1320,
        height=840,
        min_size=(960, 620),
        hidden=bool(args.hidden),
        background_color=bg_color,
        js_api=js_api,
    )
    assert window is not None
    js_api.set_window(window)

    left, top, right, bottom = get_work_area()
    mini_w, mini_h = 360, 224
    chat_w, chat_h = 560, 168
    mini_win = webview.create_window(
        "OmniHub Mini-Player",
        html="<html></html>",
        width=mini_w,
        height=mini_h,
        x=max(left + 12, right - mini_w - 18),
        y=max(top + 12, bottom - mini_h - 18),
        resizable=True,
        min_size=(280, 175),
        hidden=True,
        frameless=True,
        easy_drag=False,
        on_top=True,
        background_color="#0D0B0A",
        js_api=js_api,
    )
    chat_win = webview.create_window(
        "OmniHub Quick Chat",
        html="<html></html>",
        width=chat_w,
        height=chat_h,
        x=left + max(0, (right - left - chat_w) // 2),
        y=top + max(28, int((bottom - top) * 0.14)),
        resizable=True,
        min_size=(520, 120),
        hidden=True,
        frameless=True,
        easy_drag=False,
        on_top=True,
        background_color=bg_color,
        js_api=js_api,
    )

    init_bg_mode = "mini"
    try:
        ov_path = DATA_DIR / "bot_overlay.json"
        if ov_path.is_file():
            raw_ov = json.loads(ov_path.read_text(encoding="utf-8"))
            if isinstance(raw_ov, dict) and raw_ov.get("bg_mode") in ("mini", "audio"):
                init_bg_mode = str(raw_ov["bg_mode"])
    except Exception:
        pass

    state: dict[str, Any] = {
        "force_close": False,
        "was_maximized": False,
        "main_hidden": bool(args.hidden),
        "hwnd": 0,
        "mini_hwnd": 0,
        "chat_hwnd": 0,
        "bg_mode": init_bg_mode,
        "mini_url": "",
        "chat_url": "",
        "mini_loaded_url": "",
        "chat_loaded_url": "",
        "mini_visible": False,
        "chat_visible": False,
        "chat_height": chat_h,
        "chat_shown_at": 0.0,
        "chat_resized_at": 0.0,
        "pending_mini_on_chat_hide": "",
        "chat_deactivate_bound": False,
        "chat_deactivate_handler": None,
    }
    loaded_event = threading.Event()
    overlay_queue: queue.Queue[dict[str, Any]] = queue.Queue()

    def _win_handle(win_obj: Any) -> int:
        if win_obj is None:
            return 0
        try:
            native = getattr(win_obj, "native", None)
            handle = getattr(native, "Handle", None) if native is not None else None
            if handle is not None:
                to_i64 = getattr(handle, "ToInt64", None)
                return int(to_i64()) if callable(to_i64) else int(handle)
        except Exception:
            pass
        return 0

    def _post_bot_sink(target_url: str, sink: str, *, async_fire: bool = False) -> None:
        clean = (target_url or "").strip()
        if not clean:
            return

        def _send() -> None:
            try:
                parts = urlsplit(clean)
                if parts.scheme not in ("http", "https") or not parts.netloc:
                    return
                ctrl_url = f"{parts.scheme}://{parts.netloc}/api/control"
                req = urllib.request.Request(
                    ctrl_url,
                    data=json.dumps({"action": "set_sink", "active_sink": sink}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=0.5):
                    pass
            except Exception:
                pass

        if async_fire:
            threading.Thread(target=_send, daemon=True).start()
        else:
            _send()

    def _fetch_bot_clock(fallback_url: str = "") -> dict[str, Any] | None:
        clean = (fallback_url or "").strip()
        if not clean:
            return None
        try:
            parts = urlsplit(clean)
            if parts.scheme not in ("http", "https") or parts.hostname not in ("127.0.0.1", "localhost", "::1") or not parts.netloc:
                return None
            clock_url = f"{parts.scheme}://{parts.netloc}/api/clock"
            with urllib.request.urlopen(clock_url, timeout=0.35) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _fetch_bot_state(state_api: str = "", fallback_url: str = "") -> dict[str, Any] | None:
        target = (state_api or "").strip()
        if not target and fallback_url:
            try:
                parts = urlsplit(fallback_url.strip())
                if parts.scheme in ("http", "https") and parts.hostname in ("127.0.0.1", "localhost", "::1") and parts.netloc:
                    target = f"{parts.scheme}://{parts.netloc}/api/state"
            except Exception:
                target = ""
        if not target:
            return None
        try:
            parts = urlsplit(target)
            if parts.scheme not in ("http", "https") or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
                return None
            with urllib.request.urlopen(target, timeout=0.4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _fetch_overlay_status() -> tuple[str, str, dict[str, Any] | None]:
        try:
            with urllib.request.urlopen(f"{args.hub_url.rstrip('/')}/api/hub/bot-overlay/config", timeout=0.4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                bg = data.get("bg_mode") if data.get("bg_mode") in ("mini", "audio") else state["bg_mode"]
                ui = (data.get("active_ui_bot") or {}).get("ui") or {}
                m_url = str(ui.get("mini_url") or "")
                s_api = str(ui.get("state_api") or "")
                bot_state = (_fetch_bot_clock(m_url) or _fetch_bot_state(s_api, m_url)) if m_url else None
                return bg, m_url, bot_state
        except Exception:
            m_url = str(state.get("mini_url") or "")
            bot_state = (_fetch_bot_clock(m_url) or _fetch_bot_state(fallback_url=m_url)) if m_url else None
            return str(state.get("bg_mode") or "mini"), m_url, bot_state

    def _prewarm_mini() -> None:
        if mini_win is None or state.get("force_close"):
            return
        try:
            with urllib.request.urlopen(f"{args.hub_url.rstrip('/')}/api/hub/bot-overlay/config", timeout=0.4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("bg_mode") in ("mini", "audio"):
                    state["bg_mode"] = data["bg_mode"]
                m_url = str(((data.get("active_ui_bot") or {}).get("ui") or {}).get("mini_url") or "")
                if m_url:
                    state["mini_url"] = m_url
                    if state["mini_loaded_url"] != m_url:
                        state["mini_loaded_url"] = m_url
                        mini_win.load_url(m_url)
        except Exception:
            pass

    def _show_mini(
        url: str = "",
        require_playing: bool = False,
        preloaded_state: dict[str, Any] | None = None,
    ) -> None:
        if mini_win is None or state.get("force_close"):
            return
        target = (url or state.get("mini_url") or "").strip()
        if not target:
            return
        bot_state = preloaded_state if isinstance(preloaded_state, dict) else (_fetch_bot_clock(target) or _fetch_bot_state(fallback_url=target))
        if (
            not isinstance(bot_state, dict)
            or not (bot_state.get("current_track") or bot_state.get("track_id"))
            or (require_playing and not bot_state.get("playing"))
        ):
            _hide_mini()
            return
        state["mini_url"] = target
        try:
            if state["mini_loaded_url"] != target:
                state["mini_loaded_url"] = target
                mini_win.load_url(target)
        except Exception:
            pass
        _post_bot_sink(target, "mini", async_fire=bool(bot_state.get("main_active")))
        try:
            mini_win.show()
            state["mini_visible"] = True
            mh = int(state.get("mini_hwnd") or 0) or _win_handle(mini_win)
            if mh:
                state["mini_hwnd"] = mh
        except Exception:
            pass

    def _hide_mini() -> None:
        if mini_win is None or not state.get("mini_visible"):
            return
        state["mini_visible"] = False
        try:
            mini_win.hide()
        except Exception:
            pass
        _post_bot_sink(str(state.get("mini_url") or ""), "main", async_fire=True)

    def _bind_chat_deactivate() -> None:
        if chat_win is None or state["chat_deactivate_bound"]:
            return
        try:
            native = getattr(chat_win, "native", None)
            if native is None:
                return

            def _on_deactivate(_sender: Any, _evt: Any) -> None:
                if state["chat_visible"] and not state.get("force_close"):
                    overlay_queue.put_nowait({"cmd": "chat_deactivated"})

            state["chat_deactivate_handler"] = _on_deactivate
            native.Deactivate += _on_deactivate
            state["chat_deactivate_bound"] = True
        except Exception:
            pass

    def _show_chat(url: str = "") -> None:
        if chat_win is None or state.get("force_close"):
            return
        target = (url or state.get("chat_url") or "").strip()
        if not target:
            return
        state["chat_url"] = target
        try:
            if state["chat_loaded_url"] != target:
                state["chat_loaded_url"] = target
                chat_win.load_url(target)
        except Exception:
            pass
        target_h = max(150, min(540, int(state.get("chat_height") or chat_h)))
        try:
            l2, t2, r2, b2 = get_work_area()
            pos_x = l2 + max(0, (r2 - l2 - chat_w) // 2)
            pref_y = t2 + max(28, int((b2 - t2) * 0.14))
            pos_y = max(t2 + 8, min(pref_y, max(t2 + 8, b2 - target_h - 12)))
            chat_win.move(pos_x, pos_y)
        except Exception:
            pass
        try:
            chat_win.show()
            state["chat_visible"] = True
            state["chat_shown_at"] = time.monotonic()
            _bind_chat_deactivate()
            if abs(target_h - chat_h) >= 4:
                try:
                    chat_win.resize(chat_w, target_h)
                    state["chat_resized_at"] = time.monotonic()
                except Exception:
                    pass
            ch = int(state.get("chat_hwnd") or 0) or _win_handle(chat_win)
            if ch:
                state["chat_hwnd"] = ch
                focus_hwnd(ch)
                if get_foreground_hwnd() != ch:
                    time.sleep(0.03)
                    focus_hwnd(ch)
        except Exception:
            pass

    def _hide_chat() -> None:
        if chat_win is None or not state.get("chat_visible"):
            return
        state["chat_visible"] = False
        try:
            chat_win.hide()
        except Exception:
            pass
        pending_mini = str(state.pop("pending_mini_on_chat_hide", "") or "").strip()
        if pending_mini and state.get("main_hidden") and not state.get("force_close"):
            overlay_queue.put_nowait({"cmd": "sync_mini_if_hidden", "url": pending_mini})

    def _resize_chat(height: int) -> None:
        if chat_win is None or state.get("force_close"):
            return
        try:
            clamped = max(150, min(540, int(height)))
            prev_h = int(state.get("chat_height") or chat_h)
            state["chat_height"] = clamped
            if not state.get("chat_visible") or abs(clamped - prev_h) < 4:
                return
            l2, t2, r2, b2 = get_work_area()
            pos_x = l2 + max(0, (r2 - l2 - chat_w) // 2)
            pref_y = t2 + max(28, int((b2 - t2) * 0.14))
            pos_y = max(t2 + 8, min(pref_y, max(t2 + 8, b2 - clamped - 12)))
            chat_win.move(pos_x, pos_y)
            chat_win.resize(chat_w, clamped)
            state["chat_resized_at"] = time.monotonic()
        except Exception:
            pass

    def _set_bg_mode(mode: str, mini_url: str = "") -> None:
        if mode in ("mini", "audio"):
            state["bg_mode"] = mode
        if mini_url:
            state["mini_url"] = mini_url
            if mini_win is not None and state.get("mini_loaded_url") != mini_url and not state.get("force_close"):
                try:
                    state["mini_loaded_url"] = mini_url
                    mini_win.load_url(mini_url)
                except Exception:
                    pass

    def _show_main(tab: str | None = None) -> None:
        if state.get("force_close"):
            return
        _hide_mini()
        _hide_chat()
        hwnd = int(state.get("hwnd") or 0) or _find_window_hwnd(APP_NAME, window)
        want_max = bool(state.get("was_maximized")) or (bool(hwnd) and is_hwnd_maximized(hwnd))
        try:
            window.show()
        except Exception:
            pass
        # PyWebView WinForms restore() resets FormWindowState.Maximized back to Normal
        if not want_max:
            try:
                window.restore()
            except Exception:
                pass
        hwnd = int(state.get("hwnd") or 0) or _find_window_hwnd(APP_NAME, window)
        if hwnd:
            state["hwnd"] = hwnd
            focus_hwnd(hwnd, maximize=want_max)
            if get_foreground_hwnd() != hwnd:
                time.sleep(0.04)
                focus_hwnd(hwnd, maximize=want_max)
            _register_ui_process(args.hub_url, APP_NAME, window)
        state["main_hidden"] = False
        state["was_maximized"] = False
        if tab:
            loaded_event.wait(timeout=4.0)
            try:
                window.evaluate_js(
                    f"window.__omnihubSwitchTab && window.__omnihubSwitchTab({json.dumps(str(tab))})"
                )
            except Exception:
                pass

    # All JS->Python overlay callbacks MUST return immediately via overlay_queue (prevents WebView2/WinForms deadlock)
    js_api.set_overlay_handlers(
        {
            "show_mini": lambda url="": overlay_queue.put_nowait({"cmd": "show_mini", "url": url}),
            "hide_mini": lambda: overlay_queue.put_nowait({"cmd": "hide_mini"}),
            "hide_chat": lambda: overlay_queue.put_nowait({"cmd": "hide_chat"}),
            "resize_chat": lambda h: overlay_queue.put_nowait({"cmd": "resize_chat", "height": h}),
            "show_main": lambda tab="bot": overlay_queue.put_nowait({"cmd": "show", "tab": tab}),
            "set_bg_mode": lambda mode, mini_url="": overlay_queue.put_nowait(
                {"cmd": "set_bg_mode", "bg_mode": mode, "mini_url": mini_url}
            ),
            "sync_mini_if_hidden": lambda url="": overlay_queue.put_nowait(
                {"cmd": "sync_mini_if_hidden", "url": url}
            ),
        }
    )

    if mini_win is not None:
        mini_win.events.closing += make_closing_handler(mini_win, state, trim_fn=lambda: None)
    if chat_win is not None:
        chat_win.events.closing += make_closing_handler(chat_win, state, trim_fn=lambda: None)

    def on_shown() -> None:
        hwnd = _find_window_hwnd(APP_NAME, window)
        if hwnd:
            state["hwnd"] = hwnd
        _register_ui_process(args.hub_url, APP_NAME, window)

    def on_loaded() -> None:
        loaded_event.set()
        hwnd = _find_window_hwnd(APP_NAME, window)
        if hwnd and not state["hwnd"]:
            state["hwnd"] = hwnd
            _register_ui_process(args.hub_url, APP_NAME, window)
        if not state.get("mini_loaded_url"):
            overlay_queue.put_nowait({"cmd": "prewarm_mini"})

    base_close_handler = make_closing_handler(window, state)

    def on_main_closing() -> bool:
        if not state.get("force_close"):
            hwnd = int(state.get("hwnd") or 0) or _find_window_hwnd(APP_NAME, window)
            if hwnd:
                state["hwnd"] = hwnd
                state["was_maximized"] = is_hwnd_maximized(hwnd)
        keep_open = base_close_handler()
        if not keep_open:
            state["main_hidden"] = True
            # Never perform network I/O or show secondary windows synchronously inside WinForms FormClosing
            overlay_queue.put_nowait({"cmd": "after_main_hide"})
        return keep_open

    window.events.shown += on_shown
    window.events.loaded += on_loaded
    window.events.closing += on_main_closing

    def _process_command(cmd_obj: dict[str, Any]) -> bool:
        cmd = str(cmd_obj.get("cmd") or "").strip().lower()
        if cmd == "show":
            _show_main(cmd_obj.get("tab"))
            return True
        if cmd == "hide":
            hwnd = int(state.get("hwnd") or 0) or _find_window_hwnd(APP_NAME, window)
            if hwnd:
                state["hwnd"] = hwnd
                state["was_maximized"] = is_hwnd_maximized(hwnd)
            state["main_hidden"] = True
            try:
                window.hide()
            except Exception:
                pass
            try:
                trim_working_set()
            except Exception:
                pass
            return True
        if cmd == "prewarm_mini":
            _prewarm_mini()
            return True
        if cmd == "after_main_hide":
            cached_url = str(state.get("mini_url") or "").strip()
            cached_bg = str(state.get("bg_mode") or "mini")
            if cached_url and cached_bg in ("mini", "audio"):
                bg = cached_bg
                active_mini_url = cached_url
                bot_state = _fetch_bot_clock(cached_url)
                if bot_state is None:
                    bg, active_mini_url, bot_state = _fetch_overlay_status()
            else:
                bg, active_mini_url, bot_state = _fetch_overlay_status()
            state["bg_mode"] = bg
            if active_mini_url:
                state["mini_url"] = active_mini_url
            decision = resolve_mini_on_main_hide(
                bg,
                active_mini_url,
                bot_state,
                mini_already_visible=bool(state.get("mini_visible")),
            )
            if decision == "keep" and not state.get("force_close"):
                if active_mini_url:
                    _post_bot_sink(active_mini_url, "mini", async_fire=True)
            elif decision == "show" and not state.get("force_close"):
                _show_mini(active_mini_url, require_playing=True, preloaded_state=bot_state)
            else:
                _hide_mini()
            return True
        if cmd == "sync_mini_if_hidden":
            if state.get("main_hidden") and not state.get("force_close"):
                target = str(cmd_obj.get("url") or state.get("mini_url") or "").strip()
                if state.get("chat_visible"):
                    state["pending_mini_on_chat_hide"] = target
                    return True
                bg, active_mini_url, bot_state = _fetch_overlay_status()
                state["bg_mode"] = bg
                if active_mini_url:
                    state["mini_url"] = active_mini_url
                target = str(cmd_obj.get("url") or active_mini_url or "").strip()
                if should_auto_show_mini(bg, target, bot_state, require_playing=True):
                    _show_mini(target, require_playing=True, preloaded_state=bot_state)
            return True
        if cmd == "show_mini":
            _show_mini(str(cmd_obj.get("url") or ""))
            return True
        if cmd == "hide_mini":
            _hide_mini()
            return True
        if cmd == "toggle_mini":
            if state["mini_visible"]:
                _hide_mini()
            else:
                _show_mini(str(cmd_obj.get("url") or ""))
            return True
        if cmd == "show_chat":
            _show_chat(str(cmd_obj.get("url") or ""))
            return True
        if cmd == "hide_chat":
            _hide_chat()
            return True
        if cmd == "chat_deactivated":
            time.sleep(0.10)
            now = time.monotonic()
            if (now - float(state.get("chat_resized_at") or 0.0)) < 0.35:
                return True
            fg_hwnd = get_foreground_hwnd()
            chat_hwnd = int(state.get("chat_hwnd") or 0)
            mini_hwnd = int(state.get("mini_hwnd") or 0)
            if (
                state["chat_visible"]
                and (now - float(state["chat_shown_at"] or 0.0)) > 0.35
                and fg_hwnd not in (chat_hwnd, mini_hwnd)
            ):
                _hide_chat()
            return True
        if cmd == "toggle_chat":
            if state["chat_visible"]:
                _hide_chat()
            else:
                _show_chat(str(cmd_obj.get("url") or ""))
            return True
        if cmd == "resize_chat":
            _resize_chat(int(cmd_obj.get("height") or chat_h))
            return True
        if cmd == "set_bg_mode":
            _set_bg_mode(str(cmd_obj.get("bg_mode") or ""), str(cmd_obj.get("mini_url") or ""))
            return True
        if cmd == "quit":
            state["force_close"] = True
            for win_obj in (chat_win, mini_win, window):
                if win_obj is not None:
                    try:
                        win_obj.destroy()
                    except Exception:
                        pass
            return False
        return True

    def overlay_worker() -> None:
        while True:
            cmd_obj = overlay_queue.get()
            try:
                if not _process_command(cmd_obj):
                    return
            except Exception:
                pass

    def start_stdin_listener() -> None:
        threading.Thread(target=overlay_worker, name="omnihub-overlay-worker", daemon=True).start()
        if sys.stdin is None:
            return
        try:
            for raw_line in sys.stdin:
                cmd_obj = parse_ipc_command(raw_line)
                if cmd_obj is None:
                    continue
                overlay_queue.put_nowait(cmd_obj)
                if str(cmd_obj.get("cmd") or "").strip().lower() == "quit":
                    return
        except Exception:
            pass
        # Parent stdin closed (daemon exited) -> force destroy cleanly
        overlay_queue.put_nowait({"cmd": "quit"})

    start_kwargs: dict[str, Any] = {
        "gui": "edgechromium",
        "storage_path": str(WEBVIEW_STORAGE_DIR),
        "private_mode": False,
    }
    if icon_path.is_file():
        start_kwargs["icon"] = str(icon_path)

    # Keep WebView2 warm when X is pressed; quit cleanly only on Tray Quit or parent exit
    webview.start(start_stdin_listener, **start_kwargs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
