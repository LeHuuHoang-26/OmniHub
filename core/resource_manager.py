"""Central Resource Governance: semaphores, idle TTL watchdog, cache pruning, and telemetry."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import gc
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

from .paths import (
    DATA_DIR,
    HUB_CONFIG_PATH,
    LUMI_DATA_DIR,
    TG_DATA_DIR,
    ensure_base_dirs,
    find_deno,
    find_ffmpeg,
    find_llama_server,
)
from .win_job import get_job_object, get_process_ram_mb, query_gpu_vram, trim_working_set

logger = logging.getLogger(__name__)


@dataclass
class HubConfig:
    max_downloads: int = 2
    max_ffmpeg: int = 1
    ocr_ttl_sec: int = 180
    ai_ttl_sec: int = 180
    tg_idle_sec: int = 480
    thumb_cache_max_mb: int = 100
    companion_enabled: bool = True
    ai_model_path: str = ""
    ai_vram_guard_mb: int = 2200
    ai_cpu_threads: int = 4

    def normalize(self) -> "HubConfig":
        self.max_downloads = max(1, min(4, int(self.max_downloads or 2)))
        self.max_ffmpeg = max(1, min(2, int(self.max_ffmpeg or 1)))
        self.ocr_ttl_sec = max(30, min(1800, int(self.ocr_ttl_sec or 180)))
        self.ai_ttl_sec = max(30, min(1800, int(self.ai_ttl_sec or 180)))
        self.tg_idle_sec = max(60, min(3600, int(self.tg_idle_sec or 480)))
        self.thumb_cache_max_mb = max(20, min(1000, int(self.thumb_cache_max_mb or 100)))
        self.companion_enabled = bool(self.companion_enabled)
        self.ai_model_path = (self.ai_model_path or "").strip()
        self.ai_vram_guard_mb = max(1000, min(16000, int(self.ai_vram_guard_mb or 2200)))
        self.ai_cpu_threads = max(1, min(16, int(self.ai_cpu_threads or 4)))
        return self


def load_hub_config() -> HubConfig:
    ensure_base_dirs()
    if not HUB_CONFIG_PATH.is_file():
        cfg = HubConfig().normalize()
        save_hub_config(cfg)
        return cfg
    try:
        raw = json.loads(HUB_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return HubConfig().normalize()
        cfg = HubConfig(
            max_downloads=raw.get("max_downloads", 2),
            max_ffmpeg=raw.get("max_ffmpeg", 1),
            ocr_ttl_sec=raw.get("ocr_ttl_sec", 180),
            ai_ttl_sec=raw.get("ai_ttl_sec", 180),
            tg_idle_sec=raw.get("tg_idle_sec", 480),
            thumb_cache_max_mb=raw.get("thumb_cache_max_mb", 100),
            companion_enabled=raw.get("companion_enabled", True),
            ai_model_path=raw.get("ai_model_path", ""),
            ai_vram_guard_mb=raw.get("ai_vram_guard_mb", 2200),
            ai_cpu_threads=raw.get("ai_cpu_threads", 4),
        )
        return cfg.normalize()
    except Exception:
        return HubConfig().normalize()


def save_hub_config(cfg: HubConfig) -> HubConfig:
    ensure_base_dirs()
    cfg.normalize()
    tmp = HUB_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, HUB_CONFIG_PATH)
    return cfg


def get_dir_size_bytes(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    total = 0
    for root, _dirs, files in os.walk(directory):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def prune_directory_lru(directories: list[Path], max_bytes: int) -> dict[str, int | float]:
    """Delete oldest files across given directories until total size <= max_bytes."""
    entries: list[tuple[float, int, Path]] = []
    total_before = 0
    for d in directories:
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            if p.is_file():
                try:
                    st = p.stat()
                    total_before += st.st_size
                    entries.append((st.st_mtime, st.st_size, p))
                except OSError:
                    pass

    if total_before <= max_bytes:
        return {"deleted": 0, "freed_mb": 0.0, "total_mb": round(total_before / (1024 * 1024), 2)}

    entries.sort(key=lambda item: item[0])  # oldest first
    deleted = 0
    freed = 0
    current = total_before
    for _mtime, size, path in entries:
        if current <= max_bytes:
            break
        try:
            path.unlink()
            current -= size
            freed += size
            deleted += 1
        except OSError:
            pass

    return {
        "deleted": deleted,
        "freed_mb": round(freed / (1024 * 1024), 2),
        "total_mb": round(current / (1024 * 1024), 2),
    }


class ResourceManager:
    """Coordinates global concurrency limits, idle worker unloads, and cache pruning."""

    def __init__(self) -> None:
        self.config: HubConfig = load_hub_config()
        self.download_sem = asyncio.Semaphore(self.config.max_downloads)
        self.ffmpeg_sem = asyncio.Semaphore(self.config.max_ffmpeg)
        self.ocr_sem = asyncio.Semaphore(1)
        self.ai_sem = asyncio.Semaphore(1)

        self.ocr_manager: Any = None
        self.ai_manager: Any = None
        self.tg_service: Any = None
        self.tg_downloader: Any = None
        self.fb_manager: Any = None
        self.fb_preview_service: Any = None
        self.bot_manager: Any = None
        self.companion_controller: Any = None
        self.ui_controller: Any = None

        self._watchdog_task: asyncio.Task[None] | None = None
        self._last_cache_prune = 0.0
        self._bin_cache: dict[str, bool] = {}
        self._bin_cache_ts = 0.0
        self._storage_cache: tuple[int, int] = (0, 0)
        self._storage_cache_ts = 0.0

    def bind(
        self,
        *,
        ocr_manager: Any = None,
        ai_manager: Any = None,
        tg_service: Any = None,
        tg_downloader: Any = None,
        fb_manager: Any = None,
        fb_preview_service: Any = None,
        bot_manager: Any = None,
        companion_controller: Any = None,
        ui_controller: Any = None,
    ) -> None:
        if ocr_manager is not None:
            self.ocr_manager = ocr_manager
        if ai_manager is not None:
            self.ai_manager = ai_manager
        if tg_service is not None:
            self.tg_service = tg_service
        if tg_downloader is not None:
            self.tg_downloader = tg_downloader
        if fb_manager is not None:
            self.fb_manager = fb_manager
        if fb_preview_service is not None:
            self.fb_preview_service = fb_preview_service
        if bot_manager is not None:
            self.bot_manager = bot_manager
        if companion_controller is not None:
            self.companion_controller = companion_controller
        if ui_controller is not None:
            self.ui_controller = ui_controller

    def update_config(self, updates: dict[str, Any]) -> HubConfig:
        old_dl = self.config.max_downloads
        old_ff = self.config.max_ffmpeg
        for field_name in (
            "max_downloads",
            "max_ffmpeg",
            "ocr_ttl_sec",
            "ai_ttl_sec",
            "tg_idle_sec",
            "thumb_cache_max_mb",
            "companion_enabled",
            "ai_model_path",
            "ai_vram_guard_mb",
            "ai_cpu_threads",
        ):
            if field_name in updates and updates[field_name] is not None:
                setattr(self.config, field_name, updates[field_name])

        save_hub_config(self.config)
        if self.config.max_downloads != old_dl:
            self.download_sem = asyncio.Semaphore(self.config.max_downloads)
        if self.config.max_ffmpeg != old_ff:
            self.ffmpeg_sem = asyncio.Semaphore(self.config.max_ffmpeg)
        return self.config

    def start_watchdog(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._watchdog_loop(), name="omnihub-watchdog")

    async def stop_watchdog(self) -> None:
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None

    async def _watchdog_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                if self.ocr_manager is not None:
                    await self.ocr_manager.unload_if_idle(self.config.ocr_ttl_sec)
                if self.ai_manager is not None:
                    await self.ai_manager.unload_if_idle(self.config.ai_ttl_sec)
                if self.tg_service is not None:
                    has_jobs = bool(self.tg_downloader and self.tg_downloader.has_active_jobs())
                    has_ui = bool(self.ui_controller and self.ui_controller.is_running())
                    await self.tg_service.disconnect_if_idle(
                        self.config.tg_idle_sec,
                        has_active_jobs=has_jobs,
                        ui_open=has_ui,
                    )
                now = time.monotonic()
                if now - self._last_cache_prune >= 600:
                    self._last_cache_prune = now
                    await asyncio.to_thread(self.prune_cache_now)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Resource watchdog tick error: %s", exc)

    def prune_cache_now(self) -> dict[str, int | float]:
        max_bytes = self.config.thumb_cache_max_mb * 1024 * 1024
        dirs = [TG_DATA_DIR / "thumbs", TG_DATA_DIR / "previews", DATA_DIR / "fb_thumbs"]
        res = prune_directory_lru(dirs, max_bytes)
        self._storage_cache_ts = 0.0
        return res

    async def release_memory_now(self) -> dict[str, Any]:
        before_mb = get_process_ram_mb(os.getpid())
        actions: list[str] = []

        if self.ocr_manager is not None and self.ocr_manager.is_running():
            await self.ocr_manager.unload()
            actions.append("ocr_unloaded")

        if self.ai_manager is not None and self.ai_manager.is_running():
            await self.ai_manager.unload()
            actions.append("ai_unloaded")

        if self.tg_service is not None:
            self.tg_service.clear_memory_caches()
            has_jobs = bool(self.tg_downloader and self.tg_downloader.has_active_jobs())
            if not has_jobs and self.tg_service.is_connected():
                await self.tg_service.disconnect_idle()
                actions.append("telegram_disconnected")

        if self.fb_preview_service is not None:
            self.fb_preview_service.clear_caches()
            actions.append("fb_preview_cleared")

        gc.collect()
        trim_working_set()
        self._storage_cache_ts = 0.0
        after_mb = get_process_ram_mb(os.getpid())
        return {
            "ok": True,
            "before_daemon_mb": before_mb,
            "after_daemon_mb": after_mb,
            "actions": actions,
        }

    def get_telemetry(self, include_gpu: bool = False) -> dict[str, Any]:
        daemon_pid = os.getpid()
        daemon_ram = get_process_ram_mb(daemon_pid)

        ui_status = (
            self.ui_controller.get_status()
            if self.ui_controller is not None
            else {"running": False, "pid": None, "ram_mb": 0.0}
        )
        ocr_status = (
            self.ocr_manager.get_status()
            if self.ocr_manager is not None
            else {"status": "stopped", "pid": None, "ram_mb": 0.0, "idle_sec": 0}
        )
        ai_status = (
            self.ai_manager.get_status()
            if self.ai_manager is not None
            else {"running": False, "status": "stopped", "pid": None, "ram_mb": 0.0}
        )
        companion_status = (
            self.companion_controller.get_status()
            if self.companion_controller is not None
            else {"running": False, "port": 17892, "active_jobs": 0}
        )
        tg_connected = bool(self.tg_service and self.tg_service.is_connected())
        tg_active_jobs = int(self.tg_downloader.active_job_count()) if self.tg_downloader else 0
        fb_active_jobs = int(self.fb_manager.active_job_count()) if self.fb_manager else 0

        now = time.monotonic()
        if not self._bin_cache or (now - self._bin_cache_ts) >= 30.0:
            self._bin_cache = {
                "ffmpeg": bool(find_ffmpeg()),
                "deno": bool(find_deno()),
                "llama_server": bool(find_llama_server()),
            }
            self._bin_cache_ts = now

        if self._storage_cache_ts == 0.0 or (now - self._storage_cache_ts) >= 30.0:
            tg_bytes = get_dir_size_bytes(TG_DATA_DIR / "thumbs") + get_dir_size_bytes(TG_DATA_DIR / "previews")
            lumi_bytes = get_dir_size_bytes(LUMI_DATA_DIR)
            self._storage_cache = (tg_bytes, lumi_bytes)
            self._storage_cache_ts = now

        tg_cache_bytes, lumi_data_bytes = self._storage_cache

        payload: dict[str, Any] = {
            "daemon": {
                "pid": daemon_pid,
                "ram_mb": daemon_ram,
                "job_object_active": get_job_object().active,
                "ffmpeg": self._bin_cache["ffmpeg"],
                "deno": self._bin_cache["deno"],
                "llama_server": self._bin_cache["llama_server"],
            },
            "ui": ui_status,
            "ocr": ocr_status,
            "ai": ai_status,
            "companion": companion_status,
            "telegram": {
                "connected": tg_connected,
                "active_jobs": tg_active_jobs,
            },
            "facebook": {
                "active_jobs": fb_active_jobs,
            },
            "bots": {
                "running": int(self.bot_manager.active_count()) if self.bot_manager else 0,
                "total": int(self.bot_manager.total_count()) if self.bot_manager else 0,
            },
            "storage": {
                "tg_cache_mb": round(tg_cache_bytes / (1024 * 1024), 2),
                "tg_cache_max_mb": self.config.thumb_cache_max_mb,
                "lumiscan_data_kb": round(lumi_data_bytes / 1024, 1),
                "data_dir": str(DATA_DIR),
            },
            "config": asdict(self.config),
        }
        if include_gpu:
            payload["gpu"] = query_gpu_vram()
        return payload


resource_manager = ResourceManager()
