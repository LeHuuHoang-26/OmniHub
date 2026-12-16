"""Dedicated per-browser persistent auth profile manager for LnkScan (0 MB idle RAM)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
import shutil
import subprocess
from typing import Any
from urllib.parse import urlparse

from core.paths import DATA_DIR
from .config import load_lnkscan_config, save_lnkscan_config
from .media_utils import list_chromium_browsers, resolve_chromium_browser


def get_auth_profile_dir(browser_id: str = "edge") -> Path:
    bid = (browser_id or "edge").strip().lower()
    specific = DATA_DIR / f"lnkscan_profile_{bid}"
    legacy = DATA_DIR / "lnkscan_profile"
    if bid == "edge" and not specific.exists() and legacy.exists():
        return legacy
    return specific


class LnkScanProfileManager:
    """Manages isolated per-browser auth profiles (Chrome, Edge, Brave, Cốc Cốc)."""

    def __init__(self, profile_dir: Path | None = None) -> None:
        self._custom_dir = profile_dir
        self._login_procs: dict[str, subprocess.Popen[Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, browser_id: str) -> asyncio.Lock:
        lock = self._locks.get(browser_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[browser_id] = lock
        return lock

    def resolve_browser(self, browser: str | None = None) -> dict[str, str] | None:
        pref = (browser or "").strip().lower()
        if not pref:
            pref = load_lnkscan_config().auth_browser
        return resolve_chromium_browser(pref)

    def profile_dir_for(self, browser_id: str = "edge") -> Path:
        if self._custom_dir is not None:
            return self._custom_dir
        return get_auth_profile_dir(browser_id)

    def _effective_bid(self, browser: str | None = None) -> str:
        spec = self.resolve_browser(browser)
        return spec["id"] if spec else "edge"

    def is_login_open(self, browser: str | None = None) -> bool:
        bid = self._effective_bid(browser)
        proc = self._login_procs.get(bid)
        return proc is not None and proc.poll() is None

    def _has_profile_dir(self, d: Path) -> bool:
        return d.is_dir() and ((d / "Default").is_dir() or (d / "Local State").is_file())

    def has_profile(self, browser: str | None = None) -> bool:
        bid = self._effective_bid(browser)
        return self._has_profile_dir(self.profile_dir_for(bid))

    def _dir_size_mb(self, d: Path) -> float:
        if not d.is_dir():
            return 0.0
        total = 0
        try:
            for p in d.rglob("*"):
                if p.is_file():
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return round(total / (1024 * 1024), 1)

    def profile_size_mb(self, browser: str | None = None) -> float:
        bid = self._effective_bid(browser)
        return self._dir_size_mb(self.profile_dir_for(bid))

    def status(self, browser: str | None = None) -> dict[str, Any]:
        cfg = load_lnkscan_config()
        spec = self.resolve_browser(browser or cfg.auth_browser)
        bid = spec["id"] if spec else "edge"
        bname = spec["name"] if spec else "Chưa tìm thấy trình duyệt"
        pdir = self.profile_dir_for(bid)

        avail_out: list[dict[str, Any]] = []
        for b in list_chromium_browsers():
            bd = self.profile_dir_for(b["id"])
            proc = self._login_procs.get(b["id"])
            avail_out.append(
                {
                    "id": b["id"],
                    "name": b["name"],
                    "has_profile": self._has_profile_dir(bd),
                    "size_mb": self._dir_size_mb(bd),
                    "login_open": proc is not None and proc.poll() is None,
                }
            )

        return {
            "configured_browser": cfg.auth_browser,
            "selected_browser": bid,
            "selected_browser_name": bname,
            "has_profile": self._has_profile_dir(pdir),
            "login_open": self.is_login_open(bid),
            "size_mb": self._dir_size_mb(pdir),
            "path": str(pdir),
            "browser_available": bool(spec),
            "available_browsers": avail_out,
        }

    def open_login_browser(self, url: str = "https://mypikpak.com", browser: str | None = None) -> dict[str, Any]:
        target = (url or "https://mypikpak.com").strip()
        if urlparse(target).scheme.lower() not in ("http", "https"):
            raise ValueError("Đường dẫn đăng nhập phải bắt đầu bằng http:// hoặc https://")

        spec = self.resolve_browser(browser)
        if not spec:
            raise RuntimeError("Không tìm thấy Google Chrome, Microsoft Edge, Brave hoặc Cốc Cốc trên máy.")

        bid = spec["id"]
        if browser and browser in ("auto", "chrome", "edge", "brave", "coccoc"):
            cfg = load_lnkscan_config()
            if cfg.auth_browser != browser:
                cfg.auth_browser = browser
                save_lnkscan_config(cfg)

        pdir = self.profile_dir_for(bid)
        pdir.mkdir(parents=True, exist_ok=True)
        already = self.is_login_open(bid)
        proc = subprocess.Popen(
            [
                spec["path"],
                f"--user-data-dir={pdir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                target,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if not already:
            self._login_procs[bid] = proc
        return {"ok": True, "already_open": already, **self.status(bid)}

    def clear_profile(self, browser: str | None = None) -> dict[str, Any]:
        bid = self._effective_bid(browser)
        lock = self._lock_for(bid)
        if self.is_login_open(bid) or lock.locked():
            raise RuntimeError("Hãy đóng cửa sổ trình duyệt đăng nhập trước khi xóa hồ sơ.")
        pdir = self.profile_dir_for(bid)
        if pdir.is_dir():
            shutil.rmtree(pdir, ignore_errors=False)
        return {"ok": True, **self.status(bid)}

    @asynccontextmanager
    async def acquire_for_headless(self, browser: str | None = None) -> AsyncIterator[tuple[Path, str]]:
        spec = self.resolve_browser(browser)
        if not spec:
            raise RuntimeError("Không tìm thấy trình duyệt Chromium để chạy ngầm.")
        bid = spec["id"]
        async with self._lock_for(bid):
            if self.is_login_open(bid):
                raise RuntimeError(
                    f"Cửa sổ {spec['name']} đăng nhập đang mở. Hãy đóng cửa sổ trình duyệt đó rồi quét lại."
                )
            pdir = self.profile_dir_for(bid)
            pdir.mkdir(parents=True, exist_ok=True)
            port_file = pdir / "DevToolsActivePort"
            if port_file.exists():
                try:
                    port_file.unlink()
                except OSError:
                    pass
            try:
                yield pdir, spec["path"]
            finally:
                if port_file.exists():
                    try:
                        port_file.unlink()
                    except OSError:
                        pass


lnkscan_profile_manager = LnkScanProfileManager()
