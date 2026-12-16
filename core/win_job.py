"""Windows process governance: Job Objects, priority flags, RAM/VRAM telemetry, and HWND focus."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import threading
import time
from typing import Any, Callable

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
_SW_SHOWMAXIMIZED = 3
_SW_SHOW = 5
_SW_RESTORE = 9
_HWND_TOPMOST = ctypes.c_void_p(-1) if IS_WINDOWS else -1
_HWND_NOTOPMOST = ctypes.c_void_p(-2) if IS_WINDOWS else -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_SHOWWINDOW = 0x0040
_ASFW_ANY = 0xFFFFFFFF
_SPI_GETWORKAREA = 48
_WM_HOTKEY = 0x0312
_WM_QUIT = 0x0012
_MOD_ALT = 0x0001
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_WIN = 0x0008
_MOD_NOREPEAT = 0x4000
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
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _user32.AllowSetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    _user32.RegisterHotKey.restype = wintypes.BOOL
    _user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.UnregisterHotKey.restype = wintypes.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    _user32.GetMessageW.restype = ctypes.c_int
    _user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostThreadMessageW.restype = wintypes.BOOL
    _user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL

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


def create_child_job_for_pid(pid: int | None) -> WindowsJobObject | None:
    """Assign pid to the root global job first, then wrap it in a leaf per-worker child job.

    On Windows 8+ nested jobs, assigning a PID to a per-worker job before an empty global job
    would nest the global job *under* the per-worker job, so closing the per-worker job would
    terminate all sibling processes in the global job (e.g. ui_window.py).
    """
    if not IS_WINDOWS or not pid:
        return None
    assign_pid_to_job(pid)
    child_job = WindowsJobObject()
    if child_job.active and child_job.assign_pid(pid):
        return child_job
    child_job.close()
    return None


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


def allow_set_foreground_window(pid: int | None = None) -> bool:
    """Grant foreground activation privilege from the active tray/launcher process to a target PID."""
    if not IS_WINDOWS:
        return False
    try:
        target = int(pid) if pid else _ASFW_ANY
        return bool(_user32.AllowSetForegroundWindow(target))
    except Exception:
        return False


def get_foreground_hwnd() -> int:
    """Return the current Windows foreground HWND as an integer, or 0 if unavailable."""
    if not IS_WINDOWS:
        return 0
    try:
        return int(_user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def find_hwnd_by_pid(pid: int, title: str | None = None) -> int:
    """Enumerate top-level windows belonging to pid, preferring exact title match."""
    if not IS_WINDOWS or not pid:
        return 0
    target_pid = int(pid)
    exact_matches: list[int] = []
    pid_matches: list[int] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        try:
            win_pid = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) != target_pid:
                return True
            if title is not None:
                length = _user32.GetWindowTextLengthW(hwnd)
                win_title = ""
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    _user32.GetWindowTextW(hwnd, buf, length + 1)
                    win_title = buf.value
                if win_title == title:
                    exact_matches.append(int(hwnd))
                    return False
            pid_matches.append(int(hwnd))
        except Exception:
            pass
        return True

    try:
        proc = _WNDENUMPROC(_callback)
        _user32.EnumWindows(proc, 0)
    except Exception:
        return 0
    if exact_matches:
        return exact_matches[0]
    return pid_matches[0] if pid_matches else 0


def is_hwnd_maximized(hwnd: int | None) -> bool:
    """Return True if the target HWND currently has Windows maximized (zoomed) state."""
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        hwnd_int = int(hwnd)
        return bool(_user32.IsWindow(hwnd_int) and _user32.IsZoomed(hwnd_int))
    except Exception:
        return False


def focus_hwnd(hwnd: int | None, *, maximize: bool = False) -> bool:
    """Show, restore or maximize, raise Z-order, and reliably bring hwnd to the Windows foreground."""
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        hwnd_int = int(hwnd)
        if not _user32.IsWindow(hwnd_int):
            return False

        if maximize or _user32.IsZoomed(hwnd_int):
            _user32.ShowWindow(hwnd_int, _SW_SHOWMAXIMIZED)
        elif _user32.IsIconic(hwnd_int):
            _user32.ShowWindow(hwnd_int, _SW_RESTORE)
        else:
            _user32.ShowWindow(hwnd_int, _SW_SHOW)

        fg_hwnd = _user32.GetForegroundWindow()
        cur_tid = _kernel32.GetCurrentThreadId()
        fg_pid = wintypes.DWORD(0)
        fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid)) if fg_hwnd else 0
        target_pid = wintypes.DWORD(0)
        target_tid = _user32.GetWindowThreadProcessId(hwnd_int, ctypes.byref(target_pid))

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(_user32.AttachThreadInput(cur_tid, target_tid, True))

            flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_SHOWWINDOW
            _user32.SetWindowPos(hwnd_int, _HWND_TOPMOST, 0, 0, 0, 0, flags)
            _user32.SetWindowPos(hwnd_int, _HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            _user32.BringWindowToTop(hwnd_int)
            res = bool(_user32.SetForegroundWindow(hwnd_int))
        finally:
            if attached_target:
                _user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                _user32.AttachThreadInput(cur_tid, fg_tid, False)

        return res or (_user32.GetForegroundWindow() == hwnd_int)
    except Exception:
        return False


def get_work_area() -> tuple[int, int, int, int]:
    """Return primary screen work area (left, top, right, bottom) excluding taskbar."""
    if not IS_WINDOWS:
        return (0, 0, 1280, 720)
    try:
        rect = wintypes.RECT()
        if _user32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        pass
    return (0, 0, 1280, 720)


_HOTKEY_VK_MAP: dict[str, int] = {
    "SPACE": 0x20,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "BACKSPACE": 0x08,
    "INS": 0x2D,
    "INSERT": 0x2D,
    "DEL": 0x2E,
    "DELETE": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PGUP": 0x21,
    "PGDN": 0x22,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "`": 0xC0,
    "BACKTICK": 0xC0,
}


def parse_hotkey_spec(spec: str) -> tuple[int, int] | None:
    """Parse a human hotkey string like 'alt+m' or 'ctrl+shift+m' into (modifiers, vk)."""
    clean = (spec or "").strip().lower()
    if not clean:
        return None
    parts = [p.strip() for p in clean.split("+") if p.strip()]
    if not parts:
        return None

    mods = 0
    key_tok: str | None = None
    for tok in parts:
        if tok in ("alt", "menu"):
            mods |= _MOD_ALT
        elif tok in ("ctrl", "control"):
            mods |= _MOD_CONTROL
        elif tok == "shift":
            mods |= _MOD_SHIFT
        elif tok in ("win", "super", "meta"):
            mods |= _MOD_WIN
        else:
            if key_tok is not None:
                return None
            key_tok = tok

    if not key_tok or mods == 0:
        return None

    vk: int | None = None
    up = key_tok.upper()
    if len(up) == 1 and (("A" <= up <= "Z") or ("0" <= up <= "9")):
        vk = ord(up)
    elif up.startswith("F") and up[1:].isdigit():
        f_num = int(up[1:])
        if 1 <= f_num <= 24:
            vk = 0x70 + (f_num - 1)
    elif up in _HOTKEY_VK_MAP:
        vk = _HOTKEY_VK_MAP[up]

    if vk is None:
        return None
    return (mods | _MOD_NOREPEAT, vk)


class GlobalHotkeyManager:
    """Zero-polling Win32 RegisterHotKey background listener."""

    _HOTKEY_ID = 0x4F4D  # 'OM'

    def __init__(self, spec: str, callback: Callable[[], None]) -> None:
        self._spec = (spec or "alt+m").strip().lower()
        self._callback = callback
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._stop_requested = False

    def start(self) -> bool:
        if not IS_WINDOWS:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_requested = False
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="omnihub-hotkey", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=1.5)
        return self._thread_id != 0

    def _run(self) -> None:
        tid = int(_kernel32.GetCurrentThreadId())
        self._thread_id = tid
        parsed = parse_hotkey_spec(self._spec)
        if parsed:
            _user32.RegisterHotKey(None, self._HOTKEY_ID, parsed[0], parsed[1])
        self._ready.set()

        msg = wintypes.MSG()
        while not self._stop_requested:
            ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            if msg.message == _WM_HOTKEY and int(msg.wParam) == self._HOTKEY_ID:
                try:
                    self._callback()
                except Exception:
                    pass
        try:
            _user32.UnregisterHotKey(None, self._HOTKEY_ID)
        except Exception:
            pass
        self._thread_id = 0

    def set_hotkey(self, spec: str) -> bool:
        parsed = parse_hotkey_spec(spec)
        if parsed is None:
            return False
        self._spec = spec.strip().lower()
        if not IS_WINDOWS:
            return True
        self.stop()
        return self.start()

    def stop(self) -> None:
        self._stop_requested = True
        tid = self._thread_id
        if IS_WINDOWS and tid:
            try:
                _user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        th = self._thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
        self._thread = None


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
