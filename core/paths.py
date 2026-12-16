"""Centralized paths, constants, and portable binary discovery for OmniHub."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = (
    Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent)).resolve()
    if IS_FROZEN
    else Path(__file__).resolve().parent.parent
)
PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if IS_FROZEN
    else Path(__file__).resolve().parent.parent
)
DATA_DIR = Path(os.environ.get("OMNIHUB_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
TG_DATA_DIR = DATA_DIR / "telegram"
LUMI_DATA_DIR = DATA_DIR / "lumiscan"
WEBVIEW_STORAGE_DIR = DATA_DIR / "webview"
BIN_DIR = PROJECT_ROOT / "bin"
MODELS_DIR = PROJECT_ROOT / "models"
ASSETS_DIR = BUNDLE_ROOT / "assets"
WEB_DIR = BUNDLE_ROOT / "web"
LOG_PATH = DATA_DIR / "omnihub.log"
HUB_CONFIG_PATH = DATA_DIR / "hub_config.json"

HUB_HOST = "127.0.0.1"
HUB_PORT = int(os.environ.get("OMNIHUB_PORT", "8765"))
COMPANION_PORT = int(os.environ.get("OMNIHUB_COMPANION_PORT", "17892"))
HUB_URL = f"http://{HUB_HOST}:{HUB_PORT}"

APP_NAME = "OmniHub"
APP_USER_MODEL_ID = "OmniHub.Desktop.Suite"
MUTEX_NAME = "Local\\OmniHubSingleInstanceMutex"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "OmniHub"


def ensure_base_dirs() -> None:
    for d in (DATA_DIR, TG_DATA_DIR, LUMI_DATA_DIR, WEBVIEW_STORAGE_DIR, BIN_DIR, MODELS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def get_python_exe(windowless: bool = False) -> str:
    """Return the unified .venv python.exe or pythonw.exe path (or current executable when frozen)."""
    if IS_FROZEN:
        return sys.executable
    scripts_dir = PROJECT_ROOT / ".venv" / "Scripts"
    target = scripts_dir / ("pythonw.exe" if windowless else "python.exe")
    if target.is_file():
        return str(target)
    fallback = scripts_dir / "python.exe"
    if fallback.is_file():
        return str(fallback)
    return sys.executable


def build_internal_cmd(mode: str, *extra_args: str, windowless: bool = False) -> list[str]:
    """Build subprocess argv for internal workers/tools in both dev (.venv) and frozen (.exe) modes."""
    clean = (mode or "").strip().lower()
    if IS_FROZEN:
        return [sys.executable, f"--internal-{clean}", *extra_args]
    if clean == "ui":
        return [get_python_exe(windowless=True), str(PROJECT_ROOT / "ui_window.py"), *extra_args]
    if clean == "ocr":
        return [get_python_exe(windowless=False), "-m", "workers.ocr_worker", *extra_args]
    if clean == "snip":
        return [get_python_exe(windowless=False), "-m", "workers.snip_tool", *extra_args]
    if clean == "ytdlp":
        return [get_python_exe(windowless=False), "-m", "yt_dlp", *extra_args]
    if clean == "pick-folder":
        return [get_python_exe(windowless=False), str(PROJECT_ROOT / "omnihub.py"), "--internal-pick-folder", *extra_args]
    return [get_python_exe(windowless=windowless), *extra_args]


def find_ffmpeg() -> str | None:
    """Locate ffmpeg executable from PATH, local bin/, or common Windows locations."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = [
        BIN_DIR / "ffmpeg.exe",
        Path(r"D:\Anothers\msys2\ucrt64\bin\ffmpeg.exe"),
        Path(r"C:\msys64\ucrt64\bin\ffmpeg.exe"),
        Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def find_deno() -> str | None:
    """Locate deno executable for yt-dlp JS challenge solving."""
    local_bin = BIN_DIR / "deno.exe"
    if local_bin.is_file():
        return str(local_bin)
    found = shutil.which("deno")
    if found:
        return found
    home_bin = Path.home() / ".deno" / "bin" / "deno.exe"
    if home_bin.is_file():
        return str(home_bin)
    return None


def find_llama_server() -> str | None:
    """Locate portable llama-server binary if present."""
    exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
    for candidate in (BIN_DIR / "llama" / exe_name, BIN_DIR / exe_name):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("llama-server")


def list_gguf_models() -> list[dict[str, str | float]]:
    """Return all .gguf models in OmniHub/models sorted by name."""
    if not MODELS_DIR.is_dir():
        return []
    models: list[dict[str, str | float]] = []
    for path in sorted(MODELS_DIR.glob("*.gguf")):
        try:
            size_mb = round(path.stat().st_size / (1024 * 1024), 1)
        except OSError:
            size_mb = 0.0
        models.append({"name": path.name, "path": str(path), "size_mb": size_mb})
    return models
