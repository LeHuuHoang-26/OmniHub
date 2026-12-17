//! Native Windows system utilities: Job Objects, RAM trimming, process telemetry,
//! Single-Instance Mutex, Run Registry auto-start, Explorer open, and GPU VRAM query.

use serde::Serialize;
use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::path::Path;
use std::process::Command;
use std::sync::OnceLock;
use windows_sys::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows_sys::Win32::System::ProcessStatus::{
    K32EmptyWorkingSet, K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS,
};
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
    HKEY_CURRENT_USER, KEY_READ, KEY_WRITE, REG_SZ,
};
use windows_sys::Win32::System::Threading::{
    CreateMutexW, GetCurrentProcess, OpenProcess, TerminateProcess, PROCESS_QUERY_INFORMATION,
    PROCESS_SET_QUOTA, PROCESS_TERMINATE, PROCESS_VM_READ,
};

pub const CREATE_NO_WINDOW: u32 = 0x0800_0000;

fn to_wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

/// Windows Job Object configured with KILL_ON_JOB_CLOSE so child processes never leak as zombies.
pub struct WindowsJobObject {
    handle: isize,
}

unsafe impl Send for WindowsJobObject {}
unsafe impl Sync for WindowsJobObject {}

impl WindowsJobObject {
    pub fn new() -> Self {
        unsafe {
            let h: HANDLE = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if h.is_null() {
                return Self { handle: 0 };
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                h,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const std::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(h);
                return Self { handle: 0 };
            }
            Self { handle: h as isize }
        }
    }

    pub fn is_active(&self) -> bool {
        self.handle != 0
    }

    pub fn assign_pid(&self, pid: u32) -> bool {
        if self.handle == 0 || pid == 0 {
            return false;
        }
        unsafe {
            let proc_h = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, 0, pid);
            if proc_h.is_null() {
                return false;
            }
            let ok = AssignProcessToJobObject(self.handle as HANDLE, proc_h) != 0;
            CloseHandle(proc_h);
            ok
        }
    }

    pub fn terminate_all(&self) {
        if self.handle != 0 {
            unsafe {
                TerminateJobObject(self.handle as HANDLE, 0);
            }
        }
    }
}

impl Drop for WindowsJobObject {
    fn drop(&mut self) {
        if self.handle != 0 {
            unsafe {
                CloseHandle(self.handle as HANDLE);
            }
            self.handle = 0;
        }
    }
}

static GLOBAL_JOB: OnceLock<WindowsJobObject> = OnceLock::new();

pub fn global_job() -> &'static WindowsJobObject {
    GLOBAL_JOB.get_or_init(WindowsJobObject::new)
}

pub fn create_child_job_for_pid(pid: u32) -> Option<WindowsJobObject> {
    let job = WindowsJobObject::new();
    if job.is_active() && job.assign_pid(pid) {
        Some(job)
    } else {
        None
    }
}

/// Acquire a named single-instance Windows Mutex. Returns `Some(SingleInstanceGuard)` if acquired,
/// or `None` if another instance already holds it.
pub struct SingleInstanceGuard {
    handle: isize,
}

impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        if self.handle != 0 {
            unsafe {
                CloseHandle(self.handle as HANDLE);
            }
            self.handle = 0;
        }
    }
}

pub fn acquire_single_instance(mutex_name: &str) -> Option<SingleInstanceGuard> {
    let w = to_wide(mutex_name);
    unsafe {
        let h = CreateMutexW(std::ptr::null(), 0, w.as_ptr());
        if h.is_null() {
            return Some(SingleInstanceGuard { handle: 0 });
        }
        if GetLastError() == ERROR_ALREADY_EXISTS {
            CloseHandle(h);
            return None;
        }
        Some(SingleInstanceGuard { handle: h as isize })
    }
}

