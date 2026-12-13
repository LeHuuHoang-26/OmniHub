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
    APP_NAME,
    APP_USER_MODEL_ID,
    ASSETS_DIR,
    HUB_HOST,
    HUB_PORT,
    HUB_URL,
    LOG_PATH,
    MUTEX_NAME,
    RUN_REG_PATH,
    RUN_VALUE_NAME,
    ensure_base_dirs,
    get_python_exe,
)
from core.win_job import (  # noqa: E402
    UI_SUBPROCESS_FLAGS,
    assign_pid_to_job,
    focus_hwnd,
    get_job_object,
    get_process_ram_mb,
    set_windows_app_id,
)

if os.name == "nt":
    import winreg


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
        sys.stdout = open(resolved, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(resolved, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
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
            exe = get_python_exe(windowless=True)
            script = str(PROJECT_ROOT / "omnihub.py")
            winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, f'"{exe}" "{script}" --minimized')
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE_NAME)
            except FileNotFoundError:
                pass


class UIWindowController:
    """Spawns and tracks the ephemeral ui_window.py PyWebView process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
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

    def show(self, tab: str | None = None) -> bool:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                focus_hwnd(self._hwnd)
                return True

            url = f"{HUB_URL}/?tab={tab}" if tab else HUB_URL
            cmd = [
                get_python_exe(windowless=True),
                str(PROJECT_ROOT / "ui_window.py"),
                "--url",
                url,
                "--hub-url",
                HUB_URL,
            ]
            kwargs: dict[str, Any] = {}
            if UI_SUBPROCESS_FLAGS:
                kwargs["creationflags"] = UI_SUBPROCESS_FLAGS

            self._hwnd = 0
            self._proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT), **kwargs)
            assign_pid_to_job(self._proc.pid)
            return True

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._hwnd = 0
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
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
        from hub_app import app as hub_fastapi_app, set_ui_callbacks
        from modules.companion.controller import companion_controller

        ui_controller = UIWindowController()
        resource_manager.bind(ui_controller=ui_controller)
        set_ui_callbacks(ui_controller.show, ui_controller.register)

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
            _http_post_json("/api/hub/window/show", {"tab": tab})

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
            ui_controller.close()
            server.should_exit = True
            try:
                icon.stop()
            except Exception:
                pass

        menu = pystray.Menu(
            pystray.MenuItem("Mở OmniHub", lambda _i, _m: open_tab(None), default=True),
            pystray.MenuItem("LumiScan (Lịch học)", lambda _i, _m: open_tab("lumiscan")),
            pystray.MenuItem("Telegram Downloader", lambda _i, _m: open_tab("telegram")),
            pystray.MenuItem("Facebook Downloader", lambda _i, _m: open_tab("facebook")),
            pystray.MenuItem("Bot chạy ngầm", lambda _i, _m: open_tab("bot")),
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

        if not start_minimized:
            ui_controller.show(initial_tab)

        try:
            icon.run()
        finally:
            set_ui_callbacks(None, None)
            ui_controller.close()
            server.should_exit = True
            server_thread.join(timeout=5.0)
            get_job_object().close()

        return 0
    finally:
        _release_mutex(mutex)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OmniHub Core Daemon & System Tray")
    parser.add_argument("--minimized", action="store_true", help="Chạy ẩn hoàn toàn dưới System Tray")
    parser.add_argument("--tab", default=None, help="Tab mặc định khi mở (lumiscan|telegram|facebook|extension|system)")
    args = parser.parse_args(argv)
    return run_daemon(start_minimized=args.minimized, initial_tab=args.tab)


if __name__ == "__main__":
    raise SystemExit(main())
