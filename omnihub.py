"""OmniHub Core Daemon + Windows System Tray (single lightweight background process)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from typing import Any

from PIL import Image
import pystray
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.paths import (  # noqa: E402
    APP_USER_MODEL_ID,
    ASSETS_DIR,
    HUB_HOST,
    HUB_PORT,
    HUB_URL,
    IS_FROZEN,
    LOG_PATH,
    MUTEX_NAME,
    PROJECT_ROOT,
    RUN_REG_PATH,
    RUN_VALUE_NAME,
    build_internal_cmd,
    ensure_base_dirs,
    get_python_exe,
)
from core.win_job import (  # noqa: E402
    GlobalHotkeyManager,
    UI_SUBPROCESS_FLAGS,
    allow_set_foreground_window,
    assign_pid_to_job,
    focus_hwnd,
    get_job_object,
    get_process_ram_mb,
    set_windows_app_id,
)

if os.name == "nt":
    import winreg


class _LoggerStream:
    """Line-buffered stream routing windowless stdout/stderr through logging (prevents WinError 32 rollover lock)."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, target_logger: logging.Logger, level: int) -> None:
        self._logger = target_logger
        self._level = level
        self._buf = ""

    def write(self, data: str) -> int:
        if not data:
            return 0
        text = str(data)
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            clean = line.rstrip("\r")
            if clean:
                self._logger.log(self._level, clean)
        return len(text)

    def flush(self) -> None:
        clean = self._buf.strip()
        self._buf = ""
        if clean:
            self._logger.log(self._level, clean)

    def isatty(self) -> bool:
        return False


