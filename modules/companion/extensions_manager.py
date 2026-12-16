"""Multi-extension registry, archive extraction/export, and unpacked path helper."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any
import uuid
import zipfile

from core.paths import DATA_DIR, PROJECT_ROOT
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
from modules.bot.manager import BotEntry, build_bot_command

logger = logging.getLogger(__name__)

EXTENSIONS_CONFIG_PATH = DATA_DIR / "extensions_registry.json"
EXTENSIONS_VAULT_DIR = DATA_DIR / "extensions"
EXTENSIONS_EXPORTS_DIR = DATA_DIR / "extension_exports"

BUILTIN_EXT_ID = "omnimediasaver-builtin"
BUILTIN_EXT_DIR = (PROJECT_ROOT / "extension").resolve()

_IGNORE_NAMES = {".git", "__pycache__", "node_modules", ".ds_store"}
_VALID_COMPANION_MODES = ("none", "shared", "custom")
_PRIORITY_FILES = (
    "manifest.json",
    "background.js",
    "service_worker.js",
    "content.js",
    "popup.html",
    "popup.js",
    "options.html",
    "options.js",
)


@dataclass
class ExtensionEntry:
    id: str
    name: str
    path: str
    builtin: bool = False
    managed_copy: bool = False
    note: str = ""
    companion_mode: str = "none"  # none | shared | custom
    companion_script: str = ""
    companion_args: str = ""
    companion_auto_start: bool = False


@dataclass
class _CustomCompanionRuntime:
    proc: asyncio.subprocess.Process | None = None
    status: str = "stopped"  # stopped | running | error
    pid: int | None = None
    started_at: float | None = None
    exit_code: int | None = None
    last_error: str = ""
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    reader_task: asyncio.Task[None] | None = None
    stopping: bool = False
    job: WindowsJobObject | None = None


def _slugify(raw: str, fallback: str = "extension") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", (raw or "").strip()).strip("-._")
    return (cleaned[:48] or fallback).lower()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child_r = str(child.resolve())
        parent_r = str(parent.resolve())
        return os.path.commonpath([parent_r, child_r]) == parent_r
    except Exception:
        return False


def _pick_icon_rel_path(manifest: dict[str, Any], ext_dir: Path) -> str:
    candidates: list[tuple[int, str]] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str) and node.strip():
            candidates.append((0, node.strip()))
        elif isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and v.strip():
                    try:
                        size_score = int(re.sub(r"[^\d]", "", str(k)) or "0")
                    except ValueError:
                        size_score = 0
                    candidates.append((size_score, v.strip()))

    _collect(manifest.get("icons"))
    action = manifest.get("action") or manifest.get("browser_action") or {}
    if isinstance(action, dict):
        _collect(action.get("default_icon"))

    candidates.sort(key=lambda item: item[0], reverse=True)
    ext_resolved = ext_dir.resolve()
    for _, rel in candidates:
        clean_rel = rel.lstrip("/\\")
        target = (ext_resolved / clean_rel).resolve()
        if _is_within(target, ext_resolved) and target.is_file():
            return target.relative_to(ext_resolved).as_posix()
    return ""


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    """Safely extract a Chrome/Edge extension .zip into dest_dir containing manifest.json."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            for info in members:
                if not info.filename or info.filename.startswith("__MACOSX"):
                    continue
                target = (dest_resolved / info.filename).resolve()
                if not _is_within(target, dest_resolved):
                    raise ValueError("File .zip chứa đường dẫn không hợp lệ.")
            for info in members:
                if not info.filename or info.filename.startswith("__MACOSX"):
                    continue
                if info.is_dir():
                    (dest_resolved / info.filename).mkdir(parents=True, exist_ok=True)
                else:
                    target = (dest_resolved / info.filename).resolve()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise ValueError("Tệp .zip bị hỏng hoặc không đúng định dạng.") from exc
    except Exception:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise

    if (dest_resolved / "manifest.json").is_file():
        return dest_resolved

    manifests = sorted(
        (p for p in dest_resolved.rglob("manifest.json") if p.is_file() and "__MACOSX" not in p.parts),
        key=lambda p: len(p.parts),
    )
    if not manifests:
        shutil.rmtree(dest_resolved, ignore_errors=True)
        raise ValueError("File .zip không chứa manifest.json hợp lệ.")

    inner_root = manifests[0].parent
    if inner_root != dest_resolved:
        staging = dest_resolved.parent / f".stage_{dest_resolved.name}_{uuid.uuid4().hex[:6]}"
        shutil.move(str(inner_root), str(staging))
        shutil.rmtree(dest_resolved, ignore_errors=True)
        shutil.move(str(staging), str(dest_resolved))
    return dest_resolved


