"""On-demand Local AI Worker (llama-server portable) with GTX 1650 VRAM Guard & idle auto-unload."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import socket
import time
from typing import Any

import httpx

from core.paths import BIN_DIR, MODELS_DIR, find_llama_server, list_gguf_models
from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job, get_process_ram_mb, query_gpu_vram

logger = logging.getLogger(__name__)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        return json.loads(raw[start : end + 1])
    return json.loads(raw)


class AIWorkerManager:
    """Manages an ephemeral llama-server process (0 MB RAM / 0 MB VRAM when idle)."""

    def __init__(self, resource_manager: Any) -> None:
        self._rm = resource_manager
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int | None = None
        self._mode: str = "stopped"  # stopped | gpu | cpu
        self._status: str = "stopped"  # stopped | starting | ready | busy
        self._last_used: float = 0.0
        self._last_error: str = ""

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def resolve_model_path(self) -> str | None:
        configured = (self._rm.config.ai_model_path or "").strip()
        if configured and Path(configured).is_file():
            return str(Path(configured).resolve())
        models = list_gguf_models()
        if models:
            return str(models[0]["path"])
        return None

    def get_status(self) -> dict[str, Any]:
        running = self.is_running()
        if not running:
            self._status = "stopped"
            self._mode = "stopped"
        pid = self._proc.pid if running and self._proc else None
        binary = find_llama_server()
        model_path = self.resolve_model_path()
        idle_sec = round(max(0.0, time.monotonic() - self._last_used), 1) if running and self._last_used else 0.0
        return {
            "running": running,
            "status": self._status if running else "stopped",
            "mode": self._mode if running else "stopped",
            "pid": pid,
            "ram_mb": get_process_ram_mb(pid) if running else 0.0,
            "idle_sec": idle_sec,
            "binary_found": bool(binary),
            "binary_path": binary or "",
            "expected_bin_dir": str(BIN_DIR),
            "model_found": bool(model_path),
            "model_path": model_path or "",
            "expected_models_dir": str(MODELS_DIR),
            "available_models": list_gguf_models(),
            "vram_guard_mb": self._rm.config.ai_vram_guard_mb,
            "last_error": self._last_error,
        }

    async def _ensure_started(self) -> str:
        if self.is_running() and self._port:
            return f"http://127.0.0.1:{self._port}"

        binary = find_llama_server()
        if not binary:
            self._last_error = (
                f"Chưa có llama-server.exe trong {BIN_DIR}. "
                "Hãy tải llama.cpp bản Windows CUDA/Vulkan và chép llama-server.exe vào thư mục bin/."
            )
            raise RuntimeError(self._last_error)

        model_path = self.resolve_model_path()
        if not model_path:
            self._last_error = (
                f"Chưa có model .gguf trong {MODELS_DIR}. "
                "Khuyên dùng Qwen2.5-3B-Instruct-Q4_K_M.gguf (~1.9 GB) cho GTX 1650 4 GB VRAM."
            )
            raise RuntimeError(self._last_error)

        # Mutual exclusion: release idle OCR worker RAM before starting LLM
        if self._rm.ocr_manager is not None and self._rm.ocr_manager.is_running():
            await self._rm.ocr_manager.unload()

        gpu = await asyncio.to_thread(query_gpu_vram, 0.0)
        guard_mb = self._rm.config.ai_vram_guard_mb
        use_gpu = bool(gpu.get("available") and int(gpu.get("free_mb", 0)) >= guard_mb)
        mode = "gpu" if use_gpu else "cpu"

        port = _pick_free_port()
        cmd = [
            binary,
            "-m",
            model_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "-c",
            "3072",
            "-ngl",
            "99" if use_gpu else "0",
            "-t",
            str(self._rm.config.ai_cpu_threads),
        ]

        kwargs: dict[str, Any] = {"cwd": str(Path(binary).parent)}
        if SUBPROCESS_FLAGS:
            kwargs["creationflags"] = SUBPROCESS_FLAGS

        self._status = "starting"
        self._mode = mode
        self._last_error = ""
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        assign_pid_to_job(proc.pid)
        self._proc = proc
        self._port = port
        logger.info("Started llama-server PID=%s port=%s mode=%s", proc.pid, port, mode)

        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 35.0
        async with httpx.AsyncClient(timeout=2.0) as client:
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    err_txt = ""
                    if proc.stderr:
                        err_txt = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()[-400:]
                    await self._force_kill()
                    self._last_error = f"llama-server thoát sớm: {err_txt or proc.returncode}"
                    raise RuntimeError(self._last_error)
                try:
                    resp = await client.get(f"{base_url}/health")
                    if resp.status_code == 200:
                        self._status = "ready"
                        self._last_used = time.monotonic()
                        return base_url
                except Exception:
                    pass
                await asyncio.sleep(0.35)

        await self._force_kill()
        self._last_error = "llama-server khởi động quá thời gian chờ."
        raise RuntimeError(self._last_error)

    async def chat_completion(
        self,
        messages: list[dict[str, str]],
        *,
        json_mode: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> str:
        async with self._rm.ai_sem:
            async with self._lock:
                base_url = await self._ensure_started()
                self._status = "busy"
                self._last_used = time.monotonic()
                payload: dict[str, Any] = {
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "stream": False,
                }
                if json_mode:
                    payload["response_format"] = {"type": "json_object"}
                try:
                    async with httpx.AsyncClient(timeout=90.0) as client:
                        resp = await client.post(f"{base_url}/v1/chat/completions", json=payload)
                        resp.raise_for_status()
                        data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                    self._last_used = time.monotonic()
                    self._status = "ready"
                    return str(content)
                except Exception as exc:
                    self._status = "ready" if self.is_running() else "stopped"
                    self._last_error = str(exc)
                    raise RuntimeError(f"AI xử lý thất bại: {exc}") from exc

    async def fix_lumiscan_courses(
        self,
        courses: list[dict[str, Any]],
        course_dict: dict[str, str],
    ) -> dict[str, Any]:
        sample_dict = dict(list(course_dict.items())[:80])
        prompt = (
            "Bạn là trợ lý chuẩn hóa thời khóa biểu đại học Việt Nam cho LumiScan.\n"
            "Hãy sửa lỗi dấu tiếng Việt, lỗi OCR ở tên môn học, tên giảng viên, mã LHP và kiểm tra định dạng.\n"
            "KHÔNG tự bịa thêm môn mới, giữ nguyên `id` và `sessions` nếu hợp lệ.\n"
            "Trả về JSON đúng cấu trúc: {\"courses\": [...], \"notes\": \"tóm tắt ngắn các chỗ đã sửa\"}.\n\n"
            f"Từ điển mã môn tham khảo: {json.dumps(sample_dict, ensure_ascii=False)}\n\n"
            f"Danh sách môn OCR:\n{json.dumps(courses, ensure_ascii=False)}"
        )
        raw = await self.chat_completion(
            [
                {"role": "system", "content": "Chỉ trả về JSON hợp lệ bằng tiếng Việt."},
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
            max_tokens=1536,
            temperature=0.1,
        )
        parsed = _extract_json_block(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("courses"), list):
            raise RuntimeError("AI không trả về đúng danh sách courses.")
        return {"courses": parsed["courses"], "notes": str(parsed.get("notes") or "")}

    async def ask_lumiscan(self, question: str, profile: dict[str, Any]) -> dict[str, Any]:
        compact_courses = [
            {
                "code": c.get("code"),
                "name": c.get("name"),
                "credits": c.get("credits"),
                "lecturer": c.get("lecturer"),
                "schedule": c.get("schedule_raw"),
                "weeks": c.get("weeks_raw"),
            }
            for c in (profile.get("courses") or [])
        ]
        prompt = (
            f"Thời khóa biểu: {profile.get('name', 'Học kỳ hiện tại')} (Tuần 1 bắt đầu: {profile.get('week1_monday') or 'chưa đặt'}).\n"
            f"Danh sách môn:\n{json.dumps(compact_courses, ensure_ascii=False)}\n\n"
            f"Câu hỏi của sinh viên: {question}"
        )
        answer = await self.chat_completion(
            [
                {
                    "role": "system",
                    "content": "Trả lời ngắn gọn, chính xác bằng tiếng Việt dựa trên đúng thời khóa biểu được cung cấp.",
                },
                {"role": "user", "content": prompt},
            ],
            json_mode=False,
            max_tokens=768,
            temperature=0.2,
        )
        return {"answer": answer.strip(), "mode": self._mode}

    async def diagnose_cluster_logs(self, log_tail: str, context_summary: dict[str, Any]) -> dict[str, Any]:
        prompt = (
            "Hãy phân tích log gần nhất của cụm OmniHub (Telegram, Facebook yt-dlp, Companion :17892, LumiScan OCR).\n"
            "Nêu rõ: (1) Tình trạng hiện tại, (2) Nguyên nhân lỗi chính nếu có, (3) Cách khắc phục cụ thể từng bước bằng tiếng Việt.\n\n"
            f"Trạng thái hệ thống: {json.dumps(context_summary, ensure_ascii=False)}\n\n"
            f"Log gần đây:\n{log_tail[-3500:]}"
        )
        analysis = await self.chat_completion(
            [
                {"role": "system", "content": "Bạn là kỹ sư chẩn đoán hệ thống Windows Python."},
                {"role": "user", "content": prompt},
            ],
            json_mode=False,
            max_tokens=800,
            temperature=0.2,
        )
        return {"diagnosis": analysis.strip(), "mode": self._mode}

    async def unload_if_idle(self, ttl_sec: int) -> bool:
        if not self.is_running() or self._status == "busy":
            return False
        if self._last_used and (time.monotonic() - self._last_used) >= ttl_sec:
            logger.info("Unloading idle llama-server after %ss inactivity", ttl_sec)
            await self.unload()
            return True
        return False

    async def unload(self) -> None:
        async with self._lock:
            await self._force_kill()

    async def _force_kill(self) -> None:
        proc = self._proc
        self._proc = None
        self._port = None
        self._status = "stopped"
        self._mode = "stopped"
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