/// Query exact Working Set RAM in MB for a given PID via K32GetProcessMemoryInfo.
pub fn get_process_ram_mb(pid: u32) -> f64 {
    if pid == 0 {
        return 0.0;
    }
    unsafe {
        let h = if pid == std::process::id() {
            GetCurrentProcess()
        } else {
            OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, 0, pid)
        };
        if h.is_null() {
            return 0.0;
        }
        let mut pmc: PROCESS_MEMORY_COUNTERS = std::mem::zeroed();
        pmc.cb = std::mem::size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
        let ok = K32GetProcessMemoryInfo(h, &mut pmc, pmc.cb);
        if pid != std::process::id() {
            CloseHandle(h);
        }
        if ok == 0 {
            return 0.0;
        }
        ((pmc.WorkingSetSize as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0
    }
}

/// Ask Windows to trim current process working set pages (zero-cost memory release).
pub fn trim_working_set() -> bool {
    unsafe { K32EmptyWorkingSet(GetCurrentProcess()) != 0 }
}

pub fn kill_pid(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    unsafe {
        let h = OpenProcess(PROCESS_TERMINATE, 0, pid);
        if h.is_null() {
            return false;
        }
        let ok = TerminateProcess(h, 1) != 0;
        CloseHandle(h);
        ok
    }
}

/// Measure total working set RAM (MB) of a process and all its descendant processes using `sysinfo`.
pub fn get_process_tree_ram_mb(root_pid: u32) -> f64 {
    use sysinfo::{Pid, ProcessesToUpdate, System};
    let mut sys = System::new();
    sys.refresh_processes(ProcessesToUpdate::All, true);
    let mut visited = std::collections::HashSet::new();
    let mut stack = vec![Pid::from_u32(root_pid)];
    let mut total_bytes: u64 = 0;

    while let Some(cur) = stack.pop() {
        if !visited.insert(cur) {
            continue;
        }
        if let Some(proc_info) = sys.process(cur) {
            total_bytes = total_bytes.saturating_add(proc_info.memory());
        }
        for (pid, p) in sys.processes() {
            if p.parent() == Some(cur) && !visited.contains(pid) {
                stack.push(*pid);
            }
        }
    }
    ((total_bytes as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0
}

pub fn is_autostart_enabled(reg_path: &str, value_name: &str) -> bool {
    let w_path = to_wide(reg_path);
    let w_name = to_wide(value_name);
    unsafe {
        let mut hkey = std::ptr::null_mut();
        if RegOpenKeyExW(HKEY_CURRENT_USER, w_path.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return false;
        }
        let mut kind: u32 = 0;
        let mut len: u32 = 0;
        let rc = RegQueryValueExW(
            hkey,
            w_name.as_ptr(),
            std::ptr::null_mut(),
            &mut kind,
            std::ptr::null_mut(),
            &mut len,
        );
        RegCloseKey(hkey);
        rc == 0 && len > 2
    }
}

pub fn set_autostart(reg_path: &str, value_name: &str, enabled: bool) -> bool {
    let w_path = to_wide(reg_path);
    let w_name = to_wide(value_name);
    unsafe {
        let mut hkey = std::ptr::null_mut();
        if RegOpenKeyExW(HKEY_CURRENT_USER, w_path.as_ptr(), 0, KEY_WRITE, &mut hkey) != 0 {
            return false;
        }
        let ok = if enabled {
            let exe = std::env::current_exe()
                .map(|p| format!("\"{}\" --minimized", p.display()))
                .unwrap_or_default();
            let w_val = to_wide(&exe);
            RegSetValueExW(
                hkey,
                w_name.as_ptr(),
                0,
                REG_SZ,
                w_val.as_ptr() as *const u8,
                (w_val.len() * 2) as u32,
            ) == 0
        } else {
            let rc = RegDeleteValueW(hkey, w_name.as_ptr());
            rc == 0 || rc == 2 // ERROR_FILE_NOT_FOUND
        };
        RegCloseKey(hkey);
        ok
    }
}

pub fn open_in_explorer(target: &Path, select_file: bool) -> std::io::Result<()> {
    use std::os::windows::process::CommandExt;
    let mut cmd = Command::new("explorer.exe");
    if select_file && target.is_file() {
        cmd.arg(format!("/select,{}", target.display()));
    } else {
        cmd.arg(target);
    }
    cmd.creation_flags(CREATE_NO_WINDOW).spawn()?;
    Ok(())
}

#[derive(Debug, Clone, Serialize)]
pub struct GpuVramInfo {
    pub available: bool,
    pub name: String,
    pub total_mb: i64,
    pub used_mb: i64,
    pub free_mb: i64,
}

pub fn query_gpu_vram() -> GpuVramInfo {
    use std::os::windows::process::CommandExt;
    let output = Command::new("nvidia-smi")
        .args([
            "--query-gpu=name,memory.total,memory.used,memory.free",
            "--format=csv,noheader,nounits",
        ])
        .creation_flags(CREATE_NO_WINDOW)
        .output();

    if let Ok(out) = output {
        if out.status.success() {
            let txt = String::from_utf8_lossy(&out.stdout);
            if let Some(first_line) = txt.lines().next() {
                let parts: Vec<&str> = first_line.split(',').map(|s| s.trim()).collect();
                if parts.len() >= 4 {
                    return GpuVramInfo {
                        available: true,
                        name: parts[0].to_string(),
                        total_mb: parts[1].parse().unwrap_or(0),
                        used_mb: parts[2].parse().unwrap_or(0),
                        free_mb: parts[3].parse().unwrap_or(0),
                    };
                }
            }
        }
    }
    GpuVramInfo {
        available: false,
        name: String::new(),
        total_mb: 0,
        used_mb: 0,
        free_mb: 0,
    }
}

pub fn parse_hotkey_spec(spec: &str) -> Option<(Vec<String>, String)> {
    let clean = spec.trim().to_lowercase();
    if clean.is_empty() {
        return None;
    }
    let parts: Vec<String> = clean
        .split('+')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    if parts.len() < 2 {
        return None;
    }
    let key = parts.last()?.clone();
    let mods = parts[..parts.len() - 1].to_vec();
    let valid_mods = ["alt", "ctrl", "control", "shift", "win", "super"];
    if !mods.iter().all(|m| valid_mods.contains(&m.as_str())) {
        return None;
    }
    let key_valid = (key.len() == 1 && key.chars().all(|c| c.is_ascii_alphanumeric()))
        || (key.starts_with('f')
            && key[1..]
                .parse::<u8>()
                .map(|n| (1..=12).contains(&n))
                .unwrap_or(false))
        || matches!(key.as_str(), "space" | "tab" | "enter" | "escape" | "esc");
    if !key_valid {
        return None;
    }
    Some((mods, key))
}

/// Send a native Windows toast notification (hidden PowerShell WinRT, non-blocking).
pub fn send_windows_toast(title: &str, message: &str) -> bool {
    use std::os::windows::process::CommandExt;
    let esc = |s: &str| {
        s.replace('&', "&amp;")
            .replace('<', "&lt;")
            .replace('>', "&gt;")
            .replace('"', "&quot;")
            .replace('\'', "''")
    };
    let t = esc(title);
    let m = esc(message);
    let ps = format!(
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; \
         [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; \
         $xml = New-Object Windows.Data.Xml.Dom.XmlDocument; \
         $xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">{}</text><text id=\"2\">{}</text></binding></visual></toast>'); \
         $toast = New-Object Windows.UI.Notifications.ToastNotification $xml; \
         [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('OmniHub.Desktop.Suite').Show($toast);",
        t, m
    );
    Command::new("powershell.exe")
        .args(["-NoProfile", "-WindowStyle", "Hidden", "-Command", &ps])
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
        .is_ok()
}

/// Launch a lightweight native Windows Forms screen-region capture overlay and return the PNG path.
pub fn capture_screen_region_png() -> Result<Option<std::path::PathBuf>, String> {
    use std::os::windows::process::CommandExt;
    let out_path = std::env::temp_dir().join(format!(
        "omnihub_snip_{}.png",
        uuid::Uuid::new_v4().simple()
    ));
    let out_str = out_path.to_string_lossy().replace('\'', "''");
    let script = format!(
        r#"
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap($vs.Width, $vs.Height)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($vs.Left, $vs.Top, 0, 0, $bmp.Size)
$g.Dispose()

$form = New-Object System.Windows.Forms.Form
$form.FormBorderStyle = 'None'
$form.StartPosition = 'Manual'
$form.Bounds = $vs
$form.TopMost = $true
$form.Cursor = [System.Windows.Forms.Cursors]::Cross
$form.DoubleBuffered = $true
$form.BackgroundImage = $bmp

$script:dragging = $false
$script:p0 = [System.Drawing.Point]::Empty
$script:rect = [System.Drawing.Rectangle]::Empty
$script:saved = $false

$form.Add_KeyDown({{ if ($_.KeyCode -eq 'Escape') {{ $form.Close() }} }})
$form.Add_MouseDown({{
    if ($_.Button -eq 'Right') {{ $form.Close(); return }}
    $script:dragging = $true
    $script:p0 = $_.Location
    $script:rect = [System.Drawing.Rectangle]::Empty
}})
$form.Add_MouseMove({{
    if (-not $script:dragging) {{ return }}
    $x = [Math]::Min($script:p0.X, $_.X)
    $y = [Math]::Min($script:p0.Y, $_.Y)
    $w = [Math]::Abs($_.X - $script:p0.X)
    $h = [Math]::Abs($_.Y - $script:p0.Y)
    $script:rect = New-Object System.Drawing.Rectangle($x, $y, $w, $h)
    $form.Invalidate()
}})
$form.Add_MouseUp({{
    if (-not $script:dragging) {{ return }}
    $script:dragging = $false
    if ($script:rect.Width -ge 10 -and $script:rect.Height -ge 10) {{
        $crop = $bmp.Clone($script:rect, $bmp.PixelFormat)
        $crop.Save('{out_str}', [System.Drawing.Imaging.ImageFormat]::Png)
        $crop.Dispose()
        $script:saved = $true
        $form.Close()
    }}
}})
$form.Add_Paint({{
    $shade = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(110, 15, 23, 42))
    $_.Graphics.FillRectangle($shade, 0, 0, $form.Width, $form.Height)
    $shade.Dispose()
    if ($script:rect.Width -gt 2 -and $script:rect.Height -gt 2) {{
        $_.Graphics.DrawImage($bmp, $script:rect, $script:rect, [System.Drawing.GraphicsUnit]::Pixel)
        $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(255, 56, 189, 248), 2)
        $_.Graphics.DrawRectangle($pen, $script:rect)
        $pen.Dispose()
    }}
}})
[void]$form.ShowDialog()
$bmp.Dispose()
if ($script:saved) {{ Write-Output 'SAVED' }} else {{ Write-Output 'CANCELLED' }}
"#
    );
    let output = Command::new("powershell.exe")
        .args(["-NoProfile", "-STA", "-Command", &script])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map_err(|e| format!("Không mở được công cụ chụp màn hình: {}", e))?;
    let stdout = String::from_utf8_lossy(&output.stdout);
    if stdout.contains("SAVED") && out_path.is_file() {
        Ok(Some(out_path))
    } else {
        Ok(None)
    }
}

#[link(name = "shell32")]
extern "system" {
    fn SetCurrentProcessExplicitAppUserModelID(app_id: *const u16) -> i32;
}

#[link(name = "kernel32")]
extern "system" {
    fn GetModuleHandleW(lp_module_name: *const u16) -> *mut std::ffi::c_void;
}

/// Bind an explicit Windows AppUserModelID before creating windows so Taskbar grouping,
/// pinning ("Pin to taskbar"), and Toast notifications always resolve OmniHub's logo cleanly.
pub fn set_windows_app_id(app_id: &str) {
    let wide = to_wide(app_id);
    unsafe {
        let _ = SetCurrentProcessExplicitAppUserModelID(wide.as_ptr());
    }
}

/// Apply native multi-size Windows icon (`ICON_BIG` for Taskbar/Alt+Tab + `ICON_SMALL` for titlebar)
/// directly onto an HWND, preferring the `.ico` file and falling back to embedded EXE resource #1.
pub fn apply_hwnd_icon(hwnd: isize, ico_path: &Path) {
    if hwnd == 0 {
        return;
    }
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        LoadImageW, SendMessageW, ICON_BIG, ICON_SMALL, IMAGE_ICON, LR_DEFAULTSIZE,
        LR_LOADFROMFILE, LR_SHARED, WM_SETICON,
    };
    let load_pair = |cx: i32, cy: i32| -> isize {
        unsafe {
            if ico_path.is_file() {
                let wpath = to_wide(&ico_path.to_string_lossy());
                let h = LoadImageW(
                    std::ptr::null_mut(),
                    wpath.as_ptr(),
                    IMAGE_ICON,
                    cx,
                    cy,
                    LR_LOADFROMFILE,
                );
                if !h.is_null() {
                    return h as isize;
                }
            }
            let hmod = GetModuleHandleW(std::ptr::null());
            let h = LoadImageW(
                hmod,
                1usize as *const u16, // MAKEINTRESOURCEW(1) from build.rs `1 ICON`
                IMAGE_ICON,
                cx,
                cy,
                LR_SHARED | LR_DEFAULTSIZE,
            );
            h as isize
        }
    };

    let big = load_pair(48, 48);
    let small = load_pair(16, 16);
    unsafe {
        if big != 0 {
            SendMessageW(hwnd as _, WM_SETICON, ICON_BIG as usize, big);
        }
        if small != 0 {
            SendMessageW(hwnd as _, WM_SETICON, ICON_SMALL as usize, small);
        }
    }
}