def _inspect_extension_dir(ext_dir: Path) -> dict[str, Any]:
    """Read manifest.json and summarize unpacked extension files safely."""
    if not ext_dir.is_dir():
        return {
            "manifest_name": ext_dir.name,
            "version": "",
            "manifest_version": None,
            "description": "",
            "permissions": [],
            "host_permissions": [],
            "icon_rel_path": "",
            "has_background": False,
            "has_popup": False,
            "valid": False,
            "status_text": "Thiếu thư mục",
            "error": f"Không tìm thấy thư mục: {ext_dir}",
            "file_count": 0,
            "size_kb": 0.0,
            "files": [],
        }

    manifest_path = ext_dir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "manifest_name": ext_dir.name,
            "version": "",
            "manifest_version": None,
            "description": "",
            "permissions": [],
            "host_permissions": [],
            "icon_rel_path": "",
            "has_background": False,
            "has_popup": False,
            "valid": False,
            "status_text": "Thiếu manifest.json",
            "error": "Thư mục không chứa tệp manifest.json.",
            "file_count": 0,
            "size_kb": 0.0,
            "files": [],
        }

    try:
        raw_text = manifest_path.read_text(encoding="utf-8-sig")
        manifest = json.loads(raw_text)
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json phải là JSON object.")
        parse_err = ""
    except Exception as exc:
        manifest = {}
        parse_err = f"Lỗi đọc manifest.json: {exc}"

    total_files = 0
    total_bytes = 0
    for root, dirs, filenames in os.walk(ext_dir):
        dirs[:] = [d for d in dirs if d.lower() not in _IGNORE_NAMES]
        for fname in filenames:
            if fname.lower() in _IGNORE_NAMES:
                continue
            total_files += 1
            try:
                total_bytes += (Path(root) / fname).stat().st_size
            except OSError:
                pass

    files_out: list[dict[str, Any]] = []
    seen_rel: set[str] = set()

    def _add_file_entry(target: Path, is_dir: bool = False) -> None:
        if len(files_out) >= 24:
            return
        try:
            rel = target.relative_to(ext_dir).as_posix()
        except ValueError:
            return
        if rel in seen_rel:
            return
        seen_rel.add(rel)
        try:
            sz = 0 if is_dir else target.stat().st_size
        except OSError:
            sz = 0
        files_out.append({"name": target.name, "rel_path": rel, "size_bytes": sz, "is_dir": is_dir})

    for pname in _PRIORITY_FILES:
        p = ext_dir / pname
        if p.is_file():
            _add_file_entry(p, is_dir=False)

    bg = manifest.get("background")
    if isinstance(bg, dict) and isinstance(bg.get("service_worker"), str):
        sw_path = (ext_dir / bg["service_worker"].lstrip("/\\")).resolve()
        if _is_within(sw_path, ext_dir) and sw_path.is_file():
            _add_file_entry(sw_path, is_dir=False)

    action = manifest.get("action") or manifest.get("browser_action") or {}
    if isinstance(action, dict) and isinstance(action.get("default_popup"), str):
        pop_path = (ext_dir / action["default_popup"].lstrip("/\\")).resolve()
        if _is_within(pop_path, ext_dir) and pop_path.is_file():
            _add_file_entry(pop_path, is_dir=False)

    try:
        children = sorted(
            (c for c in ext_dir.iterdir() if c.name.lower() not in _IGNORE_NAMES),
            key=lambda p: (p.is_dir(), p.name.lower()),
        )
        for child in children:
            _add_file_entry(child, is_dir=child.is_dir())
    except OSError:
        pass

    perms = [str(x) for x in (manifest.get("permissions") or []) if isinstance(x, str)]
    hosts = [str(x) for x in (manifest.get("host_permissions") or []) if isinstance(x, str)]
    icon_rel = _pick_icon_rel_path(manifest, ext_dir) if not parse_err else ""
    mv_raw = manifest.get("manifest_version")
    mv = int(mv_raw) if isinstance(mv_raw, int) else None

    return {
        "manifest_name": str(manifest.get("name") or ext_dir.name),
        "version": str(manifest.get("version") or ""),
        "manifest_version": mv,
        "description": str(manifest.get("description") or "").strip(),
        "permissions": perms,
        "host_permissions": hosts,
        "icon_rel_path": icon_rel,
        "has_background": bool(manifest.get("background")),
        "has_popup": bool(isinstance(action, dict) and action.get("default_popup")),
        "valid": not bool(parse_err),
        "status_text": "Sẵn sàng" if not parse_err else "Lỗi manifest.json",
        "error": parse_err,
        "file_count": total_files,
        "size_kb": round(total_bytes / 1024, 1),
        "files": files_out,
    }


