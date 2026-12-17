//! Persistent Hub configuration, Bot Overlay config, and LRU cache pruning.

use crate::paths::paths;
use crate::win_sys::parse_hotkey_spec;
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct HubConfig {
    pub max_downloads: usize,
    pub max_ffmpeg: usize,
    pub ocr_ttl_sec: u64,
    pub ai_ttl_sec: u64,
    pub tg_idle_sec: u64,
    pub thumb_cache_max_mb: u64,
    pub companion_enabled: bool,
    pub ai_model_path: String,
    pub ai_vram_guard_mb: i64,
    pub ai_cpu_threads: usize,
}

impl Default for HubConfig {
    fn default() -> Self {
        Self {
            max_downloads: 2,
            max_ffmpeg: 1,
            ocr_ttl_sec: 180,
            ai_ttl_sec: 180,
            tg_idle_sec: 480,
            thumb_cache_max_mb: 100,
            companion_enabled: true,
            ai_model_path: String::new(),
            ai_vram_guard_mb: 2200,
            ai_cpu_threads: 4,
        }
    }
}

impl HubConfig {
    pub fn normalize(&mut self) {
        self.max_downloads = self.max_downloads.clamp(1, 4);
        self.max_ffmpeg = self.max_ffmpeg.clamp(1, 2);
        self.ocr_ttl_sec = self.ocr_ttl_sec.clamp(30, 1800);
        self.ai_ttl_sec = self.ai_ttl_sec.clamp(30, 1800);
        self.tg_idle_sec = self.tg_idle_sec.clamp(60, 3600);
        self.thumb_cache_max_mb = self.thumb_cache_max_mb.clamp(20, 1000);
        self.ai_model_path = self.ai_model_path.trim().to_string();
        self.ai_vram_guard_mb = self.ai_vram_guard_mb.clamp(1000, 16000);
        self.ai_cpu_threads = self.ai_cpu_threads.clamp(1, 16);
    }
}

pub fn atomic_write_json<T: Serialize>(path: &Path, val: &T) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("json.tmp");
    let raw = serde_json::to_string_pretty(val)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    fs::write(&tmp, raw)?;
    if path.exists() {
        let _ = fs::remove_file(path);
    }
    fs::rename(&tmp, path)?;
    Ok(())
}

pub fn load_hub_config() -> HubConfig {
    let p = paths();
    let _ = p.ensure_base_dirs();
    if !p.hub_config_path.is_file() {
        let mut cfg = HubConfig::default();
        cfg.normalize();
        let _ = save_hub_config(&cfg);
        return cfg;
    }
    let mut cfg: HubConfig = fs::read_to_string(&p.hub_config_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default();
    cfg.normalize();
    cfg
}

pub fn save_hub_config(cfg: &HubConfig) -> std::io::Result<()> {
    let mut clean = cfg.clone();
    clean.normalize();
    atomic_write_json(&paths().hub_config_path, &clean)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct BotOverlayConfig {
    pub bg_mode: String,
    pub hotkey: String,
}

impl Default for BotOverlayConfig {
    fn default() -> Self {
        Self {
            bg_mode: "mini".to_string(),
            hotkey: "alt+m".to_string(),
        }
    }
}

pub fn load_bot_overlay_config() -> BotOverlayConfig {
    let p = paths().data_dir.join("bot_overlay.json");
    let mut cfg: BotOverlayConfig = fs::read_to_string(&p)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default();
    if cfg.bg_mode != "mini" && cfg.bg_mode != "audio" {
        cfg.bg_mode = "mini".to_string();
    }
    if parse_hotkey_spec(&cfg.hotkey).is_none() {
        cfg.hotkey = "alt+m".to_string();
    }
    cfg
}

pub fn save_bot_overlay_config(
    bg_mode: Option<&str>,
    hotkey: Option<&str>,
) -> Result<BotOverlayConfig, String> {
    let mut cfg = load_bot_overlay_config();
    if let Some(m) = bg_mode {
        if m == "mini" || m == "audio" {
            cfg.bg_mode = m.to_string();
        }
    }
    if let Some(hk) = hotkey {
        let clean = hk.trim().to_lowercase();
        if !clean.is_empty() {
            if parse_hotkey_spec(&clean).is_none() {
                return Err(format!(
                    "Phím tắt không hợp lệ: {} (ví dụ: alt+m, ctrl+alt+m)",
                    hk
                ));
            }
            cfg.hotkey = clean;
        }
    }
    let p = paths().data_dir.join("bot_overlay.json");
    let _ = atomic_write_json(&p, &cfg);
    Ok(cfg)
}

pub fn get_dir_size_bytes(dir: &Path) -> u64 {
    if !dir.is_dir() {
        return 0;
    }
    let mut total = 0u64;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        if let Ok(rd) = fs::read_dir(&d) {
            for entry in rd.flatten() {
                let path = entry.path();
                if path.is_dir() {
                    stack.push(path);
                } else if let Ok(meta) = entry.metadata() {
                    total = total.saturating_add(meta.len());
                }
            }
        }
    }
    total
}

#[derive(Debug, Clone, Serialize)]
pub struct PruneResult {
    pub deleted: usize,
    pub freed_mb: f64,
    pub total_mb: f64,
}

pub fn prune_directory_lru(dirs: &[PathBuf], max_bytes: u64) -> PruneResult {
    let mut entries: Vec<(SystemTime, u64, PathBuf)> = Vec::new();
    let mut total_before = 0u64;

    for dir in dirs {
        if !dir.is_dir() {
            continue;
        }
        let mut stack = vec![dir.clone()];
        while let Some(d) = stack.pop() {
            if let Ok(rd) = fs::read_dir(&d) {
                for entry in rd.flatten() {
                    let path = entry.path();
                    if path.is_dir() {
                        stack.push(path);
                    } else if let Ok(meta) = entry.metadata() {
                        let sz = meta.len();
                        let mt = meta.modified().unwrap_or(SystemTime::UNIX_EPOCH);
                        total_before = total_before.saturating_add(sz);
                        entries.push((mt, sz, path));
                    }
                }
            }
        }
    }

    if total_before <= max_bytes {
        return PruneResult {
            deleted: 0,
            freed_mb: 0.0,
            total_mb: ((total_before as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
        };
    }

    entries.sort_by_key(|e| e.0);
    let mut deleted = 0usize;
    let mut freed = 0u64;
    let mut current = total_before;
    for (_mt, sz, path) in entries {
        if current <= max_bytes {
            break;
        }
        if fs::remove_file(&path).is_ok() {
            current = current.saturating_sub(sz);
            freed = freed.saturating_add(sz);
            deleted += 1;
        }
    }

    PruneResult {
        deleted,
        freed_mb: ((freed as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
        total_mb: ((current as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
    }
}
