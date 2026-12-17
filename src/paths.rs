//! Centralized paths, portable vs %LOCALAPPDATA% fallback, and binary/model discovery.

use serde::Serialize;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

pub const HUB_HOST: &str = "127.0.0.1";
pub const APP_NAME: &str = "OmniHub";
pub const MUTEX_NAME: &str = "Local\\OmniHubRustSingleInstanceMutex";
pub const RUN_REG_PATH: &str = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";
pub const RUN_VALUE_NAME: &str = "OmniHubRust";

#[derive(Debug, Clone)]
pub struct AppPaths {
    pub app_root: PathBuf,
    pub bundle_root: PathBuf,
    pub data_dir: PathBuf,
    pub tg_data_dir: PathBuf,
    pub lumi_data_dir: PathBuf,
    pub webview_storage_dir: PathBuf,
    pub bin_dir: PathBuf,
    pub models_dir: PathBuf,
    pub assets_dir: PathBuf,
    pub web_dir: PathBuf,
    pub lumi_static_dir: PathBuf,
    pub tg_static_dir: PathBuf,
    pub log_path: PathBuf,
    pub hub_config_path: PathBuf,
    pub hub_port: u16,
    pub companion_port: u16,
}

static GLOBAL_PATHS: OnceLock<AppPaths> = OnceLock::new();

pub fn paths() -> &'static AppPaths {
    GLOBAL_PATHS.get_or_init(AppPaths::detect)
}

fn is_dir_writable(path: &Path) -> bool {
    if fs::create_dir_all(path).is_err() {
        return false;
    }
    let probe = path.join(format!(".omni_write_probe_{}", std::process::id()));
    match fs::write(&probe, b"1") {
        Ok(()) => {
            let _ = fs::remove_file(&probe);
            true
        }
        Err(_) => false,
    }
}

pub fn default_appdata_data_dir() -> PathBuf {
    let base = env::var("LOCALAPPDATA")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            env::var("USERPROFILE")
                .ok()
                .map(|p| PathBuf::from(p).join("AppData").join("Local"))
        })
        .unwrap_or_else(|| PathBuf::from("."));
    base.join("OmniHub-Rust").join("data")
}

pub fn resolve_data_dir(app_root: &Path) -> PathBuf {
    if let Ok(env_dir) = env::var("OMNIHUB_DATA_DIR") {
        if !env_dir.trim().is_empty() {
            return PathBuf::from(env_dir.trim());
        }
    }
    let portable = app_root.join("data");
    if is_dir_writable(&portable) {
        return portable;
    }
    default_appdata_data_dir()
}

fn detect_roots() -> (PathBuf, PathBuf) {
    let exe_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

    // When running via `cargo run` (`target/debug/omnihub.exe` or `target/release/omnihub.exe`),
    // locate the project root containing `web/index.html`.
    let mut candidate = exe_dir.clone();
    for _ in 0..4 {
        if candidate.join("web").join("index.html").is_file() {
            return (candidate.clone(), candidate);
        }
        if let Some(parent) = candidate.parent() {
            candidate = parent.to_path_buf();
        } else {
            break;
        }
    }
    if let Ok(cwd) = env::current_dir() {
        if cwd.join("web").join("index.html").is_file() {
            return (cwd.clone(), cwd);
        }
    }
    (exe_dir.clone(), exe_dir)
}

impl AppPaths {
    pub fn detect() -> Self {
        let (app_root, bundle_root) = detect_roots();
        let data_dir = resolve_data_dir(&app_root);
        let tg_data_dir = data_dir.join("telegram");
        let lumi_data_dir = data_dir.join("lumiscan");
        let webview_storage_dir = data_dir.join("webview");
        let bin_dir = app_root.join("bin");
        let models_dir = app_root.join("models");
        let assets_dir = bundle_root.join("assets");
        let web_dir = bundle_root.join("web");
        let lumi_static_dir = if bundle_root.join("modules_static").join("lumiscan").is_dir() {
            bundle_root.join("modules_static").join("lumiscan")
        } else {
            bundle_root.join("modules").join("lumiscan").join("static")
        };
        let tg_static_dir = if bundle_root.join("modules_static").join("telegram").is_dir() {
            bundle_root.join("modules_static").join("telegram")
        } else {
            bundle_root.join("modules").join("telegram").join("static")
        };
        let log_path = data_dir.join("omnihub.log");
        let hub_config_path = data_dir.join("hub_config.json");
        let hub_port = env::var("OMNIHUB_PORT")
            .ok()
            .and_then(|v| v.parse::<u16>().ok())
            .unwrap_or(8765);
        let companion_port = env::var("OMNIHUB_COMPANION_PORT")
            .ok()
            .and_then(|v| v.parse::<u16>().ok())
            .unwrap_or(17892);

        Self {
            app_root,
            bundle_root,
            data_dir,
            tg_data_dir,
            lumi_data_dir,
            webview_storage_dir,
            bin_dir,
            models_dir,
            assets_dir,
            web_dir,
            lumi_static_dir,
            tg_static_dir,
            log_path,
            hub_config_path,
            hub_port,
            companion_port,
        }
    }

    pub fn ensure_base_dirs(&self) -> std::io::Result<()> {
        for d in [
            &self.data_dir,
            &self.tg_data_dir,
            &self.lumi_data_dir,
            &self.webview_storage_dir,
        ] {
            fs::create_dir_all(d)?;
        }
        // Optional local folders: ignore PermissionError in read-only Program Files installs
        for opt in [&self.bin_dir, &self.models_dir] {
            let _ = fs::create_dir_all(opt);
        }
        Ok(())
    }