class ExtensionManager:
    """Manages multiple unpacked browser extensions plus the built-in OmniMedia Saver."""

    def __init__(
        self,
        config_path: Path | None = None,
        vault_dir: Path | None = None,
        exports_dir: Path | None = None,
        builtin_dir: Path | None = None,
    ) -> None:
        self._config_path = config_path or EXTENSIONS_CONFIG_PATH
        self._vault_dir = vault_dir or EXTENSIONS_VAULT_DIR
        self._exports_dir = exports_dir or EXTENSIONS_EXPORTS_DIR
        self._builtin_dir = (builtin_dir or BUILTIN_EXT_DIR).resolve()
        self._entries: dict[str, ExtensionEntry] = {}
        self._order: list[str] = []
        self._runtimes: dict[str, _CustomCompanionRuntime] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loaded = False

    def _get_lock(self, ext_id: str) -> asyncio.Lock:
        lock = self._locks.get(ext_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[ext_id] = lock
        return lock

    @staticmethod
    def _is_proc_alive(rt: _CustomCompanionRuntime | None) -> bool:
        return bool(rt and rt.proc is not None and rt.proc.returncode is None)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        builtin_entry = ExtensionEntry(
            id=BUILTIN_EXT_ID,
            name="OmniMedia Saver",
            path=str(self._builtin_dir),
            builtin=True,
            managed_copy=False,
            note="Extension tích hợp sẵn với Companion :17892",
            companion_mode="shared",
        )
        self._entries[BUILTIN_EXT_ID] = builtin_entry
        self._runtimes.setdefault(BUILTIN_EXT_ID, _CustomCompanionRuntime())
        self._order = [BUILTIN_EXT_ID]

        if not self._config_path.is_file():
            return
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                return
            for item in raw:
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                eid = str(item.get("id") or uuid.uuid4().hex[:10])
                if eid == BUILTIN_EXT_ID:
                    continue
                mode = str(item.get("companion_mode") or "none").strip().lower()
                if mode not in _VALID_COMPANION_MODES:
                    mode = "none"
                entry = ExtensionEntry(
                    id=eid,
                    name=str(item.get("name") or ""),
                    path=str(item["path"]),
                    builtin=False,
                    managed_copy=bool(item.get("managed_copy", False)),
                    note=str(item.get("note") or ""),
                    companion_mode=mode,
                    companion_script=str(item.get("companion_script") or ""),
                    companion_args=str(item.get("companion_args") or ""),
                    companion_auto_start=bool(item.get("companion_auto_start", False)),
                )
                self._entries[eid] = entry
                self._runtimes.setdefault(eid, _CustomCompanionRuntime())
                if eid not in self._order:
                    self._order.append(eid)
        except Exception as exc:
            logger.warning("Failed to load extensions_registry.json: %s", exc)

    def _save(self) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = [
            asdict(self._entries[eid])
            for eid in self._order
            if eid in self._entries and not self._entries[eid].builtin
        ]
        tmp = self._config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._config_path)

    def _serialize(self, entry: ExtensionEntry) -> dict[str, Any]:
        ext_dir = Path(entry.path)
        meta = _inspect_extension_dir(ext_dir)
        display_name = (entry.name or "").strip() or meta["manifest_name"] or ext_dir.name
        has_icon = bool(meta["icon_rel_path"])

        rt = self._runtimes.setdefault(entry.id, _CustomCompanionRuntime())
        running = self._is_proc_alive(rt)
        rt_status = "running" if running else rt.status
        if not running and rt_status == "running":
            rt_status = "stopped"
        ram_mb = get_process_tree_ram_mb(rt.pid) if (running and rt.pid) else 0.0
        uptime_sec = int(max(0.0, time.monotonic() - rt.started_at)) if (running and rt.started_at) else 0

        return {
            "id": entry.id,
            "name": display_name,
            "manifest_name": meta["manifest_name"],
            "version": meta["version"],
            "manifest_version": meta["manifest_version"],
            "description": meta["description"],
            "path": str(ext_dir),
            "manifest_path": str(ext_dir / "manifest.json"),
            "builtin": entry.builtin,
            "managed_copy": entry.managed_copy,
            "note": entry.note,
            "companion_mode": "shared" if entry.builtin else entry.companion_mode,
            "companion_script": entry.companion_script,
            "companion_args": entry.companion_args,
            "companion_auto_start": entry.companion_auto_start,
            "custom_companion": {
                "running": running,
                "status": rt_status,
                "pid": rt.pid if running else None,
                "ram_mb": ram_mb,
                "uptime_sec": uptime_sec,
                "exit_code": rt.exit_code,
                "last_error": rt.last_error,
                "log_count": len(rt.logs),
            },
            "valid": meta["valid"],
            "status_text": meta["status_text"],
            "error": meta["error"],
            "permissions": meta["permissions"],
            "host_permissions": meta["host_permissions"],
            "has_background": meta["has_background"],
            "has_popup": meta["has_popup"],
            "has_icon": has_icon,
            "icon_url": f"/api/companion/extensions/{entry.id}/icon" if has_icon else "",
            "file_count": meta["file_count"],
            "size_kb": meta["size_kb"],
            "files": meta["files"],
        }

    def active_custom_count(self) -> int:
        self._ensure_loaded()
        return sum(1 for rt in self._runtimes.values() if self._is_proc_alive(rt))

    def list_extensions(self) -> list[dict[str, Any]]:
        self._ensure_loaded()
        return [self._serialize(self._entries[eid]) for eid in self._order if eid in self._entries]

    def get_extension(self, ext_id: str) -> dict[str, Any] | None:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        return self._serialize(entry) if entry else None

    def get_icon_path(self, ext_id: str) -> Path | None:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            return None
        ext_dir = Path(entry.path).resolve()
        meta = _inspect_extension_dir(ext_dir)
        rel = meta.get("icon_rel_path") or ""
        if not rel:
            return None
        candidate = (ext_dir / rel).resolve()
        if _is_within(candidate, ext_dir) and candidate.is_file():
            return candidate
        return None

    def resolve_extension_file(self, ext_id: str, rel_path: str = "") -> Path:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            raise KeyError("Không tìm thấy extension.")
        ext_dir = Path(entry.path).resolve()
        if not ext_dir.is_dir():
            raise FileNotFoundError(f"Không tìm thấy thư mục: {ext_dir}")
        clean_rel = (rel_path or "").strip().lstrip("/\\")
        if not clean_rel:
            return ext_dir
        target = (ext_dir / clean_rel).resolve()
        if not _is_within(target, ext_dir):
            raise ValueError("Đường dẫn tệp không hợp lệ.")
        if not target.exists():
            raise FileNotFoundError(f"Không tìm thấy tệp: {clean_rel}")
        return target

    def add_extension(
        self,
        raw_path: str,
        *,
        name: str = "",
        copy_to_vault: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        self._ensure_loaded()
        clean = (raw_path or "").strip().strip('"').strip("'")
        if not clean:
            raise ValueError("Vui lòng chọn thư mục, manifest.json hoặc file .zip.")
        src = Path(clean).expanduser()
        if not src.exists():
            raise FileNotFoundError(f"Không tìm thấy đường dẫn: {clean}")

        eid = uuid.uuid4().hex[:10]
        managed_copy = False

        if src.is_file() and src.suffix.lower() == ".zip":
            self._vault_dir.mkdir(parents=True, exist_ok=True)
            dest = self._vault_dir / f"{_slugify(src.stem)}_{eid}"
            ext_dir = _safe_extract_zip(src.resolve(), dest)
            managed_copy = True
        else:
            if src.is_file():
                if src.name.lower() != "manifest.json":
                    raise ValueError("Chỉ hỗ trợ chọn thư mục, tệp manifest.json hoặc tệp .zip.")
                ext_dir = src.parent.resolve()
            else:
                ext_dir = src.resolve()
                if not (ext_dir / "manifest.json").is_file():
                    child_dirs = [d for d in ext_dir.iterdir() if d.is_dir() and (d / "manifest.json").is_file()]
                    if len(child_dirs) == 1:
                        ext_dir = child_dirs[0].resolve()
                    else:
                        raise ValueError("Thư mục không chứa tệp manifest.json.")

            if copy_to_vault:
                self._vault_dir.mkdir(parents=True, exist_ok=True)
                dest = self._vault_dir / f"{_slugify(ext_dir.name)}_{eid}"
                shutil.copytree(
                    ext_dir,
                    dest,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules", ".DS_Store"),
                )
                ext_dir = dest.resolve()
                managed_copy = True

        norm_target = os.path.normcase(str(ext_dir))
        if not managed_copy:
            for existing in self._entries.values():
                try:
                    existing_norm = os.path.normcase(str(Path(existing.path).resolve()))
                except Exception:
                    existing_norm = os.path.normcase(existing.path)
                if existing_norm == norm_target:
                    raise ValueError("Extension tại đường dẫn này đã có trong danh sách.")

        meta = _inspect_extension_dir(ext_dir)
        if not meta["valid"]:
            if managed_copy:
                shutil.rmtree(ext_dir, ignore_errors=True)
            raise ValueError(meta["error"] or "Tệp manifest.json không hợp lệ.")

        entry = ExtensionEntry(
            id=eid,
            name=(name or "").strip(),
            path=str(ext_dir),
            builtin=False,
            managed_copy=managed_copy,
            note=(note or "").strip(),
        )
        self._entries[eid] = entry
        self._runtimes[eid] = _CustomCompanionRuntime()
        self._order.append(eid)
        self._save()
        return self._serialize(entry)

    def update_extension(
        self,
        ext_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            raise KeyError("Không tìm thấy extension.")
        if entry.builtin:
            raise ValueError("Không thể sửa thông tin extension tích hợp.")
        if name is not None:
            entry.name = name.strip()
        if note is not None:
            entry.note = note.strip()
        self._save()
        return self._serialize(entry)

    def remove_extension(self, ext_id: str, *, delete_vault_files: bool = True) -> bool:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            return False
        if entry.builtin:
            raise ValueError("Không thể xóa extension tích hợp OmniMedia Saver.")
        self._entries.pop(ext_id, None)
        self._runtimes.pop(ext_id, None)
        self._locks.pop(ext_id, None)
        self._order = [eid for eid in self._order if eid != ext_id]
        self._save()

        if entry.managed_copy and delete_vault_files:
            ext_dir = Path(entry.path)
            if _is_within(ext_dir, self._vault_dir) and ext_dir.is_dir():
                shutil.rmtree(ext_dir, ignore_errors=True)
        return True

    @staticmethod
    def _append_log(rt: _CustomCompanionRuntime, msg: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        rt.logs.append(f"[{stamp}] {msg}")

    async def update_companion_config(
        self,
        ext_id: str,
        *,
        companion_mode: str,
        companion_script: str = "",
        companion_args: str = "",
        companion_auto_start: bool = False,
    ) -> dict[str, Any]:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            raise KeyError("Không tìm thấy extension.")
        if entry.builtin:
            raise ValueError("OmniMedia Saver luôn dùng Companion :17892 tích hợp.")

        clean_mode = (companion_mode or "none").strip().lower()
        if clean_mode not in _VALID_COMPANION_MODES:
            raise ValueError(f"Chế độ companion không hợp lệ: {clean_mode}")

        clean_script = (companion_script or "").strip().strip('"').strip("'")
        clean_args = (companion_args or "").strip()

        if clean_mode == "custom" and clean_script:
            target = Path(clean_script).expanduser()
            if not target.is_file():
                raise ValueError(f"Không tìm thấy tệp companion tại: {clean_script}")
            clean_script = str(target.resolve())
            build_bot_command(
                BotEntry(
                    id=entry.id,
                    name=entry.name or entry.id,
                    path=clean_script,
                    args=clean_args,
                    cwd=entry.path,
                )
            )

        async with self._get_lock(ext_id):
            rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
            need_stop = self._is_proc_alive(rt) and (
                clean_mode != "custom"
                or clean_script != entry.companion_script
                or clean_args != entry.companion_args
            )
            if need_stop:
                await self._stop_custom_locked(entry, rt)

            entry.companion_mode = clean_mode
            if clean_mode == "custom":
                entry.companion_script = clean_script
                entry.companion_args = clean_args
                entry.companion_auto_start = bool(companion_auto_start)
            elif companion_script:
                entry.companion_script = clean_script
                entry.companion_args = clean_args
            self._save()
            return self._serialize(entry)

    async def start_custom_companion(self, ext_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if ext_id not in self._entries:
            raise KeyError("Không tìm thấy extension.")
        async with self._get_lock(ext_id):
            entry = self._entries.get(ext_id)
            if not entry:
                raise KeyError("Không tìm thấy extension.")
            rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
            return await self._start_custom_locked(entry, rt)

    async def _start_custom_locked(self, entry: ExtensionEntry, rt: _CustomCompanionRuntime) -> dict[str, Any]:
        if entry.builtin or entry.companion_mode != "custom":
            raise ValueError("Extension này chưa bật chế độ Companion riêng.")
        if not entry.companion_script.strip():
            raise ValueError("Vui lòng chọn đường dẫn tệp backend cho Companion riêng trước khi bật.")
        if self._is_proc_alive(rt):
            return self._serialize(entry)

        cmd, cwd = build_bot_command(
            BotEntry(
                id=entry.id,
                name=entry.name or entry.id,
                path=entry.companion_script,
                args=entry.companion_args,
                cwd=entry.path if os.path.isdir(entry.path) else "",
            )
        )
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
        self._append_log(rt, f"--- Khởi chạy Companion PID {proc.pid}: {' '.join(cmd)} ---")
        rt.reader_task = asyncio.create_task(self._watch_custom_process(entry, rt, proc))
        logger.info("Custom companion for '%s' started (PID %s)", entry.name or entry.id, proc.pid)
        return self._serialize(entry)

    async def _watch_custom_process(
        self,
        entry: ExtensionEntry,
        rt: _CustomCompanionRuntime,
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
                    self._append_log(rt, line)
            rc = await proc.wait()
            rt.exit_code = rc
            if rt.stopping:
                rt.status = "stopped"
                self._append_log(rt, "--- Companion đã dừng ---")
            elif rc == 0:
                rt.status = "stopped"
                self._append_log(rt, "--- Companion đã dừng (exit 0) ---")
            else:
                rt.status = "error"
                rt.last_error = f"Companion thoát bất thường (mã {rc})"
                self._append_log(rt, f"--- {rt.last_error} ---")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            rt.status = "error"
            rt.last_error = str(exc)
            self._append_log(rt, f"--- Lỗi theo dõi companion: {exc} ---")
        finally:
            if rt.proc is proc:
                if rt.job is not None:
                    rt.job.close()
                    rt.job = None
                rt.proc = None
                rt.pid = None
                rt.started_at = None
            rt.stopping = False

    async def stop_custom_companion(self, ext_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if ext_id not in self._entries:
            raise KeyError("Không tìm thấy extension.")
        async with self._get_lock(ext_id):
            entry = self._entries.get(ext_id)
            if not entry:
                raise KeyError("Không tìm thấy extension.")
            rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
            return await self._stop_custom_locked(entry, rt)

    async def _stop_custom_locked(self, entry: ExtensionEntry, rt: _CustomCompanionRuntime) -> dict[str, Any]:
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
            return self._serialize(entry)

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
        rt.status = "stopped"
        rt.last_error = ""
        rt.stopping = False
        logger.info("Custom companion for '%s' stopped", entry.name or entry.id)
        return self._serialize(entry)

    async def restart_custom_companion(self, ext_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        if ext_id not in self._entries:
            raise KeyError("Không tìm thấy extension.")
        async with self._get_lock(ext_id):
            entry = self._entries.get(ext_id)
            if not entry:
                raise KeyError("Không tìm thấy extension.")
            rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
            await self._stop_custom_locked(entry, rt)
            await asyncio.sleep(0.25)
            return await self._start_custom_locked(entry, rt)

    async def stop_all_custom_companions(self) -> int:
        self._ensure_loaded()
        running_ids = [eid for eid, rt in self._runtimes.items() if self._is_proc_alive(rt)]
        if running_ids:
            await asyncio.gather(*(self.stop_custom_companion(eid) for eid in running_ids), return_exceptions=True)
        return len(running_ids)

    async def start_autostart_companions(self) -> None:
        self._ensure_loaded()
        for eid in list(self._order):
            entry = self._entries.get(eid)
            if entry and not entry.builtin and entry.companion_mode == "custom" and entry.companion_auto_start and entry.companion_script:
                try:
                    await self.start_custom_companion(eid)
                except Exception as exc:
                    rt = self._runtimes.setdefault(eid, _CustomCompanionRuntime())
                    rt.status = "error"
                    rt.last_error = str(exc)
                    self._append_log(rt, f"--- Lỗi tự động khởi chạy Companion: {exc} ---")

    def get_custom_companion_logs(self, ext_id: str, lines: int = 150) -> dict[str, Any]:
        self._ensure_loaded()
        if ext_id not in self._entries:
            raise KeyError("Không tìm thấy extension.")
        rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
        tail = list(rt.logs)[-max(1, min(500, lines)) :]
        return {"ext_id": ext_id, "lines": tail, "text": "\n".join(tail)}

    def clear_custom_companion_logs(self, ext_id: str) -> bool:
        self._ensure_loaded()
        if ext_id not in self._entries:
            return False
        rt = self._runtimes.setdefault(ext_id, _CustomCompanionRuntime())
        rt.logs.clear()
        return True

    def export_zip(self, ext_id: str) -> Path:
        self._ensure_loaded()
        entry = self._entries.get(ext_id)
        if not entry:
            raise KeyError("Không tìm thấy extension.")
        ext_dir = Path(entry.path).resolve()
        if not ext_dir.is_dir() or not (ext_dir / "manifest.json").is_file():
            raise ValueError("Thư mục extension hoặc manifest.json không tồn tại.")

        meta = _inspect_extension_dir(ext_dir)
        ver = _slugify(meta.get("version") or "", fallback="").strip("-")
        slug = _slugify((entry.name or meta.get("manifest_name") or ext_dir.name))
        out_name = f"{slug}-v{ver}.zip" if ver else f"{slug}.zip"

        self._exports_dir.mkdir(parents=True, exist_ok=True)
        zip_path = (self._exports_dir / out_name).resolve()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, filenames in os.walk(ext_dir):
                dirs[:] = [d for d in dirs if d.lower() not in _IGNORE_NAMES]
                for fname in filenames:
                    if fname.lower() in _IGNORE_NAMES:
                        continue
                    src_file = Path(root) / fname
                    rel = src_file.relative_to(ext_dir).as_posix()
                    zf.write(src_file, arcname=rel)
        return zip_path


extension_manager = ExtensionManager()
