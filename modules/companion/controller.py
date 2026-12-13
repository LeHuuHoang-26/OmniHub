"""Lifecycle controller for the embedded OmniMediaSaver Companion server on 127.0.0.1:17892."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from core.paths import COMPANION_PORT
from core.resource_manager import resource_manager
from .server import (
    CompanionState,
    create_app,
    load_saved_output_dir,
    validate_and_set_output_dir,
)

logger = logging.getLogger(__name__)


class CompanionController:
    """Runs the extension companion aiohttp site inside the core daemon's asyncio loop."""

    def __init__(self, port: int = COMPANION_PORT) -> None:
        self.port = port
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._app: web.Application | None = None
        self._last_error: str = ""

    def is_running(self) -> bool:
        return self._runner is not None and self._site is not None

    @property
    def state(self) -> CompanionState | None:
        return self._app["state"] if self._app is not None else None

    async def start(self) -> bool:
        if self.is_running():
            return True
        self._last_error = ""
        output_root = load_saved_output_dir() or (Path.home() / "Downloads" / "OmniMediaSaver")
        app = create_app(
            output_root,
            persist_config=True,
            semaphore=resource_manager.download_sem,
        )
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        try:
            await site.start()
        except Exception as exc:
            await runner.cleanup()
            self._last_error = f"Không mở được cổng {self.port}: {exc}"
            logger.error(self._last_error)
            return False

        self._app = app
        self._runner = runner
        self._site = site
        logger.info("OmniMedia Companion running on http://127.0.0.1:%s", self.port)
        return True

    async def stop(self) -> None:
        if self._app is not None:
            st: CompanionState = self._app["state"]
            for jid, proc in list(st.job_procs.items()):
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                st.job_procs.pop(jid, None)
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
        self._site = None
        self._runner = None
        self._app = None
        logger.info("OmniMedia Companion stopped")

    def get_status(self) -> dict[str, Any]:
        st = self.state
        if st is None:
            saved_dir = load_saved_output_dir() or (Path.home() / "Downloads" / "OmniMediaSaver")
            return {
                "running": False,
                "port": self.port,
                "output_dir": str(saved_dir),
                "active_jobs": 0,
                "total_jobs": 0,
                "ffmpeg": False,
                "ytdlp": False,
                "deno": False,
                "error": self._last_error,
            }
        jobs = list(st.jobs.values())
        active = sum(1 for j in jobs if j.get("status") in ("queued", "running"))
        return {
            "running": True,
            "port": self.port,
            "output_dir": str(st.output_root),
            "active_jobs": active,
            "total_jobs": len(jobs),
            "ffmpeg": bool(st.ffmpeg_path),
            "ytdlp": bool(st.ytdlp_version),
            "deno": bool(st.deno_path),
            "ytdlp_version": st.ytdlp_version or "",
            "error": self._last_error,
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        st = self.state
        if st is None:
            return []
        return sorted(st.jobs.values(), key=lambda j: j.get("created_at", 0), reverse=True)

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        st = self.state
        if st is None or job_id not in st.jobs:
            return None
        st.update_job(job_id, status="cancelled", message="Đã hủy")
        proc = st.job_procs.get(job_id)
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        return st.jobs[job_id]

    def set_output_dir(self, raw_dir: str) -> str:
        st = self.state
        if st is None:
            temp_state = CompanionState(Path.home() / "Downloads" / "OmniMediaSaver", persist_config=True)
            resolved = validate_and_set_output_dir(temp_state, raw_dir)
            return str(resolved)
        resolved = validate_and_set_output_dir(st, raw_dir)
        return str(resolved)


companion_controller = CompanionController()