def setup_logging() -> Path:
    ensure_base_dirs()
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    resolved = str(LOG_PATH.resolve())
    existing = {
        getattr(h, "baseFilename", None)
        for h in root_logger.handlers
        if isinstance(h, RotatingFileHandler)
    }
    if resolved not in existing:
        handler = RotatingFileHandler(
            resolved,
            maxBytes=2_000_000,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger.addHandler(handler)

    if sys.stdout is None:
        sys.stdout = _LoggerStream(logging.getLogger("omnihub.stdout"), logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = _LoggerStream(logging.getLogger("omnihub.stderr"), logging.ERROR)  # type: ignore[assignment]
    return LOG_PATH


def is_server_running(host: str = HUB_HOST, port: int = HUB_PORT, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _http_post_json(path: str, payload: dict[str, Any] | None = None, timeout: float = 2.0) -> dict[str, Any] | None:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{HUB_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _acquire_single_instance_mutex() -> Any:
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def _release_mutex(handle: Any) -> None:
    if os.name == "nt" and handle and handle is not True:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def is_autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    if os.name != "nt":
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH) as key:
        if enabled:
            if IS_FROZEN:
                cmd_val = f'"{sys.executable}" --minimized'
            else:
                exe = get_python_exe(windowless=True)
                script = str(PROJECT_ROOT / "omnihub.py")
                cmd_val = f'"{exe}" "{script}" --minimized'
            winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd_val)
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass


class UIWindowController:
    """Manages the warm-resident ui_window.py PyWebView process for instant tray reopen."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._hwnd: int = 0

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def register(self, pid: int, hwnd: int) -> None:
        with self._lock:
            if self._proc is not None and self._proc.pid == pid and hwnd:
                self._hwnd = hwnd

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            pid = self._proc.pid if running and self._proc else None
            ram_mb = get_process_ram_mb(pid) if running else 0.0
            return {"running": running, "pid": pid, "ram_mb": ram_mb}

    def _spawn(self, *, tab: str | None = None, hidden: bool = False) -> bool:
        url = f"{HUB_URL}/?tab={tab}" if tab else HUB_URL
        cmd = build_internal_cmd(
            "ui",
            "--url",
            url,
            "--hub-url",
            HUB_URL,
            windowless=True,
        )
        if hidden:
            cmd.append("--hidden")
        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
        }
        if UI_SUBPROCESS_FLAGS:
            kwargs["creationflags"] = UI_SUBPROCESS_FLAGS

        self._hwnd = 0
        self._proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), **kwargs)
        assign_pid_to_job(self._proc.pid)
        return True

    def _send_ipc(self, payload: dict[str, Any]) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            return True
        except Exception:
            return False

    def prewarm(self) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            return self._spawn(hidden=True)

    def show(self, tab: str | None = None) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                allow_set_foreground_window(self._proc.pid)
                sent = self._send_ipc({"cmd": "show", "tab": tab})
                if sent:
                    return True
                if self._hwnd:
                    focus_hwnd(self._hwnd)
            allow_set_foreground_window(None)
            return self._spawn(tab=tab, hidden=False)

    def send_overlay(self, payload: dict[str, Any]) -> bool:
        cmd = str(payload.get("cmd") or "").strip().lower()
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if cmd in ("hide_mini", "hide_chat"):
                    return True
                self._spawn(hidden=True)
            if self._proc is not None and self._proc.poll() is None:
                if cmd in ("show_chat", "toggle_chat", "show_mini", "toggle_mini"):
                    allow_set_foreground_window(self._proc.pid)
                return self._send_ipc(payload)
            return False

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._hwnd = 0
        if proc is not None and proc.poll() is None:
            pid = proc.pid
            try:
                if proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                proc.wait(timeout=1.5)
                return
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                pass
            if proc.poll() is None:
                if os.name == "nt" and pid:
                    try:
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=2.0,
                            creationflags=UI_SUBPROCESS_FLAGS,
                        )
                    except Exception:
                        pass
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass


def _load_tray_image() -> Image.Image:
    png_path = ASSETS_DIR / "omnihub.png"
    if png_path.is_file():
        return Image.open(png_path)
    return Image.new("RGB", (64, 64), (14, 165, 233))


def run_daemon(start_minimized: bool = False, initial_tab: str | None = None) -> int:
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        if not start_minimized:
            allow_set_foreground_window(None)
            res = _http_post_json("/api/hub/window/show", {"tab": initial_tab})
            if not res or not res.get("ok"):
                webbrowser.open(f"{HUB_URL}/?tab={initial_tab}" if initial_tab else HUB_URL)
        return 0

    try:
        set_windows_app_id(APP_USER_MODEL_ID)
        log_path = setup_logging()
        logger = logging.getLogger(__name__)
        get_job_object()

        # Import FastAPI app only inside the single primary daemon instance
        from core.resource_manager import resource_manager
        from hub_app import app as hub_fastapi_app, load_bot_overlay_config, set_ui_callbacks
        from modules.bot.manager import bot_manager
        from modules.companion.controller import companion_controller
        from modules.lumiscan.core.notifier import lumiscan_notifier

        ui_controller = UIWindowController()
        resource_manager.bind(ui_controller=ui_controller)

        def _dispatch_hotkey() -> None:
            active = bot_manager.get_active_ui_bot()
            if active and active.get("ui", {}).get("chat_url"):
                ui_controller.send_overlay({"cmd": "toggle_chat", "url": active["ui"]["chat_url"]})
            else:
                ui_controller.show("bot")

        def on_global_hotkey() -> None:
            threading.Thread(target=_dispatch_hotkey, name="omnihub-hotkey-dispatch", daemon=True).start()

        ov_cfg = load_bot_overlay_config()
        hotkey_mgr = GlobalHotkeyManager(ov_cfg["hotkey"], on_global_hotkey)
        hotkey_mgr.start()
        set_ui_callbacks(
            ui_controller.show,
            ui_controller.register,
            overlay_cb=ui_controller.send_overlay,
            hotkey_cb=hotkey_mgr.set_hotkey,
        )

        logger.info("Starting OmniHub Core Daemon on %s (minimized=%s)", HUB_URL, start_minimized)

        uv_config = uvicorn.Config(
            hub_fastapi_app,
            host=HUB_HOST,
            port=HUB_PORT,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(uv_config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        server_thread = threading.Thread(target=server.run, name="omnihub-uvicorn", daemon=True)
        server_thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if is_server_running():
                break
            time.sleep(0.1)

        def open_tab(tab: str | None) -> None:
            ui_controller.show(tab)

        def toggle_companion(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
            _http_post_json("/api/companion/toggle", {})

        def release_ram(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
            _http_post_json("/api/hub/release-ram", {})

        def toggle_autostart(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
            try:
                set_autostart(not is_autostart_enabled())
            except Exception:
                logger.exception("Không thể cập nhật tự khởi động cùng Windows")

        def open_log(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
            if not log_path.exists():
                log_path.touch()
            os.startfile(str(log_path))

        def on_quit(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
            logger.info("Stopping OmniHub Core Daemon...")
            watchdog = threading.Timer(6.0, lambda: os._exit(0))
            watchdog.daemon = True
            watchdog.start()
            server.should_exit = True
            try:
                icon.visible = False
            except Exception:
                pass
            try:
                icon.stop()
            except Exception:
                pass

        menu = pystray.Menu(
            pystray.MenuItem("Mở OmniHub", lambda _i, _m: open_tab(None), default=True),
            pystray.MenuItem("LumiScan (Lịch học)", lambda _i, _m: open_tab("lumiscan")),
            pystray.MenuItem("Telegram Downloader", lambda _i, _m: open_tab("telegram")),
            pystray.MenuItem("LnkScan (Quét Link)", lambda _i, _m: open_tab("lnkscan")),
            pystray.MenuItem("Bot chạy ngầm", lambda _i, _m: open_tab("bot")),
            pystray.MenuItem("Khung Chat nhanh (Alt+M)", lambda _i, _m: on_global_hotkey()),
            pystray.MenuItem("Hệ thống & AI Local", lambda _i, _m: open_tab("system")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Extension Companion (:17892)",
                toggle_companion,
                checked=lambda _item: companion_controller.is_running(),
            ),
            pystray.MenuItem("Giải phóng RAM ngay", release_ram),
            pystray.MenuItem(
                "Khởi động cùng Windows (chạy ẩn)",
                toggle_autostart,
                checked=lambda _item: is_autostart_enabled(),
            ),
            pystray.MenuItem("Xem file log", open_log),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Thoát hẳn OmniHub", on_quit),
        )

        icon = pystray.Icon("OmniHub", _load_tray_image(), "OmniHub", menu=menu)

        def _send_tray_notify(title: str, message: str) -> bool:
            try:
                icon.notify(message, title)
                return True
            except Exception:
                return False

        lumiscan_notifier.bind_sender(_send_tray_notify)
        lumiscan_notifier.start()

        if not start_minimized:
            ui_controller.show(initial_tab)
        else:
            threading.Thread(target=ui_controller.prewarm, name="omnihub-ui-prewarm", daemon=True).start()

        try:
            icon.run()
        finally:
            lumiscan_notifier.stop()
            lumiscan_notifier.bind_sender(None)
            hotkey_mgr.stop()
            set_ui_callbacks(None, None, None, None)
            ui_controller.close()
            server.should_exit = True
            server_thread.join(timeout=4.0)
            get_job_object().close()

        return 0
    finally:
        _release_mutex(mutex)


def _dispatch_internal(raw_args: list[str]) -> int | None:
    """Handle self-invoked internal worker modes for frozen PyInstaller .exe builds."""
    if not raw_args:
        return None
    flag = raw_args[0]
    rest = raw_args[1:]
    if flag.startswith("--internal-"):
        for _stream in (sys.stdin, sys.stdout, sys.stderr):
            try:
                if _stream is not None and hasattr(_stream, "reconfigure"):
                    _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if flag == "--internal-ui":
        import ui_window

        sys.argv = [sys.argv[0], *rest]
        return int(ui_window.main() or 0)
    if flag == "--internal-ocr":
        from workers import ocr_worker

        sys.argv = [sys.argv[0], *rest]
        return int(ocr_worker.main() or 0)
    if flag == "--internal-snip":
        from workers import snip_tool

        sys.argv = [sys.argv[0], *rest]
        return int(snip_tool.main() or 0)
    if flag == "--internal-ytdlp":
        import yt_dlp

        try:
            yt_dlp.main(rest)
            return 0
        except SystemExit as exc:
            return int(exc.code) if isinstance(exc.code, int) else 0
    if flag == "--internal-pick-folder":
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        init_dir = rest[0] if rest else ""
        picked = filedialog.askdirectory(initialdir=init_dir, title="Chọn thư mục lưu OmniMedia Saver")
        print(picked or "")
        root.destroy()
        return 0
    return None


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    internal_rc = _dispatch_internal(raw_args)
    if internal_rc is not None:
        return internal_rc
    parser = argparse.ArgumentParser(description="OmniHub Core Daemon & System Tray")
    parser.add_argument("--minimized", action="store_true", help="Chạy ẩn hoàn toàn dưới System Tray")
    parser.add_argument("--tab", default=None, help="Tab mặc định khi mở (lumiscan|telegram|lnkscan|extension|bot|system)")
    args = parser.parse_args(raw_args)
    return run_daemon(start_minimized=args.minimized, initial_tab=args.tab)


if __name__ == "__main__":
    raise SystemExit(main())
