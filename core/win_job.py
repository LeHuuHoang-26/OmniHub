"""Windows process governance: Job Objects, priority flags, RAM/VRAM telemetry, and HWND focus."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import time
from typing import Any

IS_WINDOWS = os.name == "nt"

# Subprocess creation flags: hide console window + below normal CPU priority
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
SUBPROCESS_FLAGS = (CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if IS_WINDOWS else 0
UI_SUBPROCESS_FLAGS = CREATE_NO_WINDOW if IS_WINDOWS else 0

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SW_RESTORE = 9
_TH32CS_SNAPPROCESS = 0x00000002
_STILL_ACTIVE = 259
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value if IS_WINDOWS else -1

_GPU_CACHE: tuple[float, dict[str, Any]] | None = None


if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
    _kernel32.SetProcessWorkingSetSize.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL

    _shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
    _shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long


class WindowsJobObject:
    """Ensures every spawned worker subprocess exits if the parent daemon exits or crashes."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if not IS_WINDOWS:
            return
        try:
            handle = _kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = int(handle)
            else:
                _kernel32.CloseHandle(handle)
        except Exception:
            self._handle = None

    @property
    def active(self) -> bool:
        return bool(self._handle)

    def assign_pid(self, pid: int | None) -> bool:
        if not IS_WINDOWS or not self._handle or not pid:
            return False
        proc_handle = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
        if not proc_handle:
            return False
        try:
            return bool(_kernel32.AssignProcessToJobObject(self._handle, proc_handle))
        finally:
            _kernel32.CloseHandle(proc_handle)

    def close(self) -> None:
        if IS_WINDOWS and self._handle:
            try:
                _kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


_GLOBAL_JOB: WindowsJobObject | None = None


def get_job_object() -> WindowsJobObject:
    global _GLOBAL_JOB
    if _GLOBAL_JOB is None:
        _GLOBAL_JOB = WindowsJobObject()
    return _GLOBAL_JOB


def assign_pid_to_job(pid: int | None) -> bool:
    return get_job_object().assign_pid(pid)


def get_process_ram_mb(pid: int | None) -> float:
    """Return working set RAM in MB for a given PID, or 0.0 if unavailable."""
    if not IS_WINDOWS or not pid:
        return 0.0
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return 0.0
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024 * 1024), 1)
        return 0.0
    except Exception:
        return 0.0
    finally:
        _kernel32.CloseHandle(handle)


def list_descendant_pids(root_pid: int | None) -> list[int]:
    """Return all child/grandchild PIDs of root_pid (excluding root_pid itself)."""
    if not IS_WINDOWS or not root_pid:
        return []
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        return []
    children_map: dict[int, list[int]] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                children_map.setdefault(ppid, []).append(pid)
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    except Exception:
        return []
    finally:
        _kernel32.CloseHandle(snap)

    descendants: list[int] = []
    seen = {int(root_pid)}
    queue = [int(root_pid)]
    while queue:
        parent = queue.pop(0)
        for child in children_map.get(parent, ()):
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                queue.append(child)
    return descendants


def get_process_tree_ram_mb(root_pid: int | None) -> float:
    """Return total working set RAM in MB across root_pid and its descendants."""
    if not IS_WINDOWS or not root_pid:
        return 0.0
    pids = [int(root_pid), *list_descendant_pids(root_pid)]
    total = sum(get_process_ram_mb(p) for p in pids)
    return round(total, 1)


def is_pid_running(pid: int | None) -> bool:
    """Return True if a Windows process with the given PID is still active."""
    if not IS_WINDOWS or not pid:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return int(code.value) == _STILL_ACTIVE
        return False
    except Exception:
        return False
    finally:
        _kernel32.CloseHandle(handle)


def kill_pid_win(pid: int | None) -> bool:
    """Forcibly terminate a Windows process by PID."""
    if not IS_WINDOWS or not pid:
        return False
    handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return False
    try:
        return bool(_kernel32.TerminateProcess(handle, 1))
    except Exception:
        return False
    finally:
        _kernel32.CloseHandle(handle)


def trim_working_set() -> bool:
    """Ask Windows to trim unused pages from the current daemon working set."""
    if not IS_WINDOWS:
        return False
    try:
        max_size = ctypes.c_size_t(-1).value
        return bool(_kernel32.SetProcessWorkingSetSize(_kernel32.GetCurrentProcess(), max_size, max_size))
    except Exception:
        return False


def set_windows_app_id(app_id: str) -> None:
    if not IS_WINDOWS:
        return
    try:
        _shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def focus_hwnd(hwnd: int | None) -> bool:
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, _SW_RESTORE)
        return bool(_user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


def query_gpu_vram(max_age_sec: float = 5.0) -> dict[str, Any]:
    """Query NVIDIA GPU VRAM via nvidia-smi (cached briefly to avoid spawn spam)."""
    global _GPU_CACHE
    now = time.monotonic()
    if _GPU_CACHE is not None and (now - _GPU_CACHE[0]) < max_age_sec:
        return dict(_GPU_CACHE[1])

    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW

    result: dict[str, Any] = {"available": False}
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            **kwargs,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            line = proc.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4:
                result = {
                    "available": True,
                    "name": parts[0],
                    "total_mb": int(float(parts[1])),
                    "used_mb": int(float(parts[2])),
                    "free_mb": int(float(parts[3])),
                }
    except Exception:
        result = {"available": False}

    _GPU_CACHE = (now, result)
    return dict(result)
