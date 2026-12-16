"""Background Bot Process Manager using Windows Job Object and hidden subprocess execution."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shlex
import shutil
import time
from typing import Any
import uuid

from core.paths import DATA_DIR, IS_FROZEN, find_deno, get_python_exe
from core.win_job import (
    SUBPROCESS_FLAGS,
    UI_SUBPROCESS_FLAGS,
    WindowsJobObject,
    create_child_job_for_pid,
    get_process_tree_ram_mb,
    is_pid_running,
    kill_pid_win,
    list_descendant_pids,
)

logger = logging.getLogger(__name__)

BOTS_CONFIG_PATH = DATA_DIR / "bots_config.json"


@dataclass
class BotEntry:
    id: str
    name: str
    path: str
    args: str = ""
    cwd: str = ""
    auto_start: bool = False


@dataclass
class _BotRuntime:
    proc: asyncio.subprocess.Process | None = None
    status: str = "stopped"  # stopped | running | error
    pid: int | None = None
    started_at: float | None = None
    exit_code: int | None = None
    last_error: str = ""
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=300))
    reader_task: asyncio.Task[None] | None = None
    stopping: bool = False
    job: WindowsJobObject | None = None
    ui_manifest: dict[str, Any] | None = None


def _is_localhost_url(url: str) -> bool:
    clean = (url or "").strip()
    return clean.startswith("http://127.0.0.1:") or clean.startswith("http://localhost:")


def _parse_bot_ui_manifest(line: str) -> dict[str, Any] | None:
    """Parse '[OMNIHUB_BOT_UI] {...}' stdout announcements safely (localhost URLs only)."""
    clean = (line or "").strip()
    prefix = "[OMNIHUB_BOT_UI]"
    if not clean.startswith(prefix):
        return None
    raw_json = clean[len(prefix) :].strip()
    if not raw_json:
        return None
    try:
        obj = json.loads(raw_json)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None

    manifest: dict[str, Any] = {}
    for key in ("view_url", "mini_url", "chat_url", "chat_api", "state_api"):
        val = str(obj.get(key) or "").strip()
        if val:
            if not _is_localhost_url(val):
                return None
            manifest[key] = val
    if not manifest.get("view_url"):
        return None
    if obj.get("name"):
        manifest["name"] = str(obj["name"]).strip()[:60]
    if obj.get("hotkey"):
        manifest["hotkey"] = str(obj["hotkey"]).strip()[:32]
    if obj.get("supports_queue"):
        manifest["supports_queue"] = True
    return manifest


def _parse_args(raw_args: str) -> list[str]:
    clean = (raw_args or "").strip()
    if not clean:
        return []
    try:
        tokens = shlex.split(clean, posix=(os.name != "nt"))
    except ValueError:
        tokens = clean.split()
    out: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
            out.append(tok[1:-1])
        else:
            out.append(tok)
    return out


def _find_bot_python(target: Path) -> str:
    for base in (target.parent, target.parent.parent):
        for venv_name in (".venv", "venv"):
            candidate = base / venv_name / "Scripts" / "python.exe"
            if candidate.is_file():
                return str(candidate)
    if IS_FROZEN:
        sys_py = shutil.which("python") or shutil.which("python3")
        if sys_py:
            return sys_py
    return get_python_exe(windowless=False)


def build_bot_command(entry: BotEntry) -> tuple[list[str], str]:
    """Resolve the executable command and working directory for a bot entry."""
    target = Path(entry.path).expanduser()
    if not target.is_file():
        raise FileNotFoundError(f"Không tìm thấy tệp bot: {entry.path}")
    target = target.resolve()

    cwd = str(target.parent)
    if entry.cwd and os.path.isdir(entry.cwd):
        cwd = str(Path(entry.cwd).resolve())

    extra_args = _parse_args(entry.args)
    ext = target.suffix.lower()

    if ext in (".py", ".pyw"):
        cmd = [_find_bot_python(target), str(target), *extra_args]
    elif ext in (".bat", ".cmd"):
        cmd = ["cmd.exe", "/c", str(target), *extra_args]
    elif ext == ".ps1":
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(target),
            *extra_args,
        ]
    elif ext in (".js", ".mjs"):
        node_bin = shutil.which("node")
        if node_bin:
            cmd = [node_bin, str(target), *extra_args]
        else:
            deno_bin = find_deno()
            if not deno_bin:
                raise RuntimeError("Không tìm thấy Node.js hoặc Deno để chạy tệp JS.")
            cmd = [deno_bin, "run", "-A", str(target), *extra_args]
    elif ext == ".ts":
        deno_bin = find_deno()
        if not deno_bin:
            raise RuntimeError("Không tìm thấy Deno để chạy tệp TypeScript.")
        cmd = [deno_bin, "run", "-A", str(target), *extra_args]
    elif ext == ".exe":
        cmd = [str(target), *extra_args]
    else:
        raise ValueError(f"Chưa hỗ trợ định dạng '{ext}'. Hỗ trợ: .py, .bat, .cmd, .ps1, .js, .ts, .exe")

    return cmd, cwd


class BotManager:
    """Manages user-configured background bots with log streaming and clean shutdown."""

    def __init__(self, config_path: Path | None = None) -> None:
        self._config_path = config_path or BOTS_CONFIG_PATH
        self._entries: dict[str, BotEntry] = {}
        self._order: list[str] = []
        self._runtimes: dict[str, _BotRuntime] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loaded = False

    def _get_lock(self, bot_id: str) -> asyncio.Lock:
        lock = self._locks.get(bot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[bot_id] = lock
        return lock

    @staticmethod
    def _entry_key(path: str, args: str) -> tuple[str, str]:
        try:
            norm_path = os.path.normcase(str(Path(path).expanduser().resolve()))
        except Exception:
            norm_path = os.path.normcase(str(path))
        return norm_path, (args or "").strip()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._config_path.is_file():
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            for item in raw:
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                bid = str(item.get("id") or uuid.uuid4().hex[:10])
                entry = BotEntry(
                    id=bid,
                    name=str(item.get("name") or Path(str(item["path"])).stem),
                    path=str(item["path"]),
                    args=str(item.get("args") or ""),
                    cwd=str(item.get("cwd") or ""),
                    auto_start=bool(item.get("auto_start", False)),
                )
                self._entries[bid] = entry
                if bid not in self._order:
                    self._order.append(bid)
                self._runtimes.setdefault(bid, _BotRuntime())
        except Exception as exc:
            logger.warning("Failed to load bots_config.json: %s", exc)

    def _save(self) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [asdict(self._entries[bid]) for bid in self._order if bid in self._entries]
        tmp = self._config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._config_path)

    @staticmethod
    def _is_proc_alive(rt: _BotRuntime | None) -> bool:
        return bool(rt and rt.proc is not None and rt.proc.returncode is None)

    def active_count(self) -> int:
        self._ensure_loaded()
        return sum(1 for rt in self._runtimes.values() if self._is_proc_alive(rt))

    def total_count(self) -> int:
        self._ensure_loaded()
        return len(self._entries)

    def get_entry(self, bot_id: str) -> BotEntry | None:
        self._ensure_loaded()
        return self._entries.get(bot_id)

    def _serialize_bot(self, entry: BotEntry) -> dict[str, Any]:
        rt = self._runtimes.setdefault(entry.id, _BotRuntime())
        running = self._is_proc_alive(rt)
        status = "running" if running else rt.status
        if not running and status == "running":
            status = "stopped"
        ram_mb = get_process_tree_ram_mb(rt.pid) if (running and rt.pid) else 0.0
        uptime_sec = int(max(0.0, time.monotonic() - rt.started_at)) if (running and rt.started_at) else 0
        return {
            **asdict(entry),
            "running": running,
            "status": status,
            "pid": rt.pid if running else None,
            "ram_mb": ram_mb,
            "uptime_sec": uptime_sec,
            "exit_code": rt.exit_code,
            "last_error": rt.last_error,
            "log_count": len(rt.logs),
            "ui": dict(rt.ui_manifest) if (running and rt.ui_manifest) else None,
        }

    def get_active_ui_bot(self, bot_id: str | None = None) -> dict[str, Any] | None:
        self._ensure_loaded()
        if bot_id and bot_id in self._entries:
            rt = self._runtimes.get(bot_id)
            if self._is_proc_alive(rt) and rt and rt.ui_manifest:
                return {"id": bot_id, "name": self._entries[bot_id].name, "ui": dict(rt.ui_manifest)}
        for bid in self._order:
            rt = self._runtimes.get(bid)
            if self._is_proc_alive(rt) and rt and rt.ui_manifest:
                return {"id": bid, "name": self._entries[bid].name, "ui": dict(rt.ui_manifest)}
        return None

    async def send_chat(self, bot_id: str, message: str) -> dict[str, Any]:
        self._ensure_loaded()
        if bot_id not in self._entries:
            raise KeyError("Không tìm thấy bot.")
        rt = self._runtimes.get(bot_id)
        if not self._is_proc_alive(rt) or not rt:
            raise RuntimeError("Bot hiện không chạy.")
        manifest = rt.ui_manifest or {}
        chat_api = manifest.get("chat_api")
        if not chat_api:
            raise RuntimeError("Bot này không hỗ trợ thanh chat.")
        clean_msg = (message or "").strip()
        if not clean_msg:
            raise ValueError("Vui lòng nhập nội dung lệnh.")

        import httpx

        self._append_log(rt, f"[Chat] Bạn: {clean_msg}")
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(chat_api, json={"message": clean_msg})
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            self._append_log(rt, f"[Chat] Lỗi: {exc}")
            raise RuntimeError(f"Không gửi được lệnh tới bot: {exc}") from exc

        reply = str(data.get("reply") or "").strip()
        if reply:
            self._append_log(rt, f"[Chat] Bot: {reply}")
        return data

    def list_bots(self) -> list[dict[str, Any]]:
        self._ensure_loaded()
        return [self._serialize_bot(self._entries[bid]) for bid in self._order if bid in self._entries]

    def add_bot(
        self,
        path: str,
        name: str = "",
        args: str = "",
        cwd: str = "",
        auto_start: bool = False,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        clean_path = (path or "").strip().strip('"').strip("'")
        if not clean_path:
            raise ValueError("Vui lòng nhập đường dẫn tệp bot.")
        target = Path(clean_path).expanduser()
        if not target.is_file():
            raise ValueError(f"Không tìm thấy tệp bot tại: {clean_path}")
        resolved = str(target.resolve())

        clean_args = (args or "").strip()
        target_key = self._entry_key(resolved, clean_args)
        for existing in self._entries.values():
            if self._entry_key(existing.path, existing.args) == target_key:
                raise ValueError("Bot với đường dẫn và tham số này đã có trong danh sách.")

        entry = BotEntry(
            id=uuid.uuid4().hex[:10],
            name=(name or "").strip() or target.stem,
            path=resolved,
            args=clean_args,
            cwd=(cwd or "").strip().strip('"').strip("'"),
            auto_start=bool(auto_start),
        )
        # Validate extension / runtime early so mistakes surface immediately
        build_bot_command(entry)

        self._entries[entry.id] = entry
        self._order.append(entry.id)
        self._runtimes[entry.id] = _BotRuntime()
        self._save()
        return self._serialize_bot(entry)

    def update_bot(
        self,
        bot_id: str,
        *,
        name: str | None = None,
        path: str | None = None,
        args: str | None = None,
        cwd: str | None = None,
        auto_start: bool | None = None,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        entry = self._entries.get(bot_id)
        if not entry:
            raise KeyError("Không tìm thấy bot.")
        new_path = entry.path
        if path is not None:
            clean = path.strip().strip('"').strip("'")
            p = Path(clean).expanduser()
            if not p.is_file():
                raise ValueError(f"Không tìm thấy tệp bot tại: {clean}")
            new_path = str(p.resolve())
        new_args = args.strip() if args is not None else entry.args
        target_key = self._entry_key(new_path, new_args)
        for other_id, other in self._entries.items():
            if other_id != bot_id and self._entry_key(other.path, other.args) == target_key:
                raise ValueError("Bot với đường dẫn và tham số này đã có trong danh sách.")

        entry.path = new_path
        if name is not None:
            entry.name = name.strip() or Path(entry.path).stem
        entry.args = new_args
        if cwd is not None:
            entry.cwd = cwd.strip().strip('"').strip("'")
        if auto_start is not None:
            entry.auto_start = bool(auto_start)
        build_bot_command(entry)
        self._save()
        return self._serialize_bot(entry)

    async def delete_bot(self, bot_id: str) -> bool:
        self._ensure_loaded()
        if bot_id not in self._entries:
            return False
        async with self._get_lock(bot_id):
            entry = self._entries.get(bot_id)
            if not entry:
                return False
            rt = self._runtimes.setdefault(bot_id, _BotRuntime())
            await self._stop_bot_locked(entry, rt)
            self._entries.pop(bot_id, None)
            self._runtimes.pop(bot_id, None)
            self._order = [bid for bid in self._order if bid != bot_id]
            self._save()
        self._locks.pop(bot_id, None)
        return True

    @staticmethod
    def _append_log(rt: _BotRuntime, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        rt.logs.append(f"[{stamp}] {msg}")

    async def start_bot(self, bot_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if bot_id not in self._entries:
            raise KeyError("Không tìm thấy bot.")
        async with self._get_lock(bot_id):
            entry = self._entries.get(bot_id)
            if not entry:
                raise KeyError("Không tìm thấy bot.")
            rt = self._runtimes.setdefault(bot_id, _BotRuntime())
            return await self._start_bot_locked(entry, rt)

    async def _start_bot_locked(self, entry: BotEntry, rt: _BotRuntime) -> dict[str, Any]:
        if self._is_proc_alive(rt):
            return self._serialize_bot(entry)

        target_key = self._entry_key(entry.path, entry.args)
        for other_id, other in self._entries.items():
            if other_id == entry.id:
                continue
            other_rt = self._runtimes.get(other_id)
            if self._is_proc_alive(other_rt) and self._entry_key(other.path, other.args) == target_key:
                raise RuntimeError(f"Tệp bot này đang được chạy bởi '{other.name}'. Hãy tắt bản kia trước.")

        cmd, cwd = build_bot_command(entry)
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        kwargs: dict[str, Any] = {}
        if UI_SUBPROCESS_FLAGS:
            kwargs["creationflags"] = UI_SUBPROCESS_FLAGS

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            **kwargs,
        )
        rt.job = create_child_job_for_pid(proc.pid)

        rt.proc = proc
        rt.pid = proc.pid
        rt.status = "running"
        rt.started_at = time.monotonic()
        rt.exit_code = None
        rt.last_error = ""
        rt.stopping = False
        self._append_log(rt, f"--- Khởi chạy PID {proc.pid}: {' '.join(cmd)} ---")
        rt.reader_task = asyncio.create_task(self._watch_process(entry, rt, proc))
        logger.info("Bot '%s' started (PID %s)", entry.name, proc.pid)
        return self._serialize_bot(entry)

    async def _watch_process(
        self,
        entry: BotEntry,
        rt: _BotRuntime,
        proc: asyncio.subprocess.Process,
    ) -> None:
        try:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    manifest = _parse_bot_ui_manifest(line)
                    if manifest:
                        rt.ui_manifest = manifest
                        self._append_log(rt, f"--- Đã kết nối giao diện Bot View ({manifest['view_url']}) ---")
                    else:
                        self._append_log(rt, line)
            rc = await proc.wait()
            rt.exit_code = rc
            if rt.stopping:
                rt.status = "stopped"
                self._append_log(rt, "--- Bot đã dừng ---")
            elif rc == 0:
                rt.status = "stopped"
                self._append_log(rt, "--- Bot đã dừng (exit 0) ---")
            else:
                rt.status = "error"
                rt.last_error = f"Bot thoát bất thường (mã {rc})"
                self._append_log(rt, f"--- {rt.last_error} ---")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            rt.status = "error"
            rt.last_error = str(exc)
            self._append_log(rt, f"--- Lỗi theo dõi bot: {exc} ---")
        finally:
            if rt.proc is proc:
                if rt.job is not None:
                    rt.job.close()
                    rt.job = None
                rt.proc = None
                rt.pid = None
                rt.started_at = None
                rt.ui_manifest = None
            rt.stopping = False

    async def stop_bot(self, bot_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if bot_id not in self._entries:
            raise KeyError("Không tìm thấy bot.")
        async with self._get_lock(bot_id):
            entry = self._entries.get(bot_id)
            if not entry:
                raise KeyError("Không tìm thấy bot.")
            rt = self._runtimes.setdefault(bot_id, _BotRuntime())
            return await self._stop_bot_locked(entry, rt)

    async def _stop_bot_locked(self, entry: BotEntry, rt: _BotRuntime) -> dict[str, Any]:
        proc = rt.proc
        if proc is None or proc.returncode is not None:
            if rt.job is not None:
                rt.job.close()
                rt.job = None
            rt.proc = None
            rt.pid = None
            rt.started_at = None
            rt.status = "stopped"
            rt.stopping = False
            return self._serialize_bot(entry)

        rt.stopping = True
        pid = proc.pid
        descendants = list_descendant_pids(pid) if (os.name == "nt" and pid) else []

        if os.name == "nt" and pid:
            try:
                kill_kwargs: dict[str, Any] = {}
                if SUBPROCESS_FLAGS:
                    kill_kwargs["creationflags"] = SUBPROCESS_FLAGS
                tk = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    **kill_kwargs,
                )
                await asyncio.wait_for(tk.wait(), timeout=3.0)
            except Exception:
                pass

        if rt.job is not None:
            rt.job.close()
            rt.job = None

        if os.name == "nt" and pid:
            for target_pid in [pid, *descendants]:
                if is_pid_running(target_pid):
                    kill_pid_win(target_pid)

        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            pass

        if rt.reader_task and not rt.reader_task.done():
            try:
                await asyncio.wait_for(rt.reader_task, timeout=1.5)
            except Exception:
                rt.reader_task.cancel()

        rt.proc = None
        rt.pid = None
        rt.started_at = None
        rt.job = None
        rt.ui_manifest = None
        rt.status = "stopped"
        rt.last_error = ""
        rt.stopping = False
        logger.info("Bot '%s' stopped", entry.name)
        return self._serialize_bot(entry)

    async def restart_bot(self, bot_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if bot_id not in self._entries:
            raise KeyError("Không tìm thấy bot.")
        async with self._get_lock(bot_id):
            entry = self._entries.get(bot_id)
            if not entry:
                raise KeyError("Không tìm thấy bot.")
            rt = self._runtimes.setdefault(bot_id, _BotRuntime())
            await self._stop_bot_locked(entry, rt)
            await asyncio.sleep(0.25)
            return await self._start_bot_locked(entry, rt)

    async def stop_all(self) -> int:
        self._ensure_loaded()
        running_ids = [bid for bid, rt in self._runtimes.items() if self._is_proc_alive(rt)]
        if running_ids:
            await asyncio.gather(*(self.stop_bot(bid) for bid in running_ids), return_exceptions=True)
        return len(running_ids)

    async def start_autostart_bots(self) -> None:
        self._ensure_loaded()
        for bid in list(self._order):
            entry = self._entries.get(bid)
            if entry and entry.auto_start:
                try:
                    await self.start_bot(bid)
                except Exception as exc:
                    rt = self._runtimes.setdefault(bid, _BotRuntime())
                    rt.status = "error"
                    rt.last_error = str(exc)
                    self._append_log(rt, f"--- Lỗi tự động khởi chạy: {exc} ---")

    def get_logs(self, bot_id: str, lines: int = 200) -> dict[str, Any]:
        self._ensure_loaded()
        if bot_id not in self._entries:
            raise KeyError("Không tìm thấy bot.")
        rt = self._runtimes.setdefault(bot_id, _BotRuntime())
        tail = list(rt.logs)[-max(1, min(500, lines)) :]
        return {"bot_id": bot_id, "lines": tail, "text": "\n".join(tail)}

    def clear_logs(self, bot_id: str) -> bool:
        self._ensure_loaded()
        if bot_id not in self._entries:
            return False
        rt = self._runtimes.setdefault(bot_id, _BotRuntime())
        rt.logs.clear()
        return True


bot_manager = BotManager()