    pub fn hub_url(&self) -> String {
        format!("http://{}:{}", HUB_HOST, self.hub_port)
    }
}

pub fn which_in_path(exe_name: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let cand = dir.join(exe_name);
        if cand.is_file() {
            return Some(cand);
        }
        if !exe_name.ends_with(".exe") {
            let cand_exe = dir.join(format!("{}.exe", exe_name));
            if cand_exe.is_file() {
                return Some(cand_exe);
            }
        }
    }
    None
}

pub fn find_ffmpeg() -> Option<PathBuf> {
    let p = paths();
    for cand in [
        p.bin_dir.join("ffmpeg.exe"),
        p.data_dir.join("bin").join("ffmpeg.exe"),
        PathBuf::from(r"D:\Anothers\msys2\ucrt64\bin\ffmpeg.exe"),
        PathBuf::from(r"C:\msys64\ucrt64\bin\ffmpeg.exe"),
        PathBuf::from(r"C:\ffmpeg\bin\ffmpeg.exe"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    which_in_path("ffmpeg")
}

pub fn find_ffprobe() -> Option<PathBuf> {
    if let Some(ff) = find_ffmpeg() {
        if let Some(dir) = ff.parent() {
            let sib = dir.join("ffprobe.exe");
            if sib.is_file() {
                return Some(sib);
            }
        }
    }
    let p = paths();
    for cand in [
        p.bin_dir.join("ffprobe.exe"),
        p.data_dir.join("bin").join("ffprobe.exe"),
        PathBuf::from(r"D:\Anothers\msys2\ucrt64\bin\ffprobe.exe"),
        PathBuf::from(r"C:\msys64\ucrt64\bin\ffprobe.exe"),
        PathBuf::from(r"C:\ffmpeg\bin\ffprobe.exe"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    which_in_path("ffprobe")
}

pub fn find_deno() -> Option<PathBuf> {
    let p = paths();
    for cand in [
        p.bin_dir.join("deno.exe"),
        p.data_dir.join("bin").join("deno.exe"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\bin\deno.exe"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    if let Some(found) = which_in_path("deno") {
        return Some(found);
    }
    env::var("USERPROFILE")
        .ok()
        .map(|h| PathBuf::from(h).join(".deno").join("bin").join("deno.exe"))
        .filter(|c| c.is_file())
}

pub fn find_ytdlp() -> Option<PathBuf> {
    let p = paths();
    for cand in [
        p.bin_dir.join("yt-dlp.exe"),
        p.data_dir.join("bin").join("yt-dlp.exe"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    which_in_path("yt-dlp")
}

pub fn find_llama_server() -> Option<PathBuf> {
    let p = paths();
    for cand in [
        p.bin_dir.join("llama").join("llama-server.exe"),
        p.bin_dir.join("llama-server.exe"),
        p.data_dir.join("bin").join("llama").join("llama-server.exe"),
        p.data_dir.join("bin").join("llama-server.exe"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    which_in_path("llama-server")
}

pub fn find_onnxruntime_dll() -> Option<PathBuf> {
    let p = paths();
    for cand in [
        p.app_root.join("onnxruntime.dll"),
        p.bin_dir.join("onnxruntime.dll"),
        p.data_dir.join("bin").join("onnxruntime.dll"),
        p.models_dir.join("onnxruntime.dll"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\dist\OmniHub\_internal\onnxruntime\capi\onnxruntime.dll"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\.venv\Lib\site-packages\onnxruntime\capi\onnxruntime.dll"),
    ] {
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

pub fn find_ocr_model(filename: &str) -> Option<PathBuf> {
    let p = paths();
    for base in [
        p.models_dir.clone(),
        p.bundle_root.join("models"),
        p.data_dir.join("models"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\models"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\dist\OmniHub\_internal\rapidocr\models"),
        PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\.venv\Lib\site-packages\rapidocr\models"),
    ] {
        let cand = base.join(filename);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

#[derive(Debug, Clone, Serialize)]
pub struct GgufModelInfo {
    pub name: String,
    pub path: String,
    pub size_mb: f64,
}

pub fn list_gguf_models() -> Vec<GgufModelInfo> {
    let p = paths();
    let mut out = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for dir in [&p.models_dir, &p.data_dir.join("models")] {
        if let Ok(rd) = fs::read_dir(dir) {
            let mut entries: Vec<PathBuf> = rd
                .flatten()
                .map(|e| e.path())
                .filter(|path| {
                    path.extension()
                        .and_then(|e| e.to_str())
                        .map(|e| e.eq_ignore_ascii_case("gguf"))
                        .unwrap_or(false)
                })
                .collect();
            entries.sort();
            for path in entries {
                let canon = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
                if !seen.insert(canon) {
                    continue;
                }
                let size_mb = fs::metadata(&path)
                    .map(|m| (m.len() as f64 / (1024.0 * 1024.0) * 10.0).round() / 10.0)
                    .unwrap_or(0.0);
                let name = path
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("model.gguf")
                    .to_string();
                out.push(GgufModelInfo {
                    name,
                    path: path.to_string_lossy().to_string(),
                    size_mb,
                });
            }
        }
    }
    out
}

pub fn default_downloads_subdir(subdir: &str) -> PathBuf {
    let home = env::var("USERPROFILE")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("."));
    home.join("Downloads").join(subdir)
}
