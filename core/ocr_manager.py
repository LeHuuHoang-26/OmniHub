"""Lifecycle manager for the on-demand OCR worker subprocess (0 MB RAM when idle)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from .paths import PROJECT_ROOT, build_internal_cmd
from .win_job import SUBPROCESS_FLAGS, assign_pid_to_job, get_process_ram_mb

logger = logging.getLogger(__name__)


class OCRWorkerManager:
    """Spawns workers.ocr_worker on first image scan and unloads it after TTL inactivity."""

    def __init__(self, ocr_semaphore: asyncio.Semaphore | None = None) -> None:
        self._sem = ocr_semaphore or asyncio.Semaphore(1)
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._status: str = "stopped"  # stopped | starting | ready | busy
        self._last_used: float = 0.0
        self._last_error: str = ""

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def get_status(self) -> dict[str, Any]:
        running = self.is_running()
        if not running and self._status != "stopped":
            self._status = "stopped"
        pid = self._proc.pid if running and self._proc else None
        ram_mb = get_process_ram_mb(pid) if running else 0.0
        idle_sec = round(max(0.0, time.monotonic() - self._last_used), 1) if running and self._last_used else 0.0
        return {
            "running": running,
            "status": self._status if running else "stopped",
            "pid": pid,
            "ram_mb": ram_mb,
            "idle_sec": idle_sec,
            "last_error": self._last_error,
        }

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        if self.is_running():
            assert self._proc is not None
            return self._proc

        self._status = "starting"
        self._last_error = ""
        kwargs: dict[str, Any] = {}
        if SUBPROCESS_FLAGS:
            kwargs["creationflags"] = SUBPROCESS_FLAGS

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = await asyncio.create_subprocess_exec(
            *build_internal_cmd("ocr"),
            cwd=str(PROJECT_ROOT),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        assign_pid_to_job(proc.pid)
        self._proc = proc
        logger.info("Spawned OCR worker subprocess PID=%s", proc.pid)

        assert proc.stdout is not None
        try:
            ready_raw = await asyncio.wait_for(proc.stdout.readline(), timeout=45.0)
        except asyncio.TimeoutError as exc:
            await self._force_kill()
            self._last_error = "OCR worker khởi động quá thời gian."
            logger.error("%s", self._last_error)
            raise RuntimeError(self._last_error) from exc

        if not ready_raw:
            stderr_tail = ""
            if proc.stderr:
                stderr_tail = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()
            await self._force_kill()
            self._last_error = f"OCR worker thoát sớm: {stderr_tail or 'unknown error'}"
            logger.error("%s", self._last_error)
            raise RuntimeError(self._last_error)

        try:
            ready_msg = json.loads(ready_raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            await self._force_kill()
            self._last_error = f"OCR worker trả về dữ liệu không hợp lệ: {exc}"
            logger.error("%s", self._last_error)
            raise RuntimeError(self._last_error) from exc

        if not ready_msg.get("ready"):
            err = ready_msg.get("error") or "Không thể nạp engine OCR."
            await self._force_kill()
            self._last_error = str(err)
            logger.error("OCR worker init failed: %s", self._last_error)
            raise RuntimeError(self._last_error)

        self._status = "ready"
        self._last_used = time.monotonic()
        logger.info("OCR worker ready (PID=%s)", proc.pid)
        return proc

    async def scan_image(self, image_path: str) -> dict[str, Any]:
        async with self._sem:
            async with self._lock:
                proc = await self._ensure_started()
                assert proc.stdin is not None and proc.stdout is not None
                self._status = "busy"
                self._last_used = time.monotonic()
                t0 = time.monotonic()
                try:
                    req_line = json.dumps({"cmd": "scan", "image_path": image_path}, ensure_ascii=True) + "\n"
                    proc.stdin.write(req_line.encode("utf-8"))
                    await proc.stdin.drain()
                    resp_raw = await asyncio.wait_for(proc.stdout.readline(), timeout=120.0)
                except Exception as exc:
                    await self._force_kill()
                    self._last_error = f"Lỗi giao tiếp OCR worker: {exc}"
                    logger.error("%s", self._last_error)
                    raise RuntimeError(self._last_error) from exc

                if not resp_raw:
                    await self._force_kill()
                    self._last_error = "OCR worker bị ngắt khi đang quét ảnh."
                    logger.error("%s", self._last_error)
                    raise RuntimeError(self._last_error)

                resp = json.loads(resp_raw.decode("utf-8", errors="replace"))
                self._last_used = time.monotonic()
                self._status = "ready"
                if not resp.get("ok"):
                    err_msg = str(resp.get("error") or "OCR thất bại.")
                    self._last_error = err_msg
                    logger.error("OCR scan failed: %s", err_msg)
                    raise RuntimeError(err_msg)
                elapsed = time.monotonic() - t0
                courses = resp.get("result", {}).get("courses") if isinstance(resp.get("result"), dict) else None
                logger.info("OCR scan completed in %.2fs (courses=%s)", elapsed, len(courses) if isinstance(courses, list) else "?")
                return resp["result"]

    async def unload_if_idle(self, ttl_sec: int) -> bool:
        if not self.is_running() or self._status == "busy":
            return False
        if self._last_used and (time.monotonic() - self._last_used) >= ttl_sec:
            logger.info("Unloading idle OCR worker after %ss inactivity", ttl_sec)
            await self.unload()
            return True
        return False

    async def unload(self) -> None:
        async with self._lock:
            await self._force_kill()

    async def _force_kill(self) -> None:
        proc = self._proc
        self._proc = None
        self._status = "stopped"
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.write(b'{"cmd":"quit"}\n')
                await proc.stdin.drain()
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=2.5)
        except Exception:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
