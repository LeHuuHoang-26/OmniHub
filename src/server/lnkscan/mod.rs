//! Native Rust LnkScan module (/api/lnkscan/*):
//! - Video metadata & playable stream probe via `yt-dlp --dump-single-json` (YouTube, Facebook `/share/v`, TikTok, IG, X...)
//! - Readability + `<br>`-div article extractor with boilerplate stripping & automatic CDP headless fallback
//! - Smart image filtering (drops favicons/logos/sprites/icons), CDN deduplication, and live resize/format proxy
//! - HTTP Range video preview proxy (`kind=video` & `kind=video_hd`)
//! - 4-mode Visual Region Picker (`selected_block_ids`, `start..end`, `selectors`, `crop_box`, `polygon`)

pub mod cdp;

use crate::config::{atomic_write_json, get_dir_size_bytes};
use crate::paths::{default_downloads_subdir, find_deno, find_ytdlp, paths};
use crate::state::AppState;
use crate::win_sys::{open_in_explorer, CREATE_NO_WINDOW};
use axum::body::Body;
use axum::extract::{Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use cdp::VisualBlock;
use image::imageops::FilterType;
use image::{GenericImageView, ImageFormat};
use regex::Regex;
use scraper::{ElementRef, Html, Node, Selector};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::Cursor;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tokio::process::Command;
use tokio::sync::Semaphore;
use url::Url;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LnkScanConfig {
    pub download_dir: String,
    pub quality: String,
    pub image_quality: String,
    pub image_format: String,
    pub cookies_file: String,
    pub render_mode: String,
    pub md_download_assets: bool,
    pub slice_height: u32,
    pub viewport_width: u32,
    pub use_auth_profile: bool,
    pub auth_browser: String,
}

impl Default for LnkScanConfig {
    fn default() -> Self {
        Self {
            download_dir: default_downloads_subdir("LnkScan")
                .to_string_lossy()
                .to_string(),
            quality: "best".to_string(),
            image_quality: "original".to_string(),
            image_format: "original".to_string(),
            cookies_file: String::new(),
            render_mode: "reader".to_string(),
            md_download_assets: false,
            slice_height: 1650,
            viewport_width: 1080,
            use_auth_profile: true,
            auth_browser: "auto".to_string(),
        }
    }
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct LnkPhotoItem {
    pub index: usize,
    pub url: String,
    #[serde(skip_serializing)]
    pub thumb_source_url: String,
    pub alt: String,
    pub width: u32,
    pub height: u32,
    pub size_bytes: u64,
    pub preview_url: String,
    pub full_url: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct LnkArticleData {
    pub title: String,
    pub author: String,
    pub site_name: String,
    pub word_count: usize,
    pub char_count: usize,
    pub excerpt: String,
    pub markdown: String,
    pub next_chapter_url: String,
    pub is_article: bool,
    pub is_webnovel: bool,
    pub is_transcript: bool,
    pub region_applied: bool,
}

#[derive(Debug, Clone)]
pub struct ScannedEntry {
    pub token: String,
    pub url: String,
    pub host: String,
    pub source_kind: String,
    pub title: String,
    pub description: String,
    pub kind: String,
    pub thumb_url: String,
    pub photos: Vec<LnkPhotoItem>,
    pub videos: Vec<String>,
    pub direct_video_url: String,
    pub direct_video_hd_url: String,
    pub duration: Option<f64>,
    pub article: Option<LnkArticleData>,
    pub raw_html: String,
    pub visual_blocks: Vec<VisualBlock>,
    pub cookies: Vec<cdp::CdpCookie>,
    pub auth_headers: HashMap<String, String>,
    pub crop_box: Option<[f64; 4]>,
    pub has_fullres_resolver: bool,
    pub needs_login_hint: bool,
    pub deep_scanned: bool,
    pub used_auth_profile: bool,
    pub domain_rule_active: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct LnkTask {
    pub id: String,
    pub target: String,
    pub title: String,
    pub url: String,
    /// queued | running | completed | failed
    pub status: String,
    pub progress: f64,
    pub detail: String,
    pub output_path: String,
    pub output_paths: Vec<String>,
    pub error: String,
}

#[derive(Debug, Clone)]
struct PrefetchJobState {
    running: bool,
    total: usize,
    done: usize,
    failed: usize,
    cached_indices: HashSet<usize>,
    cancel_flag: Arc<AtomicBool>,
}

pub(crate) fn disk_cache_paths(cache_root: &Path, token: &str, idx: usize) -> (PathBuf, PathBuf) {
    let safe_tok: String = token
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .collect();
    let dir = cache_root.join(if safe_tok.is_empty() { "default" } else { &safe_tok });
    (
        dir.join(format!("{:05}.bin", idx)),
        dir.join(format!("{:05}.mime", idx)),
    )
}

pub(crate) fn disk_cache_exists(cache_root: &Path, token: &str, idx: usize) -> bool {
    let (bin_p, _) = disk_cache_paths(cache_root, token, idx);
    bin_p.is_file()
}

pub(crate) fn disk_cache_read(
    cache_root: &Path,
    token: &str,
    idx: usize,
) -> Option<(Vec<u8>, String)> {
    let (bin_p, mime_p) = disk_cache_paths(cache_root, token, idx);
    let bytes = fs::read(&bin_p).ok()?;
    if bytes.is_empty() {
        return None;
    }
    let mime = fs::read_to_string(&mime_p)
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "image/jpeg".to_string());
    Some((bytes, mime))
}

pub(crate) fn disk_cache_write(
    cache_root: &Path,
    token: &str,
    idx: usize,
    bytes: &[u8],
    mime: &str,
) -> std::io::Result<()> {
    let (bin_p, mime_p) = disk_cache_paths(cache_root, token, idx);
    if let Some(dir) = bin_p.parent() {
        fs::create_dir_all(dir)?;
    }
    let tmp_p = bin_p.with_extension(format!("tmp.{}", uuid::Uuid::new_v4().simple()));
    fs::write(&tmp_p, bytes)?;
    if bin_p.exists() {
        let _ = fs::remove_file(&bin_p);
    }
    fs::rename(&tmp_p, &bin_p)?;
    let _ = fs::write(&mime_p, mime.as_bytes());
    Ok(())
}

pub(crate) fn disk_cache_list_indices(cache_root: &Path, token: &str) -> Vec<usize> {
    let safe_tok: String = token
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .collect();
    if safe_tok.is_empty() {
        return Vec::new();
    }
    let dir = cache_root.join(safe_tok);
    let mut out = Vec::new();
    if let Ok(rd) = fs::read_dir(&dir) {
        for ent in rd.flatten() {
            let p = ent.path();
            if p.extension().and_then(|e| e.to_str()) == Some("bin") {
                if let Some(stem) = p.file_stem().and_then(|s| s.to_str()) {
                    if let Ok(idx) = stem.parse::<usize>() {
                        out.push(idx);
                    }
                }
            }
        }
    }
    out.sort_unstable();
    out
}

pub(crate) fn disk_cache_remove_token(cache_root: &Path, token: &str) {
    let safe_tok: String = token
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .collect();
    if !safe_tok.is_empty() {
        let dir = cache_root.join(safe_tok);
        if dir.is_dir() {
            let _ = fs::remove_dir_all(&dir);
        }
    }
}

pub struct LnkScanState {
    config_path: PathBuf,
    rules_path: PathBuf,
    disk_cache_dir: PathBuf,
    http: reqwest::Client,
    tokens: Mutex<HashMap<String, ScannedEntry>>,
    media_cache: Mutex<HashMap<String, (Vec<u8>, String)>>,
    page_shots: Mutex<HashMap<String, Vec<u8>>>,
    auth_children: Mutex<HashMap<String, std::process::Child>>,
    tasks: Arc<Mutex<Vec<LnkTask>>>,
    prefetch_jobs: Arc<Mutex<HashMap<String, PrefetchJobState>>>,
}

impl LnkScanState {
    pub fn new() -> Self {
        let p = paths();
        let disk_cache_dir = p.data_dir.join("lnkscan_cache");
        // Clean any leftover disk cache from previous app runs
        if disk_cache_dir.is_dir() {
            let _ = fs::remove_dir_all(&disk_cache_dir);
        }
        let http = reqwest::Client::builder()
            .user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
            .timeout(std::time::Duration::from_secs(30))
            .build()
            .unwrap_or_default();
        Self {
            config_path: p.data_dir.join("lnkscan_config.json"),
            rules_path: p.data_dir.join("lnkscan_domain_rules.json"),
            disk_cache_dir,
            http,
            tokens: Mutex::new(HashMap::new()),
            media_cache: Mutex::new(HashMap::new()),
            page_shots: Mutex::new(HashMap::new()),
            auth_children: Mutex::new(HashMap::new()),
            tasks: Arc::new(Mutex::new(Vec::new())),
            prefetch_jobs: Arc::new(Mutex::new(HashMap::new())),
        }
    }

    pub fn load_config(&self) -> LnkScanConfig {
        fs::read_to_string(&self.config_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    pub fn save_config(&self, cfg: &LnkScanConfig) -> LnkScanConfig {
        let _ = atomic_write_json(&self.config_path, cfg);
        cfg.clone()
    }

    pub fn clear_media_cache(&self) {
        self.media_cache.lock().unwrap().clear();
        self.page_shots.lock().unwrap().clear();
        {
            let mut pj = self.prefetch_jobs.lock().unwrap();
            for j in pj.values_mut() {
                j.cancel_flag.store(true, Ordering::Relaxed);
                j.running = false;
            }
            pj.clear();
        }
        if self.disk_cache_dir.is_dir() {
            let _ = fs::remove_dir_all(&self.disk_cache_dir);
        }
    }

    pub fn clear_token_cache(&self, token: &str) {
        if token.trim().is_empty() {
            self.clear_media_cache();
            return;
        }
        if let Some(j) = self.prefetch_jobs.lock().unwrap().remove(token) {
            j.cancel_flag.store(true, Ordering::Relaxed);
        }
        disk_cache_remove_token(&self.disk_cache_dir, token);
    }

    pub fn start_prefetch(&self, token: &str, photo_indices: Option<Vec<usize>>) -> Result<Value, String> {
        let entry = self
            .tokens
            .lock()
            .unwrap()
            .get(token)
            .cloned()
            .ok_or_else(|| "Phiên quét không tồn tại.".to_string())?;
        if entry.photos.is_empty() {
            return Err("Mục này không có ảnh để lấy sẵn.".to_string());
        }

        let target_photos: Vec<LnkPhotoItem> = if let Some(ref idxs) = photo_indices {
            if idxs.is_empty() {
                entry.photos.clone()
            } else {
                let set: HashSet<usize> = idxs.iter().copied().collect();
                entry
                    .photos
                    .iter()
                    .filter(|p| set.contains(&p.index))
                    .cloned()
                    .collect()
            }
        } else {
            entry.photos.clone()
        };

        let existing = disk_cache_list_indices(&self.disk_cache_dir, token);
        let existing_set: HashSet<usize> = existing.iter().copied().collect();
        let total = target_photos.len();
        let already_done = target_photos
            .iter()
            .filter(|p| existing_set.contains(&p.index))
            .count();

        // Cancel any previous running prefetch for the same token
        {
            let mut jobs = self.prefetch_jobs.lock().unwrap();
            if let Some(prev) = jobs.get(token) {
                prev.cancel_flag.store(true, Ordering::Relaxed);
            }
            if already_done >= total {
                jobs.insert(
                    token.to_string(),
                    PrefetchJobState {
                        running: false,
                        total,
                        done: already_done,
                        failed: 0,
                        cached_indices: existing_set.clone(),
                        cancel_flag: Arc::new(AtomicBool::new(false)),
                    },
                );
                return Ok(json!({
                    "ok": true,
                    "token": token,
                    "running": false,
                    "total": total,
                    "done": already_done,
                    "failed": 0,
                    "cached_indices": existing,
                }));
            }
            let cancel_flag = Arc::new(AtomicBool::new(false));
            jobs.insert(
                token.to_string(),
                PrefetchJobState {
                    running: true,
                    total,
                    done: already_done,
                    failed: 0,
                    cached_indices: existing_set.clone(),
                    cancel_flag: cancel_flag.clone(),
                },
            );

            let jobs_arc = self.prefetch_jobs.clone();
            let http = self.http.clone();
            let cache_root = self.disk_cache_dir.clone();
            let tok_s = token.to_string();
            let referer = entry.url.clone();
            let cookies = entry.cookies.clone();

            tokio::spawn(async move {
                let sem = Arc::new(Semaphore::new(5));
                let mut handles = Vec::new();
                for p in target_photos {
                    if existing_set.contains(&p.index) {
                        continue;
                    }
                    let permit = match sem.clone().acquire_owned().await {
                        Ok(pt) => pt,
                        Err(_) => break,
                    };
                    if cancel_flag.load(Ordering::Relaxed) {
                        drop(permit);
                        break;
                    }
                    let http_c = http.clone();
                    let cache_c = cache_root.clone();
                    let tok_c = tok_s.clone();
                    let ref_c = referer.clone();
                    let ck_c = cookies.clone();
                    let jobs_c = jobs_arc.clone();
                    let cancel_c = cancel_flag.clone();

                    handles.push(tokio::spawn(async move {
                        let _permit = permit;
                        if cancel_c.load(Ordering::Relaxed) {
                            return;
                        }
                        // Skip if already populated on-demand by Lightbox!
                        if disk_cache_exists(&cache_c, &tok_c, p.index) {
                            if let Ok(mut map) = jobs_c.lock() {
                                if let Some(st) = map.get_mut(&tok_c) {
                                    if st.cached_indices.insert(p.index) {
                                        st.done += 1;
                                    }
                                }
                            }
                            return;
                        }

                        let mut req = http_c.get(&p.url).header(header::REFERER, &ref_c);
                        if let Some(ck_hdr) = cdp::format_cookie_header(&ck_c, &p.url) {
                            req = req.header(header::COOKIE, ck_hdr);
                        }
                        let mut ok = false;
                        if let Ok(resp) = req.send().await {
                            if resp.status().is_success() {
                                let mime = resp
                                    .headers()
                                    .get(header::CONTENT_TYPE)
                                    .and_then(|v| v.to_str().ok())
                                    .unwrap_or("image/jpeg")
                                    .split(';')
                                    .next()
                                    .unwrap_or("image/jpeg")
                                    .to_string();
                                if let Ok(b) = resp.bytes().await {
                                    if !b.is_empty()
                                        && !cancel_c.load(Ordering::Relaxed)
                                        && disk_cache_write(&cache_c, &tok_c, p.index, &b, &mime)
                                            .is_ok()
                                    {
                                        ok = true;
                                    }
                                }
                            }
                        }
                        if let Ok(mut map) = jobs_c.lock() {
                            if let Some(st) = map.get_mut(&tok_c) {
                                if ok {
                                    if st.cached_indices.insert(p.index) {
                                        st.done += 1;
                                    }
                                } else if !cancel_c.load(Ordering::Relaxed) {
                                    st.failed += 1;
                                }
                            }
                        }
                    }));
                }
                for h in handles {
                    let _ = h.await;
                }
                if let Ok(mut map) = jobs_arc.lock() {
                    if let Some(st) = map.get_mut(&tok_s) {
                        st.running = false;
                    }
                }
            });
        }

        Ok(self.get_prefetch_status(token))
    }

    pub fn get_prefetch_status(&self, token: &str) -> Value {
        let mut disk_idxs = disk_cache_list_indices(&self.disk_cache_dir, token);
        let total_photos = self
            .tokens
            .lock()
            .unwrap()
            .get(token)
            .map(|e| e.photos.len())
            .unwrap_or(0);
        if let Some(st) = self.prefetch_jobs.lock().unwrap().get(token) {
            let mut merged: HashSet<usize> = disk_idxs.into_iter().collect();
            merged.extend(st.cached_indices.iter().copied());
            let mut sorted: Vec<usize> = merged.into_iter().collect();
            sorted.sort_unstable();
            return json!({
                "ok": true,
                "token": token,
                "running": st.running,
                "total": st.total.max(total_photos),
                "done": st.done.max(sorted.len()),
                "failed": st.failed,
                "cached_indices": sorted,
            });
        }
        disk_idxs.sort_unstable();
        json!({
            "ok": true,
            "token": token,
            "running": false,
            "total": total_photos,
            "done": disk_idxs.len(),
            "failed": 0,
            "cached_indices": disk_idxs,
        })
    }

    pub fn cancel_prefetch(&self, token: &str) -> Value {
        if let Some(st) = self.prefetch_jobs.lock().unwrap().get_mut(token) {
            st.cancel_flag.store(true, Ordering::Relaxed);
            st.running = false;
        }
        self.get_prefetch_status(token)
    }

    pub fn active_job_count(&self) -> usize {
        self.tasks
            .lock()
            .unwrap()
            .iter()
            .filter(|t| t.status == "running" || t.status == "queued")
            .count()
    }

    fn load_domain_rules(&self) -> HashMap<String, Value> {
        fs::read_to_string(&self.rules_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    fn is_auth_browser_open(&self, browser_id: &str) -> bool {
        let mut map = self.auth_children.lock().unwrap();
        if let Some(ch) = map.get_mut(browser_id) {
            match ch.try_wait() {
                Ok(None) => return true,
                _ => {
                    map.remove(browser_id);
                    return false;
                }
            }
        }
        false
    }

    pub async fn scan_text(
        &self,
        text: &str,
        deep_scan: bool,
        drill_down: bool,
        use_auth_profile: Option<bool>,
        max_images: usize,
    ) -> Result<Value, String> {
        let url_re = Regex::new(r"https?://[^\s<>]+").unwrap();
        let mut urls: Vec<String> = Vec::new();
        let mut seen = HashSet::new();
        for m in url_re.find_iter(text) {
            let u = m
                .as_str()
                .trim_end_matches(|c| matches!(c, ')' | ']' | ',' | '.'))
                .to_string();
            if seen.insert(u.clone()) {
                urls.push(u);
                if urls.len() >= 15 {
                    break;
                }
            }
        }
        if urls.is_empty() {
            return Err(
                "Không tìm thấy đường dẫn hợp lệ (bắt đầu bằng http:// hoặc https://).".to_string(),
            );
        }

        let cfg = self.load_config();
        let eff_auth = use_auth_profile.unwrap_or(cfg.use_auth_profile);
        let eff_browser = cfg.auth_browser.clone();

        let mut items = Vec::new();
        for url in urls {
            match self
                .scan_single_url(
                    &url,
                    deep_scan,
                    drill_down,
                    eff_auth,
                    &eff_browser,
                    &cfg.cookies_file,
                    max_images,
                )
                .await
            {
                Ok(item_json) => items.push(item_json),
                Err(err) => {
                    let host = Url::parse(&url)
                        .ok()
                        .and_then(|u| u.host_str().map(str::to_lowercase))
                        .unwrap_or_default();
                    items.push(json!({
                        "ok": false,
                        "token": "",
                        "url": url,
                        "host": host,
                        "source_kind": detect_source_kind(&host, &url),
                        "title": url,
                        "description": "",
                        "error": err,
                        "available_types": [],
                        "has_video": false,
                        "has_article": false,
                        "thumb_proxy_url": "",
                        "photo_proxy_urls": [],
                        "photo_thumb_proxy_urls": [],
                        "photo_names": [],
                        "photos": [],
                        "videos": [],
                    }));
                }
            }
        }
        Ok(json!({ "items": items, "count": items.len() }))
    }

    async fn probe_video_with_ytdlp(
        &self,
        raw_url: &str,
        cookies_file: &str,
    ) -> Result<YtdlpProbeInfo, String> {
        let ytdlp = match find_ytdlp() {
            Some(p) => p,
            None => ensure_ytdlp_downloaded(&self.http).await?,
        };
        let mut cmd = Command::new(ytdlp);
        cmd.args([
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--socket-timeout",
            "15",
        ]);
        if !cookies_file.trim().is_empty() && PathBuf::from(cookies_file.trim()).is_file() {
            cmd.args(["--cookies", cookies_file.trim()]);
        }
        cmd.arg(raw_url).creation_flags(CREATE_NO_WINDOW);
        if let Some(deno) = find_deno() {
            if let Some(d) = deno.parent() {
                let cp = std::env::var("PATH").unwrap_or_default();
                cmd.env("PATH", format!("{};{}", d.display(), cp));
            }
        }
        let out = tokio::time::timeout(std::time::Duration::from_secs(28), cmd.output())
            .await
            .map_err(|_| "yt-dlp hết thời gian phân tích video.".to_string())?
            .map_err(|e| format!("Không chạy được yt-dlp: {}", e))?;

        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
            return Err(if err.is_empty() {
                "yt-dlp không trích xuất được thông tin video.".to_string()
            } else {
                err.chars().take(240).collect()
            });
        }
        let v: Value = serde_json::from_slice(&out.stdout)
            .map_err(|e| format!("Dữ liệu yt-dlp không hợp lệ: {}", e))?;

        let title = v["title"]
            .as_str()
            .or_else(|| v["fulltitle"].as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        let description = v["description"]
            .as_str()
            .unwrap_or("")
            .trim()
            .chars()
            .take(500)
            .collect();
        let duration = v["duration"].as_f64();
        let mut thumb = v["thumbnail"].as_str().unwrap_or("").trim().to_string();
        if let Some(arr) = v["thumbnails"].as_array() {
            if let Some(best_t) = arr
                .iter()
                .filter_map(|t| {
                    let u = t["url"].as_str()?;
                    if is_junk_image_url(u) {
                        return None;
                    }
                    let area = t["width"].as_u64().unwrap_or(0) * t["height"].as_u64().unwrap_or(0);
                    Some((area, u.to_string()))
                })
                .max_by_key(|(a, _)| *a)
            {
                if best_t.0 > 0 || thumb.is_empty() {
                    thumb = best_t.1;
                }
            }
        }

        // Pick best progressive MP4 (with both video+audio) for SD preview (<=720p) and HD preview
        let mut sd_url = String::new();
        let mut sd_h = 0u64;
        let mut hd_url = String::new();
        let mut hd_h = 0u64;

        if let Some(fmts) = v["formats"].as_array() {
            for f in fmts {
                let Some(u) = f["url"].as_str() else { continue; };
                if !u.starts_with("http") {
                    continue;
                }
                let ext = f["ext"].as_str().unwrap_or("").to_lowercase();
                let proto = f["protocol"].as_str().unwrap_or("").to_lowercase();
                let vcodec = f["vcodec"].as_str().unwrap_or("unknown");
                let acodec = f["acodec"].as_str().unwrap_or("unknown");
                if vcodec == "none" || acodec == "none" {
                    continue;
                }
                if proto.contains("m3u8") || proto.contains("dash") {
                    continue;
                }
                if ext != "mp4" && ext != "webm" {
                    continue;
                }
                let h = f["height"].as_u64().unwrap_or(480);
                if h > hd_h {
                    hd_h = h;
                    hd_url = u.to_string();
                }
                if h <= 720 && h >= sd_h {
                    sd_h = h;
                    sd_url = u.to_string();
                }
            }
        }
        if sd_url.is_empty() {
            sd_url = hd_url.clone();
        }
        if sd_url.is_empty() {
            if let Some(direct) = v["url"].as_str() {
                if direct.starts_with("http") && !direct.contains(".m3u8") {
                    sd_url = direct.to_string();
                }
            }
        }
        if hd_url == sd_url {
            hd_url.clear();
        }

        Ok(YtdlpProbeInfo {
            title,
            description,
            duration,
            thumbnail: thumb,
            sd_url,
            hd_url,
        })
    }

    async fn scan_single_url(
        &self,
        raw_url: &str,
        deep_scan: bool,
        drill_down: bool,
        use_auth_profile: bool,
        preferred_browser: &str,
        cookies_file: &str,
        max_images: usize,
    ) -> Result<Value, String> {
        let parsed = Url::parse(raw_url).map_err(|e| format!("URL không hợp lệ: {}", e))?;
        let host = parsed.host_str().unwrap_or("").to_lowercase();
        let token = uuid::Uuid::new_v4().simple().to_string()[..12].to_string();
        let source_kind = detect_source_kind(&host, raw_url);
        let rules = self.load_domain_rules();
        let domain_rule = rules.get(&host).cloned();

        // 1. Video platforms when NOT explicitly running deep_scan (YouTube, Facebook /share/v /reel /videos, TikTok, IG, X...)
        if !deep_scan && is_video_platform_url(&host, raw_url) {
            if let Ok(info) = self.probe_video_with_ytdlp(raw_url, cookies_file).await {
                let thumb = info.thumbnail.clone();
                let photos = if !thumb.is_empty() && !is_junk_image_url(&thumb) {
                    vec![LnkPhotoItem {
                        index: 0,
                        url: thumb.clone(),
                        alt: info.title.clone(),
                        preview_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb",
                            token
                        ),
                        full_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx=0&size=full",
                            token
                        ),
                        ..Default::default()
                    }]
                } else {
                    Vec::new()
                };
                let title = if info.title.is_empty() {
                    raw_url.to_string()
                } else {
                    info.title
                };
                let entry = ScannedEntry {
                    token: token.clone(),
                    url: raw_url.to_string(),
                    host: host.clone(),
                    source_kind,
                    title,
                    description: info.description,
                    kind: "video".to_string(),
                    thumb_url: thumb,
                    photos,
                    videos: vec![raw_url.to_string()],
                    direct_video_url: info.sd_url,
                    direct_video_hd_url: info.hd_url,
                    duration: info.duration,
                    article: None,
                    raw_html: String::new(),
                    visual_blocks: Vec::new(),
                    cookies: Vec::new(),
                    auth_headers: HashMap::new(),
                    crop_box: None,
                    has_fullres_resolver: false,
                    needs_login_hint: false,
                    deep_scanned: false,
                    used_auth_profile: false,
                    domain_rule_active: false,
                };
                let res = serialize_scanned(&entry);
                self.tokens.lock().unwrap().insert(token, entry);
                return Ok(res);
            } else if source_kind == "YouTube" {
                // Fast oEmbed fallback if yt-dlp couldn't probe YouTube without cookies
                let mut title = raw_url.to_string();
                let mut thumb = String::new();
                let mut author = String::new();
                let oembed_url = format!(
                    "https://www.youtube.com/oembed?url={}&format=json",
                    urlencoding_simple(raw_url)
                );
                if let Ok(r) = self.http.get(&oembed_url).send().await {
                    if let Ok(v) = r.json::<Value>().await {
                        if let Some(t) = v["title"].as_str() {
                            title = t.to_string();
                        }
                        if let Some(th) = v["thumbnail_url"].as_str() {
                            thumb = th.to_string();
                        }
                        if let Some(a) = v["author_name"].as_str() {
                            author = a.to_string();
                        }
                    }
                }
                let photos = if !thumb.is_empty() {
                    vec![LnkPhotoItem {
                        index: 0,
                        url: thumb.clone(),
                        alt: title.clone(),
                        preview_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb",
                            token
                        ),
                        full_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx=0&size=full",
                            token
                        ),
                        ..Default::default()
                    }]
                } else {
                    Vec::new()
                };
                let entry = ScannedEntry {
                    token: token.clone(),
                    url: raw_url.to_string(),
                    host: host.clone(),
                    source_kind,
                    title,
                    description: if author.is_empty() {
                        "Video YouTube — hỗ trợ tải trực tiếp bằng yt-dlp".to_string()
                    } else {
                        format!("Kênh: {}", author)
                    },
                    kind: "video".to_string(),
                    thumb_url: thumb,
                    photos,
                    videos: vec![raw_url.to_string()],
                    direct_video_url: String::new(),
                    direct_video_hd_url: String::new(),
                    duration: None,
                    article: None,
                    raw_html: String::new(),
                    visual_blocks: Vec::new(),
                    cookies: Vec::new(),
                    auth_headers: HashMap::new(),
                    crop_box: None,
                    has_fullres_resolver: false,
                    needs_login_hint: false,
                    deep_scanned: false,
                    used_auth_profile: false,
                    domain_rule_active: false,
                };
                let res = serialize_scanned(&entry);
                self.tokens.lock().unwrap().insert(token, entry);
                return Ok(res);
            }
            // For Facebook / IG / TikTok when yt-dlp failed (e.g. login-gated), fall through to CDP deep scan!
        }

        // Unified basic scan: always resolve full-res images (`eff_drill = true`) and auto-run CDP on SPA / gallery / login hosts
        let eff_drill = true;
        let force_cdp = deep_scan || drill_down || is_js_heavy_or_blocked_host(&host);
        if force_cdp {
            match self
                .scan_via_cdp(
                    &token,
                    raw_url,
                    &parsed,
                    &host,
                    use_auth_profile,
                    preferred_browser,
                    cookies_file,
                    max_images,
                    eff_drill,
                    domain_rule.as_ref(),
                )
                .await
            {
                Ok(entry) => {
                    let res = serialize_scanned(&entry);
                    self.tokens.lock().unwrap().insert(token, entry);
                    return Ok(res);
                }
                Err(cdp_err) => {
                    if deep_scan || host.contains("pikpak") {
                        return Err(cdp_err);
                    }
                }
            }
        }

        // Standard fast HTTP scan
        let resp = self
            .http
            .get(raw_url)
            .header(header::ACCEPT_LANGUAGE, "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7")
            .send()
            .await
            .map_err(|e| format!("Không truy cập được trang: {}", e))?;
        let final_url = resp.url().clone();
        let final_host = final_url.host_str().unwrap_or(&host).to_lowercase();
        let ctype = resp
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_lowercase();

        // Direct image URL
        if ctype.starts_with("image/") {
            let fname = final_url
                .path()
                .rsplit('/')
                .next()
                .unwrap_or("Image")
                .to_string();
            let photo = LnkPhotoItem {
                index: 0,
                url: final_url.to_string(),
                alt: fname.clone(),
                preview_url: format!(
                    "/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb",
                    token
                ),
                full_url: format!(
                    "/api/lnkscan/media?token={}&kind=photo&idx=0&size=full",
                    token
                ),
                ..Default::default()
            };
            let entry = ScannedEntry {
                token: token.clone(),
                url: final_url.to_string(),
                host: final_host.clone(),
                source_kind: detect_source_kind(&final_host, final_url.as_str()),
                title: fname,
                description: "Ảnh trực tiếp".to_string(),
                kind: "image".to_string(),
                thumb_url: final_url.to_string(),
                photos: vec![photo],
                videos: Vec::new(),
                direct_video_url: String::new(),
                direct_video_hd_url: String::new(),
                duration: None,
                article: None,
                raw_html: String::new(),
                visual_blocks: Vec::new(),
                cookies: Vec::new(),
                auth_headers: HashMap::new(),
                crop_box: None,
                has_fullres_resolver: true,
                needs_login_hint: false,
                deep_scanned: false,
                used_auth_profile: false,
                domain_rule_active: false,
            };
            let res = serialize_scanned(&entry);
            self.tokens.lock().unwrap().insert(token, entry);
            return Ok(res);
        }

        // Direct video URL
        if ctype.starts_with("video/") {
            let fname = final_url
                .path()
                .rsplit('/')
                .next()
                .unwrap_or("Video")
                .to_string();
            let entry = ScannedEntry {
                token: token.clone(),
                url: final_url.to_string(),
                host: final_host.clone(),
                source_kind: detect_source_kind(&final_host, final_url.as_str()),
                title: fname,
                description: "Video trực tiếp".to_string(),
                kind: "video".to_string(),
                thumb_url: String::new(),
                photos: Vec::new(),
                videos: vec![final_url.to_string()],
                direct_video_url: final_url.to_string(),
                direct_video_hd_url: String::new(),
                duration: None,
                article: None,
                raw_html: String::new(),
                visual_blocks: Vec::new(),
                cookies: Vec::new(),
                auth_headers: HashMap::new(),
                crop_box: None,
                has_fullres_resolver: false,
                needs_login_hint: false,
                deep_scanned: false,
                used_auth_profile: false,
                domain_rule_active: false,
            };
            let res = serialize_scanned(&entry);
            self.tokens.lock().unwrap().insert(token, entry);
            return Ok(res);
        }

        let html_text = resp
            .text()
            .await
            .map_err(|e| format!("Không đọc được HTML: {}", e))?;

        let entry = extract_from_html(
            &token,
            &final_url,
            &final_host,
            &html_text,
            max_images,
            domain_rule.as_ref(),
        );

        // Auto CDP upgrade: runs automatically for blocked pages, SPA shells (Vue/React/Next/PikPak),
        // or pages with lazy-loaded/missing images — integrated into the single basic Scan button!
        let needs_js = is_blocked_or_empty_page(&entry, &html_text)
            || looks_like_spa_or_lazy_gallery(&entry, &html_text);
        if needs_js {
            if let Ok(cdp_entry) = self
                .scan_via_cdp(
                    &token,
                    raw_url,
                    &final_url,
                    &final_host,
                    use_auth_profile,
                    preferred_browser,
                    cookies_file,
                    max_images,
                    eff_drill,
                    domain_rule.as_ref(),
                )
                .await
            {
                let res = serialize_scanned(&cdp_entry);
                self.tokens.lock().unwrap().insert(token, cdp_entry);
                return Ok(res);
            }
        }

        let res = serialize_scanned(&entry);
        self.tokens.lock().unwrap().insert(token, entry);
        Ok(res)
    }

    async fn scan_via_cdp(
        &self,
        token: &str,
        raw_url: &str,
        parsed: &Url,
        host: &str,
        use_auth_profile: bool,
        preferred_browser: &str,
        cookies_file: &str,
        max_images: usize,
        drill_down: bool,
        domain_rule: Option<&Value>,
    ) -> Result<ScannedEntry, String> {
        let has_saved_prof = use_auth_profile
            && cdp::find_chromium_exe(Some(preferred_browser))
                .map(|(bid, _, _)| {
                    let dir = paths().data_dir.join(format!("lnkscan_profile_{}", bid));
                    dir.is_dir() && get_dir_size_bytes(&dir) > 4096
                })
                .unwrap_or(false);
        let deep = cdp::deep_scan_url(
            raw_url,
            use_auth_profile,
            Some(preferred_browser),
            max_images,
            false,
            drill_down,
        )
        .await?;
        let mut entry =
            extract_from_html(token, parsed, host, &deep.html, max_images, domain_rule);
        entry.deep_scanned = true;
        entry.used_auth_profile = has_saved_prof || deep.auth_detected;
        entry.cookies = deep.cookies;
        entry.auth_headers = deep.auth_headers;
        let fullres_resolved_count = deep.fullres_resolved_count;
        let has_thumb_only = deep.has_thumbnail_only_items;
        let auth_detected = deep.auth_detected;
        if !deep.title.trim().is_empty() && deep.title.trim().to_lowercase() != "error" {
            entry.title = deep.title;
        }

        // Priority A: Clean cloud-drive/SPA API images (PikPak share/files JSON!) ->
        // REPLACE noisy DOM UI/banner/avatar images completely!
        if !deep.api_images.is_empty() {
            let mut clean_photos = Vec::new();
            let mut seen_api_keys = HashSet::new();
            for ci in deep.api_images {
                if clean_photos.len() >= max_images {
                    break;
                }
                if is_junk_image_url(&ci.url) {
                    continue;
                }
                // Dedup by file_id first (critical for PikPak where all download URLs share `/download/?fid=...`!)
                let key = if !ci.file_id.is_empty() {
                    format!("fid:{}", ci.file_id)
                } else {
                    canonical_image_key(&ci.url)
                };
                if seen_api_keys.insert(key) {
                    let idx = clean_photos.len();
                    clean_photos.push(LnkPhotoItem {
                        index: idx,
                        url: ci.url,
                        thumb_source_url: ci.thumb_url,
                        alt: ci.alt,
                        width: ci.width,
                        height: ci.height,
                        size_bytes: ci.size_bytes,
                        preview_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=thumb",
                            token, idx
                        ),
                        full_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=full",
                            token, idx
                        ),
                    });
                }
            }
            if !clean_photos.is_empty() {
                entry.photos = clean_photos;
                entry.thumb_url = if !entry.photos[0].thumb_source_url.is_empty() {
                    entry.photos[0].thumb_source_url.clone()
                } else {
                    entry.photos[0].url.clone()
                };
            }
        } else {
            // Merge CDP-verified clean DOM images (with true naturalWidth/naturalHeight & deduplication)
            let mut seen_keys: HashSet<String> = entry
                .photos
                .iter()
                .map(|p| canonical_image_key(&p.url))
                .collect();
            for ci in deep.extra_images {
                if entry.photos.len() >= max_images {
                    break;
                }
                if is_junk_image_url(&ci.url) {
                    continue;
                }
                let key = canonical_image_key(&ci.url);
                if let Some(existing) = entry
                    .photos
                    .iter_mut()
                    .find(|p| canonical_image_key(&p.url) == key)
                {
                    if (ci.width as u64 * ci.height as u64)
                        >= (existing.width as u64 * existing.height as u64)
                    {
                        existing.url = ci.url;
                        existing.width = ci.width;
                        existing.height = ci.height;
                    }
                } else if seen_keys.insert(key) {
                    let idx = entry.photos.len();
                    entry.photos.push(LnkPhotoItem {
                        index: idx,
                        url: ci.url,
                        thumb_source_url: ci.thumb_url,
                        alt: ci.alt,
                        width: ci.width,
                        height: ci.height,
                        size_bytes: ci.size_bytes,
                        preview_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=thumb",
                            token, idx
                        ),
                        full_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=full",
                            token, idx
                        ),
                    });
                }
            }
        }

        // Merge captured CDP/API videos (PikPak videos, `<video>` DOM, direct `.mp4`/`.m3u8` network streams)
        if !deep.videos.is_empty() {
            for v in deep.videos {
                if !entry.videos.contains(&v.url) {
                    entry.videos.push(v.url.clone());
                }
                if entry.direct_video_url.is_empty() && !v.url.contains(".m3u8") {
                    entry.direct_video_url = v.url.clone();
                }
                if entry.direct_video_hd_url.is_empty() && !v.hd_url.is_empty() && !v.hd_url.contains(".m3u8") {
                    entry.direct_video_hd_url = v.hd_url.clone();
                }
                if entry.duration.is_none() && v.duration.is_some() {
                    entry.duration = v.duration;
                }
                if (entry.thumb_url.is_empty() || is_junk_image_url(&entry.thumb_url))
                    && !v.thumbnail.is_empty()
                {
                    entry.thumb_url = v.thumbnail.clone();
                }
            }
            if entry.kind != "video" && !entry.videos.is_empty() {
                entry.kind = "video".to_string();
            }
        }

        // If this is a video platform (YouTube/FB/TikTok/IG/X) and CDP didn't yield direct playable video yet,
        // run yt-dlp using a temp Netscape cookies.txt exported from the logged-in CDP session!
        if is_video_platform_url(host, raw_url) && entry.direct_video_url.is_empty() {
            let mut temp_ck: Option<PathBuf> = None;
            let eff_ck = if !cookies_file.trim().is_empty() && PathBuf::from(cookies_file.trim()).is_file() {
                cookies_file.to_string()
            } else if !entry.cookies.is_empty() {
                let p = std::env::temp_dir().join(format!("omnihub_ck_{}.txt", token));
                if cdp::write_netscape_cookies(&entry.cookies, &p).is_ok() {
                    temp_ck = Some(p.clone());
                    p.to_string_lossy().to_string()
                } else {
                    String::new()
                }
            } else {
                String::new()
            };
            if let Ok(info) = self.probe_video_with_ytdlp(raw_url, &eff_ck).await {
                if !info.title.is_empty() {
                    entry.title = info.title;
                }
                if !info.description.is_empty() {
                    entry.description = info.description;
                }
                if entry.duration.is_none() {
                    entry.duration = info.duration;
                }
                if !info.sd_url.is_empty() {
                    entry.direct_video_url = info.sd_url;
                }
                if !info.hd_url.is_empty() {
                    entry.direct_video_hd_url = info.hd_url;
                }
                if !info.thumbnail.is_empty() && !is_junk_image_url(&info.thumbnail) {
                    entry.thumb_url = info.thumbnail;
                }
                if !entry.videos.iter().any(|x| x == raw_url) {
                    entry.videos.push(raw_url.to_string());
                }
                entry.kind = "video".to_string();
            }
            if let Some(p) = temp_ck {
                let _ = fs::remove_file(p);
            }
        }

        if entry.thumb_url.is_empty() || is_junk_image_url(&entry.thumb_url) {
            entry.thumb_url = entry
                .photos
                .first()
                .map(|p| p.url.clone())
                .unwrap_or_default();
        }
        entry.has_fullres_resolver = fullres_resolved_count > 0
            || (!has_thumb_only
                && !entry.photos.is_empty()
                && entry.photos.iter().any(|p| p.width >= 1000 || p.height >= 1000 || p.size_bytes >= 1_000_000));
        entry.needs_login_hint = compute_needs_login_hint(
            host,
            raw_url,
            &entry.photos,
            auth_detected || fullres_resolved_count > 0,
            has_thumb_only,
        );
        Ok(entry)
    }

    pub async fn fetch_media(
        &self,
        token: &str,
        kind: &str,
        idx: usize,
        size: &str,
        quality: &str,
        fmt: &str,
        req_headers: &HeaderMap,
    ) -> Response {
        if kind == "page" {
            if let Some(png) = self.page_shots.lock().unwrap().get(token).cloned() {
                return (
                    [
                        (header::CONTENT_TYPE, "image/png".to_string()),
                        (header::CACHE_CONTROL, "no-store".to_string()),
                    ],
                    png,
                )
                    .into_response();
            }
            return StatusCode::NOT_FOUND.into_response();
        }

        let target_info = {
            let map = self.tokens.lock().unwrap();
            map.get(token).and_then(|entry| {
                let url = if kind == "thumb" {
                    if !entry.thumb_url.is_empty() {
                        entry.thumb_url.clone()
                    } else {
                        entry.photos.first()?.url.clone()
                    }
                } else if kind == "video_hd" {
                    if !entry.direct_video_hd_url.is_empty() {
                        entry.direct_video_hd_url.clone()
                    } else if !entry.direct_video_url.is_empty() {
                        entry.direct_video_url.clone()
                    } else {
                        return None;
                    }
                } else if kind == "video" {
                    if !entry.direct_video_url.is_empty() {
                        entry.direct_video_url.clone()
                    } else if !entry.direct_video_hd_url.is_empty() {
                        entry.direct_video_hd_url.clone()
                    } else {
                        return None;
                    }
                } else {
                    let photo = entry.photos.get(idx)?;
                    if size == "thumb" && !photo.thumb_source_url.is_empty() {
                        photo.thumb_source_url.clone()
                    } else {
                        photo.url.clone()
                    }
                };
                Some((url, entry.url.clone(), entry.cookies.clone()))
            })
        };

        let Some((target_url, referer, cookies)) = target_info else {
            return (
                StatusCode::NOT_FOUND,
                Json(json!({ "detail": "Không tìm thấy media xem trước." })),
            )
                .into_response();
        };

        // Streaming HTTP Range proxy for direct video preview (SD/HD) with session cookies
        if kind == "video" || kind == "video_hd" {
            let mut req = self.http.get(&target_url).header(header::REFERER, &referer);
            if let Some(ck_hdr) = cdp::format_cookie_header(&cookies, &target_url) {
                req = req.header(header::COOKIE, ck_hdr);
            }
            if let Some(range) = req_headers.get(header::RANGE) {
                req = req.header(header::RANGE, range);
            }
            let Ok(resp) = req.send().await else {
                return StatusCode::BAD_GATEWAY.into_response();
            };
            let st_code = resp.status();
            let mime = resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("video/mp4")
                .to_string();
            let cl = resp
                .headers()
                .get(header::CONTENT_LENGTH)
                .and_then(|v| v.to_str().ok())
                .map(str::to_string);
            let cr = resp
                .headers()
                .get(header::CONTENT_RANGE)
                .and_then(|v| v.to_str().ok())
                .map(str::to_string);

            let mut builder = Response::builder()
                .status(st_code)
                .header(header::CONTENT_TYPE, mime)
                .header(header::ACCEPT_RANGES, "bytes");
            if let Some(v) = cl {
                builder = builder.header(header::CONTENT_LENGTH, v);
            }
            if let Some(v) = cr {
                builder = builder.header(header::CONTENT_RANGE, v);
            }
            return builder
                .body(Body::from_stream(resp.bytes_stream()))
                .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
        }

        let is_full_photo = kind == "photo" && size != "thumb";
        let is_original_passthrough = quality == "original" && fmt == "original";

        // 1. For full-resolution photos: read from DISK cache first (zero RAM bloat, instant SSD hit!)
        if is_full_photo {
            if let Some((disk_bytes, disk_mime)) = disk_cache_read(&self.disk_cache_dir, token, idx)
            {
                if is_original_passthrough {
                    return (
                        [
                            (header::CONTENT_TYPE, disk_mime),
                            (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
                        ],
                        disk_bytes,
                    )
                        .into_response();
                }
                let size_s = size.to_string();
                let quality_s = quality.to_string();
                let fmt_s = fmt.to_string();
                if let Ok((out_bytes, out_mime)) = tokio::task::spawn_blocking(move || {
                    transform_image_bytes(disk_bytes, disk_mime, &size_s, &quality_s, &fmt_s)
                })
                .await
                {
                    return (
                        [
                            (header::CONTENT_TYPE, out_mime),
                            (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
                        ],
                        out_bytes,
                    )
                        .into_response();
                }
            }
        }

        // 2. For lightweight thumbs/transformed previews: check small RAM cache
        let cache_key = format!("{}|{}|{}|{}", target_url, size, quality, fmt);
        if !is_full_photo {
            if let Some((bytes, mime)) = self.media_cache.lock().unwrap().get(&cache_key).cloned() {
                return (
                    [
                        (header::CONTENT_TYPE, mime),
                        (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
                    ],
                    bytes,
                )
                    .into_response();
            }
        }

        // 3. Network fetch (with Referer + session Cookies)
        let (raw_bytes, raw_mime) = {
            let mut img_req = self.http.get(&target_url).header(header::REFERER, &referer);
            if let Some(ck_hdr) = cdp::format_cookie_header(&cookies, &target_url) {
                img_req = img_req.header(header::COOKIE, ck_hdr);
            }
            let Ok(resp) = img_req.send().await else {
                return StatusCode::NOT_FOUND.into_response();
            };
            if !resp.status().is_success() {
                return StatusCode::NOT_FOUND.into_response();
            }
            let mime = resp
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("image/jpeg")
                .split(';')
                .next()
                .unwrap_or("image/jpeg")
                .to_string();
            let Ok(b) = resp.bytes().await else {
                return StatusCode::NOT_FOUND.into_response();
            };
            let bytes = b.to_vec();
            if is_full_photo {
                // Persist full-res photo to disk cache so Lightbox & Export reuse it without RAM growth!
                let _ = disk_cache_write(&self.disk_cache_dir, token, idx, &bytes, &mime);
                if let Ok(mut map) = self.prefetch_jobs.lock() {
                    if let Some(st) = map.get_mut(token) {
                        if st.cached_indices.insert(idx) {
                            st.done += 1;
                        }
                    }
                }
            }
            (bytes, mime)
        };

        if is_full_photo && is_original_passthrough {
            return (
                [
                    (header::CONTENT_TYPE, raw_mime),
                    (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
                ],
                raw_bytes,
            )
                .into_response();
        }

        let size_s = size.to_string();
        let quality_s = quality.to_string();
        let fmt_s = fmt.to_string();
        let Ok((out_bytes, out_mime)) = tokio::task::spawn_blocking(move || {
            transform_image_bytes(raw_bytes, raw_mime, &size_s, &quality_s, &fmt_s)
        })
        .await
        else {
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        };

        if !is_full_photo {
            let mut mc = self.media_cache.lock().unwrap();
            if mc.len() > 140 {
                mc.clear();
            }
            mc.insert(cache_key, (out_bytes.clone(), out_mime.clone()));
        }
        (
            [
                (header::CONTENT_TYPE, out_mime),
                (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
            ],
            out_bytes,
        )
            .into_response()
    }

    pub fn enqueue_export(
        &self,
        token: &str,
        url: &str,
        target: &str,
        formats: Vec<String>,
        quality: Option<String>,
        image_quality: Option<String>,
        image_format: Option<String>,
        chapter_count: usize,
        photo_indices: Option<Vec<usize>>,
    ) -> Result<Value, String> {
        let cfg = self.load_config();
        let entry = if !token.is_empty() {
            self.tokens.lock().unwrap().get(token).cloned()
        } else {
            None
        };
        let eff_url = entry
            .as_ref()
            .map(|e| e.url.clone())
            .unwrap_or_else(|| url.to_string());
        if eff_url.is_empty() {
            return Err("Thiếu token hoặc URL để xuất.".to_string());
        }
        let title = entry
            .as_ref()
            .map(|e| e.title.clone())
            .unwrap_or_else(|| "LnkScan Export".to_string());
        let task_id = uuid::Uuid::new_v4().simple().to_string()[..10].to_string();
        let task = LnkTask {
            id: task_id.clone(),
            target: target.to_string(),
            title: title.clone(),
            url: eff_url.clone(),
            status: "queued".to_string(),
            progress: 0.0,
            detail: "Đang chờ...".to_string(),
            output_path: String::new(),
            output_paths: Vec::new(),
            error: String::new(),
        };
        self.tasks.lock().unwrap().insert(0, task.clone());

        let tasks_arc = self.tasks.clone();
        let http = self.http.clone();
        let disk_cache_dir = self.disk_cache_dir.clone();
        let token_s = token.to_string();
        let vid_q = quality.unwrap_or(cfg.quality.clone());
        let img_q = image_quality.unwrap_or(cfg.image_quality.clone());
        let img_f = image_format.unwrap_or(cfg.image_format.clone());
        let cookies_file = cfg.cookies_file.clone();
        let out_dir = PathBuf::from(&cfg.download_dir);
        let slice_h = cfg.slice_height.clamp(900, 3000);
        let use_auth = cfg.use_auth_profile;
        let auth_browser = cfg.auth_browser.clone();
        let target_s = target.to_string();
        let tid = task_id.clone();

        tokio::spawn(async move {
            let _ = fs::create_dir_all(&out_dir);
            set_task_status(
                &tasks_arc,
                &tid,
                "running",
                10.0,
                "Đang chuẩn bị...",
                None,
                None,
            );

            let safe_title: String = title
                .chars()
                .map(|c| {
                    if c.is_alphanumeric() || c == ' ' || c == '-' || c == '_' {
                        c
                    } else {
                        '_'
                    }
                })
                .take(64)
                .collect::<String>()
                .trim()
                .to_string();
            let base_name = if safe_title.is_empty() {
                "lnkscan_item".to_string()
            } else {
                safe_title
            };

            let result: Result<(Vec<String>, String), String> = match target_s.as_str() {
                "article" => {
                    let mut saved = Vec::new();
                    let want_md = formats.is_empty() || formats.iter().any(|f| f == "md");
                    let want_long = formats.iter().any(|f| f == "long_image");
                    let want_slices = formats.iter().any(|f| f == "slices");

                    if let Some(art) = entry.as_ref().and_then(|e| e.article.as_ref()) {
                        if want_md {
                            let mut full_md = art.markdown.clone();
                            let max_ch = chapter_count.clamp(1, 30);
                            if max_ch > 1 && !art.next_chapter_url.is_empty() {
                                let mut next_u = art.next_chapter_url.clone();
                                let mut visited = HashSet::new();
                                visited.insert(eff_url.clone());
                                for ch_i in 2..=max_ch {
                                    if next_u.is_empty() || !visited.insert(next_u.clone()) {
                                        break;
                                    }
                                    if let Ok(r) = http.get(&next_u).send().await {
                                        if r.status().is_success() {
                                            let fu = r.url().clone();
                                            let h = fu.host_str().unwrap_or("").to_lowercase();
                                            if let Ok(ht) = r.text().await {
                                                let ch_entry = extract_from_html(
                                                    "ch", &fu, &h, &ht, 100, None,
                                                );
                                                if let Some(ca) = ch_entry.article {
                                                    full_md.push_str("\n\n---\n\n");
                                                    full_md.push_str(&ca.markdown);
                                                    next_u = ca.next_chapter_url;
                                                    set_task_status(
                                                        &tasks_arc,
                                                        &tid,
                                                        "running",
                                                        10.0 + 70.0 * (ch_i as f64 / max_ch as f64),
                                                        &format!(
                                                            "Đang gộp chương {}/{}",
                                                            ch_i, max_ch
                                                        ),
                                                        None,
                                                        None,
                                                    );
                                                    continue;
                                                }
                                            }
                                        }
                                    }
                                    break;
                                }
                            }
                            let md_path = out_dir.join(format!("{}.md", base_name));
                            if fs::write(&md_path, &full_md).is_ok() {
                                saved.push(md_path.to_string_lossy().to_string());
                            }
                        }

                        if want_long || want_slices {
                            set_task_status(
                                &tasks_arc,
                                &tid,
                                "running",
                                75.0,
                                "Đang chụp ảnh trang bài viết...",
                                None,
                                None,
                            );
                            if let Ok(deep) = cdp::deep_scan_url(
                                &eff_url,
                                use_auth,
                                Some(&auth_browser),
                                20,
                                true,
                                false,
                            )
                            .await
                            {
                                if let Some(png) = deep.screenshot_png {
                                    // Crop screenshot PNG to user's selected region if crop_box was applied
                                    let cropped_img = image::load_from_memory(&png).ok().map(|im| {
                                        if let Some(cb) = entry.as_ref().and_then(|e| e.crop_box) {
                                            crop_image_by_norm_box(&im, cb)
                                        } else {
                                            im
                                        }
                                    });
                                    if want_long {
                                        let p = out_dir.join(format!("{}_full.png", base_name));
                                        let ok = if let Some(ref im) = cropped_img {
                                            im.save(&p).is_ok()
                                        } else {
                                            fs::write(&p, &png).is_ok()
                                        };
                                        if ok {
                                            saved.push(p.to_string_lossy().to_string());
                                        }
                                    }
                                    if want_slices {
                                        if let Some(im) = cropped_img {
                                            let (w, h) = im.dimensions();
                                            let slice_dir =
                                                out_dir.join(format!("{}_slices", base_name));
                                            let _ = fs::create_dir_all(&slice_dir);
                                            let mut y = 0u32;
                                            let mut idx = 1usize;
                                            while y < h {
                                                let ch = slice_h.min(h - y);
                                                let sub = im.crop_imm(0, y, w, ch);
                                                let sp = slice_dir.join(format!("{:03}.png", idx));
                                                if sub.save(&sp).is_ok() {
                                                    saved.push(sp.to_string_lossy().to_string());
                                                }
                                                y += ch;
                                                idx += 1;
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        if saved.is_empty() {
                            Err("Không xuất được tệp nào.".to_string())
                        } else {
                            let summary = format!("Đã lưu {} tệp bài viết", saved.len());
                            Ok((saved, summary))
                        }
                    } else {
                        Err("Không có nội dung bài viết để xuất.".to_string())
                    }
                }
                "images" => {
                    let photos = entry.as_ref().map(|e| e.photos.clone()).unwrap_or_default();
                    let referer = entry.as_ref().map(|e| e.url.clone()).unwrap_or_default();
                    let entry_cookies = entry.as_ref().map(|e| e.cookies.clone()).unwrap_or_default();
                    let chosen: Vec<LnkPhotoItem> = if let Some(ref idxs) = photo_indices {
                        let set: HashSet<usize> = idxs.iter().copied().collect();
                        photos
                            .into_iter()
                            .filter(|p| set.contains(&p.index))
                            .collect()
                    } else {
                        photos
                    };
                    if chosen.is_empty() {
                        Err("Không có ảnh nào để tải.".to_string())
                    } else {
                        let img_dir = out_dir.join(&base_name);
                        let _ = fs::create_dir_all(&img_dir);
                        let mut saved = Vec::new();
                        let mut cache_hits = 0usize;
                        let total = chosen.len();
                        for (i, p) in chosen.iter().enumerate() {
                            // Zero-redownload optimization: reuse full-res bytes from disk prefetch cache when available!
                            let fetched: Option<(Vec<u8>, String)> =
                                if let Some(hit) = disk_cache_read(&disk_cache_dir, &token_s, p.index) {
                                    cache_hits += 1;
                                    Some(hit)
                                } else {
                                    let mut req = http.get(&p.url);
                                    if !referer.is_empty() {
                                        req = req.header(header::REFERER, &referer);
                                    }
                                    if let Some(ck_hdr) = cdp::format_cookie_header(&entry_cookies, &p.url) {
                                        req = req.header(header::COOKIE, ck_hdr);
                                    }
                                    match req.send().await {
                                        Ok(resp) if resp.status().is_success() => {
                                            let mime = resp
                                                .headers()
                                                .get(header::CONTENT_TYPE)
                                                .and_then(|v| v.to_str().ok())
                                                .unwrap_or("image/jpeg")
                                                .split(';')
                                                .next()
                                                .unwrap_or("image/jpeg")
                                                .to_string();
                                            resp.bytes().await.ok().map(|b| (b.to_vec(), mime))
                                        }
                                        _ => None,
                                    }
                                };

                            if let Some((raw_vec, mime)) = fetched {
                                let (bytes, out_mime) = if img_q == "original" && img_f == "original" {
                                    (raw_vec, mime)
                                } else {
                                    let q_c = img_q.clone();
                                    let f_c = img_f.clone();
                                    match tokio::task::spawn_blocking(move || {
                                        transform_image_bytes(raw_vec, mime, "full", &q_c, &f_c)
                                    })
                                    .await
                                    {
                                        Ok(pair) => pair,
                                        Err(_) => continue,
                                    }
                                };
                                let ext = match out_mime.as_str() {
                                    "image/png" => "png",
                                    "image/webp" => "webp",
                                    "image/gif" => "gif",
                                    _ => "jpg",
                                };
                                let fpath = img_dir.join(format!("{:03}.{}", i + 1, ext));
                                if fs::write(&fpath, &bytes).is_ok() {
                                    saved.push(fpath.to_string_lossy().to_string());
                                }
                            }
                            set_task_status(
                                &tasks_arc,
                                &tid,
                                "running",
                                10.0 + 85.0 * ((i + 1) as f64 / total as f64),
                                &format!("Đang lưu ảnh {}/{}", i + 1, total),
                                None,
                                None,
                            );
                        }
                        if saved.is_empty() {
                            Err("Không tải được ảnh nào (máy chủ từ chối hoặc ảnh lỗi).".to_string())
                        } else {
                            let summary = if cache_hits > 0 {
                                format!("Đã lưu {}/{} ảnh ({} từ lấy sẵn)", saved.len(), total, cache_hits)
                            } else {
                                format!("Đã lưu {}/{} ảnh", saved.len(), total)
                            };
                            Ok((vec![img_dir.to_string_lossy().to_string()], summary))
                        }
                    }
                }
                "video" => {
                    let entry_cookies = entry.as_ref().map(|e| e.cookies.clone()).unwrap_or_default();
                    let direct_dl = entry
                        .as_ref()
                        .map(|e| {
                            if !e.direct_video_hd_url.is_empty() {
                                e.direct_video_hd_url.clone()
                            } else {
                                e.direct_video_url.clone()
                            }
                        })
                        .unwrap_or_default();
                    let is_cloud_direct = entry
                        .as_ref()
                        .map(|e| !is_video_platform_url(&e.host, &e.url) && !direct_dl.is_empty() && !direct_dl.contains(".m3u8"))
                        .unwrap_or(false);

                    if is_cloud_direct {
                        // Direct authenticated download for PikPak / Google Drive / direct MP4 streams
                        set_task_status(
                            &tasks_arc,
                            &tid,
                            "running",
                            25.0,
                            "Đang tải video trực tiếp (có phiên đăng nhập)...",
                            None,
                            None,
                        );
                        let mut req = http.get(&direct_dl).header(header::REFERER, &eff_url);
                        if let Some(ck_hdr) = cdp::format_cookie_header(&entry_cookies, &direct_dl) {
                            req = req.header(header::COOKIE, ck_hdr);
                        }
                        match req.send().await {
                            Ok(resp) if resp.status().is_success() => {
                                let vpath = out_dir.join(format!("{}.mp4", base_name));
                                match resp.bytes().await {
                                    Ok(b) if !b.is_empty() => {
                                        if fs::write(&vpath, &b).is_ok() {
                                            Ok((
                                                vec![vpath.to_string_lossy().to_string()],
                                                format!("Tải video hoàn tất ({:.1} MB)", b.len() as f64 / (1024.0 * 1024.0)),
                                            ))
                                        } else {
                                            Err("Không ghi được file video xuống đĩa.".to_string())
                                        }
                                    }
                                    _ => Err("Luồng video trống hoặc bị ngắt.".to_string()),
                                }
                            }
                            Ok(r) => Err(format!("Máy chủ từ chối tải video (HTTP {}).", r.status())),
                            Err(e) => Err(format!("Lỗi tải video trực tiếp: {}", e)),
                        }
                    } else {
                    let ytdlp_path = match find_ytdlp() {
                        Some(p) => Ok(p),
                        None => {
                            set_task_status(
                                &tasks_arc,
                                &tid,
                                "running",
                                15.0,
                                "Đang tải yt-dlp.exe...",
                                None,
                                None,
                            );
                            ensure_ytdlp_downloaded(&http).await
                        }
                    };
                    match ytdlp_path {
                        Ok(ytdlp) => {
                            set_task_status(
                                &tasks_arc,
                                &tid,
                                "running",
                                35.0,
                                "Đang tải video bằng yt-dlp...",
                                None,
                                None,
                            );
                            let mut temp_ck: Option<PathBuf> = None;
                            let mut cmd = Command::new(ytdlp);
                            cmd.args([
                                "--no-playlist",
                                "-o",
                                &out_dir.join("%(title).80s.%(ext)s").to_string_lossy(),
                            ]);
                            match vid_q.as_str() {
                                "1080p" => {
                                    cmd.args([
                                        "-f",
                                        "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
                                    ]);
                                }
                                "720p" => {
                                    cmd.args([
                                        "-f",
                                        "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
                                    ]);
                                }
                                "audio" => {
                                    cmd.args(["-x", "--audio-format", "mp3"]);
                                }
                                _ => {
                                    cmd.args(["-f", "bestvideo+bestaudio/best"]);
                                }
                            }
                            if !cookies_file.trim().is_empty()
                                && PathBuf::from(&cookies_file).is_file()
                            {
                                cmd.args(["--cookies", cookies_file.trim()]);
                            } else if !entry_cookies.is_empty() {
                                let ck_tmp = std::env::temp_dir().join(format!("omnihub_dlck_{}.txt", tid));
                                if cdp::write_netscape_cookies(&entry_cookies, &ck_tmp).is_ok() {
                                    cmd.args(["--cookies", &ck_tmp.to_string_lossy()]);
                                    temp_ck = Some(ck_tmp);
                                }
                            }
                            cmd.arg(&eff_url).creation_flags(CREATE_NO_WINDOW);
                            if let Some(deno) = find_deno() {
                                if let Some(d) = deno.parent() {
                                    let cp = std::env::var("PATH").unwrap_or_default();
                                    cmd.env("PATH", format!("{};{}", d.display(), cp));
                                }
                            }
                            let out_res = match cmd.output().await {
                                Ok(o) if o.status.success() => Ok((
                                    vec![out_dir.to_string_lossy().to_string()],
                                    "Tải video hoàn tất".to_string(),
                                )),
                                Ok(o) => {
                                    let err_txt =
                                        String::from_utf8_lossy(&o.stderr).trim().to_string();
                                    Err(if err_txt.is_empty() {
                                        "yt-dlp tải video thất bại.".to_string()
                                    } else {
                                        err_txt.chars().take(240).collect()
                                    })
                                }
                                Err(e) => Err(format!("Không chạy được yt-dlp: {}", e)),
                            };
                            if let Some(p) = temp_ck {
                                let _ = fs::remove_file(p);
                            }
                            out_res
                        }
                        Err(e) => Err(e),
                    }
                    }
                }
                _ => Err("Loại xuất không hỗ trợ.".to_string()),
            };

            match result {
                Ok((paths_out, detail)) => set_task_status(
                    &tasks_arc,
                    &tid,
                    "completed",
                    100.0,
                    &detail,
                    Some(paths_out),
                    None,
                ),
                Err(err) => {
                    set_task_status(&tasks_arc, &tid, "failed", 0.0, &err, None, Some(err.clone()))
                }
            }
        });

        Ok(json!({ "ok": true, "task": task }))
    }
}

struct YtdlpProbeInfo {
    title: String,
    description: String,
    duration: Option<f64>,
    thumbnail: String,
    sd_url: String,
    hd_url: String,
}

fn set_task_status(
    tasks: &Arc<Mutex<Vec<LnkTask>>>,
    id: &str,
    status: &str,
    progress: f64,
    detail: &str,
    outputs: Option<Vec<String>>,
    err: Option<String>,
) {
    if let Ok(mut list) = tasks.lock() {
        if let Some(t) = list.iter_mut().find(|x| x.id == id) {
            t.status = status.to_string();
            t.progress = progress;
            t.detail = detail.to_string();
            if let Some(o) = outputs {
                t.output_path = o.first().cloned().unwrap_or_default();
                t.output_paths = o;
            }
            if let Some(e) = err {
                t.error = e;
            }
        }
    }
}

pub fn is_video_platform_url(host: &str, url: &str) -> bool {
    let h = host.to_lowercase();
    let u = url.to_lowercase();
    if h.contains("youtube.com")
        || h.contains("youtu.be")
        || h.contains("tiktok.com")
        || h.contains("fb.watch")
        || h.contains("vimeo.com")
        || h.contains("bilibili.com")
        || h.contains("dailymotion.com")
        || h.contains("douyin.com")
    {
        return true;
    }
    if (h.contains("facebook.com") || h.contains("fb.com"))
        && (u.contains("/share/v/")
            || u.contains("/share/r/")
            || u.contains("/videos/")
            || u.contains("/reel")
            || u.contains("/watch"))
    {
        return true;
    }
    if h.contains("instagram.com") && (u.contains("/reel/") || u.contains("/tv/")) {
        return true;
    }
    if (h.contains("x.com") || h.contains("twitter.com")) && u.contains("/status/") {
        return true;
    }
    false
}

fn is_js_heavy_or_blocked_host(host: &str) -> bool {
    let h = host.to_lowercase();
    [
        "pikpak",
        "facebook.com",
        "instagram.com",
        "pixiv.net",
        "pinterest.com",
        "drive.google.com",
        "photos.google.com",
        "x.com",
        "twitter.com",
        "kemono.",
        "artstation.com",
        "deviantart.com",
        "weibo.com",
        "threads.net",
    ]
    .iter()
    .any(|dom| h.contains(dom))
}

fn is_login_gated_image_host(host: &str) -> bool {
    let h = host.to_lowercase();
    [
        "pikpak",
        "facebook.com",
        "instagram.com",
        "pixiv.net",
        "drive.google.com",
        "photos.google.com",
        "x.com",
        "twitter.com",
        "pinterest.com",
        "patreon.com",
        "fanbox.cc",
    ]
    .iter()
    .any(|dom| h.contains(dom))
}

pub(crate) fn compute_needs_login_hint(
    host: &str,
    url: &str,
    photos: &[LnkPhotoItem],
    auth_detected: bool,
    has_thumbnail_only: bool,
) -> bool {
    // 1. API returned only thumbnails (e.g. PikPak `share/detail` without resolved `web_content_link`)
    if has_thumbnail_only {
        return true;
    }
    if auth_detected {
        return false;
    }
    // 2. Known login-gated site without detected session token/cookie
    if is_login_gated_image_host(host) || url.to_lowercase().contains("/pikpak/") {
        return true;
    }
    // 3. Page returned only low-resolution photos (< 720px on longest side) when dimensions are known
    if !photos.is_empty() {
        let mut known_any = false;
        let mut max_dim = 0u32;
        for p in photos {
            let d = p.width.max(p.height);
            if d > 0 {
                known_any = true;
                max_dim = max_dim.max(d);
            }
        }
        if known_any && max_dim < 720 {
            return true;
        }
    }
    false
}

fn looks_like_spa_or_lazy_gallery(entry: &ScannedEntry, raw_html: &str) -> bool {
    let hl = raw_html.to_lowercase();
    // Explicit SPA / cloud-drive API fetch shell (e.g. PikPak, React/Vue/Next gallery)
    if hl.contains("/drive/v1/")
        || hl.contains("el-scrollbar__wrap")
        || (hl.contains("window.__next_data__") && entry.photos.len() < 3)
        || ((hl.contains("id=\"app\"") || hl.contains("id=\"root\"")) && entry.article.is_none() && entry.photos.len() < 3)
    {
        return true;
    }
    // Heavy lazy-loading page where static HTML didn't yield enough images
    if !is_local_host(&entry.host)
        && entry.photos.len() < 2
        && (hl.contains("data-original=") || hl.contains("data-lazy-src=") || hl.contains("infinite-scroll"))
    {
        return true;
    }
    false
}

fn is_local_host(host: &str) -> bool {
    matches!(host, "127.0.0.1" | "localhost" | "::1")
}

fn is_blocked_or_empty_page(entry: &ScannedEntry, raw_html: &str) -> bool {
    let tl = entry.title.to_lowercase();
    let dl = entry.description.to_lowercase();
    let hl = raw_html.to_lowercase();
    if tl == "error"
        || dl.contains("sorry, something went wrong")
        || tl.contains("just a moment")
        || tl.contains("attention required")
        || hl.contains("enable javascript and cookies to continue")
    {
        return true;
    }
    entry.article.is_none() && entry.photos.is_empty() && entry.videos.is_empty()
}

pub fn is_junk_image_url(url: &str) -> bool {
    let lc = url.to_lowercase();
    if !lc.starts_with("http://") && !lc.starts_with("https://") {
        return true;
    }
    let path_only = lc.split('?').next().unwrap_or(&lc);
    if path_only.ends_with(".svg") || path_only.ends_with(".ico") {
        return true;
    }
    [
        "rsrc.php",
        "fb_icon",
        "facebook.com/images/",
        "static.xx.fbcdn.net/rsrc",
        "favicon",
        "emoji",
        "sprite",
        "spacer",
        "blank.gif",
        "pixel.gif",
        "1x1.",
        "/icons/",
        "/avatar/",
        "lh3.googleusercontent.com/a/",
        "static.mypikpak.com/avatar",
        "gravatar.com/avatar",
    ]
    .iter()
    .any(|tok| lc.contains(tok))
}

pub fn canonical_image_key(url: &str) -> String {
    let base = url.split('?').next().unwrap_or(url).to_lowercase();
    base.trim_end_matches('/').to_string()
}

fn detect_source_kind(host: &str, url: &str) -> String {
    let h = host.to_lowercase();
    let u = url.to_lowercase();
    if h.contains("youtube.com") || h.contains("youtu.be") {
        "YouTube".to_string()
    } else if h.contains("facebook.com") || h.contains("fb.watch") || h.contains("fb.com") {
        "Facebook".to_string()
    } else if h.contains("pikpak") {
        "PikPak".to_string()
    } else if h.contains("tiktok.com") {
        "TikTok".to_string()
    } else if h.contains("instagram.com") {
        "Instagram".to_string()
    } else if h.contains("x.com") || h.contains("twitter.com") {
        "X / Twitter".to_string()
    } else if h.contains("truyen") || u.contains("chuong-") || u.contains("chapter") {
        "WebNovel".to_string()
    } else {
        "Web".to_string()
    }
}

fn urlencoding_simple(s: &str) -> String {
    let mut out = String::with_capacity(s.len() * 2);
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{:02X}", b));
        }
    }
    out
}

fn is_boilerplate_element(el: ElementRef<'_>) -> bool {
    let name = el.value().name();
    if matches!(
        name,
        "script" | "style" | "noscript" | "svg" | "nav" | "header" | "footer" | "aside" | "form" | "button" | "iframe"
    ) {
        return true;
    }
    let cls = el.value().attr("class").unwrap_or("").to_lowercase();
    let id = el.value().attr("id").unwrap_or("").to_lowercase();
    let combined = format!("{} {}", cls, id);
    [
        "comment",
        "breadcrumb",
        "navbar",
        "nav-bar",
        "sidebar",
        "side-bar",
        "footer",
        "header-top",
        "share-",
        "social-",
        "related-",
        "advert",
        "ads-",
        "banner",
        "pagination",
        "chapter-nav",
        "chuong-truoc",
        "chuong-sau",
        "popup",
        "modal",
    ]
    .iter()
    .any(|bad| combined.contains(bad))
}

fn has_boilerplate_ancestor(el: ElementRef<'_>) -> bool {
    let mut cur = Some(el);
    while let Some(node) = cur {
        if is_boilerplate_element(node) {
            return true;
        }
        cur = node.parent().and_then(ElementRef::wrap);
    }
    false
}

/// Extract clean paragraphs from a `<br>`-separated container (very common on Vietnamese webnovels).
fn extract_br_paragraphs(root: ElementRef<'_>) -> Vec<String> {
    let mut paras = Vec::new();
    let mut cur = String::new();
    let flush = |buf: &mut String, out: &mut Vec<String>| {
        let clean = buf.split_whitespace().collect::<Vec<_>>().join(" ");
        if clean.len() >= 12 {
            out.push(clean);
        }
        buf.clear();
    };
    fn walk(node: ElementRef<'_>, cur: &mut String, paras: &mut Vec<String>) {
        if is_boilerplate_element(node) {
            return;
        }
        for child in node.children() {
            match child.value() {
                Node::Text(t) => {
                    cur.push_str(&t.text);
                }
                Node::Element(el) => {
                    let tag = el.name();
                    if tag == "br" {
                        let clean = cur.split_whitespace().collect::<Vec<_>>().join(" ");
                        if clean.len() >= 12 {
                            paras.push(clean);
                        }
                        cur.clear();
                    } else if let Some(child_el) = ElementRef::wrap(child) {
                        if matches!(tag, "p" | "div" | "h1" | "h2" | "h3" | "h4" | "blockquote" | "li") {
                            let clean = cur.split_whitespace().collect::<Vec<_>>().join(" ");
                            if clean.len() >= 12 {
                                paras.push(clean);
                            }
                            cur.clear();
                            walk(child_el, cur, paras);
                            let clean2 = cur.split_whitespace().collect::<Vec<_>>().join(" ");
                            if clean2.len() >= 12 {
                                paras.push(clean2);
                            }
                            cur.clear();
                        } else {
                            walk(child_el, cur, paras);
                        }
                    }
                }
                _ => {}
            }
        }
    }
    walk(root, &mut cur, &mut paras);
    flush(&mut cur, &mut paras);
    paras
}

/// Pick the best main content container via Readability text-density scoring.
fn pick_best_article_root<'a>(doc: &'a Html) -> Option<ElementRef<'a>> {
    // 1. Explicit novel/article containers first
    let priority_sel = Selector::parse(
        ".chapter-c, #chapter-c, .chapter-content, #chapter-content, .reading-content, article, main, .entry-content, .post-content, .article-content, .detail-content",
    )
    .unwrap();
    let mut best: Option<(usize, ElementRef<'a>)> = None;
    for el in doc.select(&priority_sel) {
        if is_boilerplate_element(el) {
            continue;
        }
        let words = el
            .text()
            .collect::<String>()
            .split_whitespace()
            .count();
        if words >= 25 && best.map(|(bw, _)| words > bw).unwrap_or(true) {
            best = Some((words, el));
        }
    }
    if let Some((_, el)) = best {
        return Some(el);
    }

    // 2. Fallback: score non-boilerplate `div`/`section` elements with highest paragraph/text density
    let div_sel = Selector::parse("div, section").unwrap();
    for el in doc.select(&div_sel) {
        if has_boilerplate_ancestor(el) {
            continue;
        }
        let direct_p_words: usize = el
            .children()
            .filter_map(|c| match c.value() {
                Node::Text(t) => Some(t.text.split_whitespace().count()),
                Node::Element(e) if matches!(e.name(), "p" | "span") => ElementRef::wrap(c)
                    .map(|r| r.text().collect::<String>().split_whitespace().count()),
                _ => None,
            })
            .sum();
        if direct_p_words >= 35 && best.map(|(bw, _)| direct_p_words > bw).unwrap_or(true) {
            best = Some((direct_p_words, el));
        }
    }
    best.map(|(_, el)| el)
        .or_else(|| doc.select(&Selector::parse("body").unwrap()).next())
}

fn extract_markdown_from_doc(
    doc: &Html,
    title: &str,
    start_selector: Option<&str>,
    end_selector: Option<&str>,
    selectors: Option<&[String]>,
) -> (String, usize, usize, String) {
    let mut md_lines = vec![format!("# {}", title), String::new()];
    let mut word_count = 0usize;
    let mut excerpt_parts: Vec<String> = Vec::new();

    if let Some(sels) = selectors.filter(|s| !s.is_empty()) {
        for sel_s in sels {
            if let Ok(sel) = Selector::parse(sel_s) {
                for el in doc.select(&sel) {
                    let txt = el.text().collect::<String>();
                    let clean = txt.split_whitespace().collect::<Vec<_>>().join(" ");
                    if clean.len() < 3 {
                        continue;
                    }
                    word_count += clean.split_whitespace().count();
                    if excerpt_parts.len() < 3 {
                        excerpt_parts.push(clean.clone());
                    }
                    md_lines.push(format!("{}\n", clean));
                }
            }
        }
    } else if let Some(root) = pick_best_article_root(doc) {
        let p_sel = Selector::parse("h1, h2, h3, h4, p, pre, blockquote, li").unwrap();
        let mut started = start_selector.map(|s| s.trim().is_empty()).unwrap_or(true);
        let start_node_id = start_selector
            .filter(|s| !s.trim().is_empty())
            .and_then(|s| Selector::parse(s).ok())
            .and_then(|sel| doc.select(&sel).next().map(|el| el.id()));
        let end_node_id = end_selector
            .filter(|s| !s.trim().is_empty())
            .and_then(|s| Selector::parse(s).ok())
            .and_then(|sel| doc.select(&sel).next().map(|el| el.id()));

        let mut seen_text = HashSet::new();
        for el in root.select(&p_sel) {
            if has_boilerplate_ancestor(el) {
                continue;
            }
            if !started {
                if Some(el.id()) == start_node_id {
                    started = true;
                } else {
                    continue;
                }
            }
            let txt = el.text().collect::<String>();
            let clean = txt.split_whitespace().collect::<Vec<_>>().join(" ");
            if clean.len() >= 4 && seen_text.insert(clean.clone()) {
                word_count += clean.split_whitespace().count();
                if excerpt_parts.len() < 3 {
                    excerpt_parts.push(clean.clone());
                }
                match el.value().name() {
                    "h1" => md_lines.push(format!("# {}\n", clean)),
                    "h2" => md_lines.push(format!("## {}\n", clean)),
                    "h3" | "h4" => md_lines.push(format!("### {}\n", clean)),
                    "pre" => md_lines.push(format!("```\n{}\n```\n", txt.trim())),
                    "blockquote" => md_lines.push(format!("> {}\n", clean)),
                    "li" => md_lines.push(format!("- {}", clean)),
                    _ => md_lines.push(format!("{}\n", clean)),
                }
            }
            if end_node_id.is_some() && Some(el.id()) == end_node_id {
                break;
            }
        }

        // If structured `<p>` extraction found very little (e.g. `<div class="chapter-c">...<br>...</div>`),
        // fall back to `<br>` paragraph splitting inside the scored main root!
        if word_count < 25 && start_selector.is_none() {
            let br_paras = extract_br_paragraphs(root);
            let br_words: usize = br_paras
                .iter()
                .map(|p| p.split_whitespace().count())
                .sum();
            if br_words > word_count {
                md_lines.truncate(2);
                word_count = 0;
                excerpt_parts.clear();
                for para in br_paras {
                    word_count += para.split_whitespace().count();
                    if excerpt_parts.len() < 3 {
                        excerpt_parts.push(para.clone());
                    }
                    md_lines.push(format!("{}\n", para));
                }
            }
        }
    }

    let md = md_lines.join("\n");
    let char_count = md.chars().count();
    let excerpt: String = excerpt_parts.join(" ").chars().take(240).collect();
    (md, word_count, char_count, excerpt)
}

fn build_markdown_from_blocks(title: &str, blocks: &[&VisualBlock]) -> (String, usize, usize, String) {
    let mut md_lines = vec![format!("# {}", title), String::new()];
    let mut word_count = 0usize;
    let mut excerpt_parts: Vec<String> = Vec::new();
    let mut seen = HashSet::new();

    for b in blocks {
        let raw = if !b.full_text.trim().is_empty() {
            b.full_text.trim()
        } else {
            b.text.trim()
        };
        if raw.len() < 3 || !seen.insert(raw.to_string()) {
            continue;
        }
        word_count += raw.split_whitespace().count();
        if excerpt_parts.len() < 3 {
            excerpt_parts.push(raw.split_whitespace().collect::<Vec<_>>().join(" "));
        }
        match b.tag.as_str() {
            "h1" => md_lines.push(format!("# {}\n", raw)),
            "h2" => md_lines.push(format!("## {}\n", raw)),
            "h3" | "h4" => md_lines.push(format!("### {}\n", raw)),
            "blockquote" => md_lines.push(format!("> {}\n", raw)),
            "pre" => md_lines.push(format!("```\n{}\n```\n", raw)),
            "li" => md_lines.push(format!("- {}", raw)),
            _ => md_lines.push(format!("{}\n", raw)),
        }
    }
    let md = md_lines.join("\n");
    let char_count = md.chars().count();
    let excerpt: String = excerpt_parts.join(" ").chars().take(240).collect();
    (md, word_count, char_count, excerpt)
}

pub(crate) fn point_in_polygon(px: f64, py: f64, poly: &[(f64, f64)]) -> bool {
    if poly.len() < 3 {
        return false;
    }
    let mut inside = false;
    let mut j = poly.len() - 1;
    for i in 0..poly.len() {
        let (xi, yi) = poly[i];
        let (xj, yj) = poly[j];
        let intersect = ((yi > py) != (yj > py))
            && (px < (xj - xi) * (py - yi) / ((yj - yi) + 1e-9) + xi);
        if intersect {
            inside = !inside;
        }
        j = i;
    }
    inside
}

pub(crate) fn extract_from_html(
    token: &str,
    base_url: &Url,
    host: &str,
    html_text: &str,
    max_images: usize,
    domain_rule: Option<&Value>,
) -> ScannedEntry {
    let doc = Html::parse_document(html_text);
    let title = doc
        .select(&Selector::parse("meta[property='og:title']").unwrap())
        .next()
        .and_then(|el| el.value().attr("content"))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| {
            doc.select(&Selector::parse("title").unwrap())
                .next()
                .map(|el| el.text().collect::<String>().trim().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| host.to_string())
        });

    let og_desc = doc
        .select(
            &Selector::parse("meta[property='og:description'], meta[name='description']").unwrap(),
        )
        .next()
        .and_then(|el| el.value().attr("content"))
        .unwrap_or("")
        .trim()
        .to_string();

    let site_name = doc
        .select(&Selector::parse("meta[property='og:site_name']").unwrap())
        .next()
        .and_then(|el| el.value().attr("content"))
        .unwrap_or(host)
        .trim()
        .to_string();

    let og_image = doc
        .select(&Selector::parse("meta[property='og:image']").unwrap())
        .next()
        .and_then(|el| el.value().attr("content"))
        .and_then(|u| base_url.join(u).ok())
        .map(|u| u.to_string())
        .filter(|u| !is_junk_image_url(u))
        .unwrap_or_default();

    // Extract clean images (skip boilerplate ancestors, favicons/logos/sprites, small <160px icons, dedup CDN variants)
    let mut photos = Vec::new();
    let mut seen_img_keys = HashSet::new();
    if let Ok(img_sel) = Selector::parse("img") {
        for el in doc.select(&img_sel) {
            if has_boilerplate_ancestor(el) {
                continue;
            }
            let w_attr = el
                .value()
                .attr("width")
                .and_then(|s| s.trim_end_matches("px").parse::<u32>().ok())
                .unwrap_or(0);
            let h_attr = el
                .value()
                .attr("height")
                .and_then(|s| s.trim_end_matches("px").parse::<u32>().ok())
                .unwrap_or(0);
            if w_attr > 0 && w_attr < 160 && h_attr > 0 && h_attr < 160 {
                continue;
            }
            let srcset_best = el.value().attr("srcset").and_then(|ss| {
                ss.split(',')
                    .filter_map(|p| p.trim().split_whitespace().next())
                    .last()
            });
            let raw_src = el
                .value()
                .attr("data-original")
                .or_else(|| el.value().attr("data-full-src"))
                .or_else(|| el.value().attr("data-lazy-src"))
                .or_else(|| el.value().attr("data-src"))
                .or(srcset_best)
                .or_else(|| el.value().attr("src"))
                .unwrap_or("")
                .trim();
            if raw_src.is_empty() || raw_src.starts_with("data:") {
                continue;
            }
            if let Ok(abs) = base_url.join(raw_src) {
                let u = abs.to_string();
                if is_junk_image_url(&u) {
                    continue;
                }
                let key = canonical_image_key(&u);
                if seen_img_keys.insert(key) {
                    let idx = photos.len();
                    photos.push(LnkPhotoItem {
                        index: idx,
                        url: u,
                        alt: el.value().attr("alt").unwrap_or("").trim().to_string(),
                        width: w_attr,
                        height: h_attr,
                        preview_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=thumb",
                            token, idx
                        ),
                        full_url: format!(
                            "/api/lnkscan/media?token={}&kind=photo&idx={}&size=full",
                            token, idx
                        ),
                        ..Default::default()
                    });
                    if photos.len() >= max_images {
                        break;
                    }
                }
            }
        }
    }
    if photos.is_empty() && !og_image.is_empty() {
        photos.push(LnkPhotoItem {
            index: 0,
            url: og_image.clone(),
            alt: title.clone(),
            preview_url: format!(
                "/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb",
                token
            ),
            full_url: format!(
                "/api/lnkscan/media?token={}&kind=photo&idx=0&size=full",
                token
            ),
            ..Default::default()
        });
    }

    // Extract embedded videos
    let mut videos = Vec::new();
    let mut direct_video_url = String::new();
    let source_kind = detect_source_kind(host, base_url.as_str());
    if is_video_platform_url(host, base_url.as_str()) {
        videos.push(base_url.to_string());
    }
    if let Ok(vid_sel) = Selector::parse("video[src], video source[src], meta[property='og:video'], meta[property='og:video:secure_url']") {
        for el in doc.select(&vid_sel) {
            let src_opt = el.value().attr("src").or_else(|| el.value().attr("content"));
            if let Some(src) = src_opt {
                if let Ok(abs) = base_url.join(src) {
                    let s = abs.to_string();
                    if direct_video_url.is_empty() && !s.contains(".m3u8") {
                        direct_video_url = s.clone();
                    }
                    if !videos.contains(&s) {
                        videos.push(s);
                    }
                }
            }
        }
    }

    // Apply saved domain rule if available
    let start_sel = domain_rule
        .and_then(|r| r.get("start_selector"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty());
    let end_sel = domain_rule
        .and_then(|r| r.get("end_selector"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty());
    let rule_sels: Vec<String> = domain_rule
        .and_then(|r| r.get("selectors"))
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    let rule_applied = start_sel.is_some() || end_sel.is_some() || !rule_sels.is_empty();

    let (markdown, word_count, char_count, excerpt) = extract_markdown_from_doc(
        &doc,
        &title,
        start_sel,
        end_sel,
        if rule_sels.is_empty() {
            None
        } else {
            Some(&rule_sels)
        },
    );

    let next_chapter_url = doc
        .select(&Selector::parse("a[rel='next'], a#next_chap, a.next-chap").unwrap())
        .next()
        .and_then(|el| el.value().attr("href"))
        .and_then(|h| base_url.join(h).ok())
        .map(|u| u.to_string())
        .unwrap_or_default();

    let is_webnovel = source_kind == "WebNovel" || !next_chapter_url.is_empty();
    let is_article = word_count >= 20;
    let article = if is_article {
        Some(LnkArticleData {
            title: title.clone(),
            author: String::new(),
            site_name,
            word_count,
            char_count,
            excerpt: excerpt.clone(),
            markdown,
            next_chapter_url,
            is_article: true,
            is_webnovel,
            is_transcript: false,
            region_applied: rule_applied,
        })
    } else {
        None
    };

    let thumb = if !og_image.is_empty() {
        og_image
    } else {
        photos.first().map(|p| p.url.clone()).unwrap_or_default()
    };
    let description = if !og_desc.is_empty() { og_desc } else { excerpt };

    let needs_login_hint = compute_needs_login_hint(host, base_url.as_str(), &photos, false, false);
    ScannedEntry {
        token: token.to_string(),
        url: base_url.to_string(),
        host: host.to_string(),
        source_kind,
        title,
        description,
        kind: if !videos.is_empty() {
            "video"
        } else if is_article {
            "article"
        } else {
            "image"
        }
        .to_string(),
        thumb_url: thumb,
        photos,
        videos,
        direct_video_url,
        direct_video_hd_url: String::new(),
        duration: None,
        article,
        raw_html: html_text.to_string(),
        visual_blocks: Vec::new(),
        cookies: Vec::new(),
        auth_headers: HashMap::new(),
        crop_box: domain_rule
            .and_then(|r| r.get("crop_box"))
            .and_then(|v| v.as_array())
            .filter(|a| a.len() == 4)
            .map(|a| {
                [
                    a[0].as_f64().unwrap_or(0.0),
                    a[1].as_f64().unwrap_or(0.0),
                    a[2].as_f64().unwrap_or(1.0),
                    a[3].as_f64().unwrap_or(1.0),
                ]
            }),
        has_fullres_resolver: false,
        needs_login_hint,
        deep_scanned: false,
        used_auth_profile: false,
        domain_rule_active: rule_applied,
    }
}

pub(crate) fn crop_image_by_norm_box(
    im: &image::DynamicImage,
    cb: [f64; 4],
) -> image::DynamicImage {
    let (w, h) = im.dimensions();
    let x0 = ((cb[0].clamp(0.0, 0.98)) * w as f64).round() as u32;
    let y0 = ((cb[1].clamp(0.0, 0.98)) * h as f64).round() as u32;
    let x1 = ((cb[2].clamp(0.02, 1.0)) * w as f64).round() as u32;
    let y1 = ((cb[3].clamp(0.02, 1.0)) * h as f64).round() as u32;
    let cw = x1.saturating_sub(x0).max(32).min(w.saturating_sub(x0));
    let ch = y1.saturating_sub(y0).max(32).min(h.saturating_sub(y0));
    if cw < 32 || ch < 32 {
        return im.clone();
    }
    im.crop_imm(x0, y0, cw, ch)
}

fn serialize_scanned(e: &ScannedEntry) -> Value {
    let has_video = !e.videos.is_empty();
    let has_images = !e.photos.is_empty();
    let has_article = e.article.is_some();

    let mut available_types: Vec<&'static str> = Vec::new();
    if has_video {
        available_types.push("video");
    }
    if has_images {
        available_types.push("image");
    }
    if has_article {
        available_types.push("article");
    }

    let photo_proxy_urls: Vec<String> = e.photos.iter().map(|p| p.full_url.clone()).collect();
    let photo_thumb_proxy_urls: Vec<String> =
        e.photos.iter().map(|p| p.preview_url.clone()).collect();
    let photo_names: Vec<String> = e
        .photos
        .iter()
        .enumerate()
        .map(|(i, p)| {
            let dim_suffix = if p.width > 0 && p.height > 0 {
                format!(" ({}×{})", p.width, p.height)
            } else if p.size_bytes >= 1_048_576 {
                format!(" ({:.1} MB · Gốc)", p.size_bytes as f64 / 1_048_576.0)
            } else if p.size_bytes >= 1024 {
                format!(" ({} KB)", p.size_bytes / 1024)
            } else {
                String::new()
            };
            let base = if !p.alt.trim().is_empty() {
                p.alt.clone()
            } else {
                p.url
                    .split('?')
                    .next()
                    .unwrap_or("")
                    .rsplit('/')
                    .next()
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
                    .unwrap_or_else(|| format!("image_{:03}.jpg", i + 1))
            };
            format!("{}{}", base, dim_suffix)
        })
        .collect();

    let thumb_proxy_url = if !e.thumb_url.is_empty() || !e.photos.is_empty() {
        format!("/api/lnkscan/media?token={}&kind=thumb", e.token)
    } else {
        String::new()
    };
    let video_proxy_url = if !e.direct_video_url.is_empty() {
        format!("/api/lnkscan/media?token={}&kind=video", e.token)
    } else {
        String::new()
    };
    let video_hd_proxy_url = if !e.direct_video_hd_url.is_empty() {
        format!("/api/lnkscan/media?token={}&kind=video_hd", e.token)
    } else {
        String::new()
    };

    json!({
        "ok": true,
        "token": e.token,
        "url": e.url,
        "host": e.host,
        "source_kind": e.source_kind,
        "title": e.title,
        "description": e.description,
        "error": "",
        "kind": e.kind,
        "available_types": available_types,
        "has_video": has_video,
        "has_article": has_article,
        "duration": e.duration,
        "thumb_proxy_url": thumb_proxy_url,
        "thumb_url": thumb_proxy_url,
        "video_proxy_url": video_proxy_url,
        "video_hd_proxy_url": video_hd_proxy_url,
        "photo_count": e.photos.len(),
        "photo_proxy_urls": photo_proxy_urls,
        "photo_thumb_proxy_urls": photo_thumb_proxy_urls,
        "photo_names": photo_names,
        "photos": e.photos,
        "video_count": e.videos.len(),
        "videos": e.videos,
        "deep_scanned": e.deep_scanned,
        "used_auth_profile": e.used_auth_profile,
        "has_fullres_resolver": e.has_fullres_resolver,
        "needs_login_hint": e.needs_login_hint,
        "domain_rule_active": e.domain_rule_active,
        "article": e.article.as_ref().map(|a| json!({
            "title": a.title,
            "site_name": a.site_name,
            "word_count": a.word_count,
            "char_count": a.char_count,
            "excerpt": a.excerpt,
            "has_next_chapter": !a.next_chapter_url.is_empty(),
            "is_webnovel": a.is_webnovel,
            "is_transcript": a.is_transcript,
            "region_applied": a.region_applied,
        })),
    })
}

fn transform_image_bytes(
    raw: Vec<u8>,
    orig_mime: String,
    size: &str,
    quality: &str,
    fmt: &str,
) -> (Vec<u8>, String) {
    if size == "full" && quality == "original" && fmt == "original" {
        return (raw, orig_mime);
    }
    let Ok(mut img) = image::load_from_memory(&raw) else {
        return (raw, orig_mime);
    };
    let (w, h) = img.dimensions();
    let max_dim = w.max(h);

    if size == "thumb" && max_dim > 480 {
        img = img.resize(480, 480, FilterType::Triangle);
    } else {
        match quality {
            "720p" if max_dim > 1280 => img = img.resize(1280, 1280, FilterType::Lanczos3),
            "1080p" if max_dim > 1920 => img = img.resize(1920, 1920, FilterType::Lanczos3),
            "1440p" if max_dim > 2560 => img = img.resize(2560, 2560, FilterType::Lanczos3),
            "2160p" if max_dim > 3840 => img = img.resize(3840, 3840, FilterType::Lanczos3),
            "upscale_2x" => {
                let nw = (w * 2).min(4096);
                let nh = (h * 2).min(4096);
                img = img.resize_exact(nw, nh, FilterType::CatmullRom);
            }
            "upscale_4k" if max_dim < 3840 => {
                let scale = 3840.0 / max_dim as f64;
                let nw = ((w as f64 * scale).round() as u32).min(4096);
                let nh = ((h as f64 * scale).round() as u32).min(4096);
                img = img.resize_exact(nw, nh, FilterType::CatmullRom);
            }
            _ => {}
        }
    }

    let (target_fmt, out_mime) = match fmt {
        "png" => (ImageFormat::Png, "image/png"),
        "jpg" => (ImageFormat::Jpeg, "image/jpeg"),
        "webp" => (ImageFormat::WebP, "image/webp"),
        _ => {
            if orig_mime.contains("png") {
                (ImageFormat::Png, "image/png")
            } else {
                (ImageFormat::Jpeg, "image/jpeg")
            }
        }
    };

    let mut buf = Cursor::new(Vec::new());
    if img.write_to(&mut buf, target_fmt).is_ok() {
        (buf.into_inner(), out_mime.to_string())
    } else {
        (raw, orig_mime)
    }
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/api/lnkscan/scan", post(lnk_scan))
        .route("/api/lnkscan/media", get(lnk_media))
        .route("/api/lnkscan/article", get(lnk_article))
        .route("/api/lnkscan/summarize", post(lnk_summarize))
        .route("/api/lnkscan/visual-pick", post(lnk_visual_pick))
        .route("/api/lnkscan/apply-region", post(lnk_apply_region))
        .route("/api/lnkscan/domain-rule", delete(lnk_delete_rule))
        .route("/api/lnkscan/export", post(lnk_export))
        .route("/api/lnkscan/prefetch", post(lnk_prefetch_start))
        .route("/api/lnkscan/prefetch/status", get(lnk_prefetch_status))
        .route("/api/lnkscan/prefetch/cancel", post(lnk_prefetch_cancel))
        .route("/api/lnkscan/cache", delete(lnk_cache_clear))
        .route("/api/lnkscan/tasks", get(lnk_tasks))
        .route("/api/lnkscan/tasks/clear", post(lnk_clear_tasks))
        .route(
            "/api/lnkscan/settings",
            get(lnk_get_settings).put(lnk_put_settings),
        )
        .route(
            "/api/lnkscan/auth-profile",
            get(lnk_auth_status).delete(lnk_auth_delete),
        )
        .route("/api/lnkscan/auth-profile/open", post(lnk_auth_open))
        .route("/api/lnkscan/open-folder", post(lnk_open_folder))
}

async fn ensure_ytdlp_downloaded(http: &reqwest::Client) -> Result<PathBuf, String> {
    let bin_dir = paths().data_dir.join("bin");
    fs::create_dir_all(&bin_dir)
        .map_err(|e| format!("Không tạo được thư mục data/bin: {}", e))?;
    let dest = bin_dir.join("yt-dlp.exe");
    if dest.is_file() {
        return Ok(dest);
    }
    let url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe";
    let resp = http
        .get(url)
        .timeout(std::time::Duration::from_secs(120))
        .send()
        .await
        .map_err(|e| format!("Không tải được yt-dlp.exe tự động: {}", e))?;
    if !resp.status().is_success() {
        return Err(format!("Tải yt-dlp.exe thất bại (HTTP {}).", resp.status()));
    }
    let bytes = resp
        .bytes()
        .await
        .map_err(|e| format!("Lỗi đọc dữ liệu yt-dlp.exe: {}", e))?;
    let tmp = dest.with_extension("exe.tmp");
    fs::write(&tmp, &bytes).map_err(|e| format!("Lỗi lưu yt-dlp.exe: {}", e))?;
    fs::rename(&tmp, &dest).map_err(|e| format!("Lỗi đổi tên yt-dlp.exe: {}", e))?;
    Ok(dest)
}

#[derive(Deserialize)]
struct ScanPayload {
    text: String,
    #[serde(default)]
    deep_scan: bool,
    #[serde(default)]
    drill_down: bool,
    #[serde(default)]
    use_auth_profile: Option<bool>,
    #[serde(default = "def_max_img")]
    max_images: usize,
}
fn def_max_img() -> usize {
    600
}

#[derive(Deserialize)]
struct MediaQuery {
    token: String,
    #[serde(default = "def_thumb")]
    kind: String,
    #[serde(default)]
    idx: usize,
    #[serde(default = "def_full")]
    size: String,
    #[serde(default = "def_orig")]
    quality: String,
    #[serde(default = "def_orig")]
    fmt: String,
}
fn def_thumb() -> String {
    "thumb".to_string()
}
fn def_full() -> String {
    "full".to_string()
}
fn def_orig() -> String {
    "original".to_string()
}

#[derive(Deserialize)]
struct TokenQuery {
    token: String,
}
#[derive(Deserialize)]
struct HostQuery {
    host: String,
}
#[derive(Deserialize)]
struct CropBoxPayload {
    left: f64,
    top: f64,
    right: f64,
    bottom: f64,
}
#[derive(Deserialize)]
struct ApplyRegionPayload {
    token: String,
    #[serde(default)]
    selected_block_ids: Vec<usize>,
    #[serde(default)]
    selectors: Vec<String>,
    #[serde(default)]
    start_selector: String,
    #[serde(default)]
    end_selector: String,
    #[serde(default)]
    crop_box: Option<CropBoxPayload>,
    #[serde(default)]
    polygon: Vec<[f64; 2]>,
    #[serde(default)]
    page_width: Option<f64>,
    #[serde(default)]
    page_height: Option<f64>,
    #[serde(default)]
    save_for_domain: bool,
}
#[derive(Deserialize)]
struct ExportPayload {
    #[serde(default)]
    token: String,
    #[serde(default)]
    url: String,
    #[serde(default = "def_art")]
    target: String,
    #[serde(default)]
    formats: Vec<String>,
    quality: Option<String>,
    image_quality: Option<String>,
    image_format: Option<String>,
    #[serde(default = "def_one")]
    chapter_count: usize,
    photo_indices: Option<Vec<usize>>,
}
fn def_art() -> String {
    "article".to_string()
}
fn def_one() -> usize {
    1
}

#[derive(Deserialize)]
struct OpenAuthPayload {
    #[serde(default = "def_pikpak")]
    url: String,
    browser: Option<String>,
}
fn def_pikpak() -> String {
    "https://mypikpak.com".to_string()
}

#[derive(Deserialize)]
struct BrowserQuery {
    browser: Option<String>,
}
#[derive(Deserialize)]
struct OpenFolderPayload {
    path: Option<String>,
}

async fn lnk_scan(State(st): State<AppState>, Json(p): Json<ScanPayload>) -> Response {
    match st
        .lnkscan
        .scan_text(
            &p.text,
            p.deep_scan,
            p.drill_down,
            p.use_auth_profile,
            p.max_images.clamp(20, 1500),
        )
        .await
    {
        Ok(v) => Json(v).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_media(
    State(st): State<AppState>,
    Query(q): Query<MediaQuery>,
    req_headers: HeaderMap,
) -> Response {
    st.lnkscan
        .fetch_media(
            &q.token,
            &q.kind,
            q.idx,
            &q.size,
            &q.quality,
            &q.fmt,
            &req_headers,
        )
        .await
}

async fn lnk_article(State(st): State<AppState>, Query(q): Query<TokenQuery>) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&q.token).cloned();
    if let Some(art) = entry.and_then(|e| e.article) {
        Json(json!({
            "title": art.title,
            "author": art.author,
            "site_name": art.site_name,
            "word_count": art.word_count,
            "char_count": art.char_count,
            "markdown": art.markdown,
            "has_next_chapter": !art.next_chapter_url.is_empty(),
        }))
        .into_response()
    } else {
        (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Không tìm thấy nội dung bài viết." })),
        )
            .into_response()
    }
}

async fn lnk_summarize(State(st): State<AppState>, Json(p): Json<TokenQuery>) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&p.token).cloned();
    let Some(art) = entry.and_then(|e| e.article) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Không tìm thấy bài viết để tóm tắt." })),
        )
            .into_response();
    };
    let sample: String = art.markdown.chars().take(6000).collect();
    let prompt = format!(
        "Hãy tóm tắt nội dung dưới đây thành ghi chú Markdown tiếng Việt gọn, rõ ý chính (dùng tiêu đề & gạch đầu dòng):\n\n{}",
        sample
    );
    let cfg_snap = st.config.lock().unwrap().clone();
    match st
        .ai
        .chat_completion(
            "Bạn là trợ lý tóm tắt bài viết và tài liệu chuyên nghiệp.",
            &prompt,
            900,
            0.2,
            &cfg_snap,
        )
        .await
    {
        Ok(summary) => {
            Json(json!({ "ok": true, "summary": summary, "title": art.title })).into_response()
        }
        Err(e) => (StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_visual_pick(State(st): State<AppState>, Json(p): Json<TokenQuery>) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&p.token).cloned();
    let Some(e) = entry else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Phiên quét không tồn tại." })),
        )
            .into_response();
    };
    let cfg = st.lnkscan.load_config();
    match cdp::deep_scan_url(
        &e.url,
        cfg.use_auth_profile,
        Some(&cfg.auth_browser),
        50,
        true,
        false,
    )
    .await
    {
        Ok(deep) => {
            if let Some(png) = deep.screenshot_png {
                let (w, h) = image::load_from_memory(&png)
                    .map(|im| im.dimensions())
                    .unwrap_or((deep.page_width.max(1080), deep.page_height.max(900)));
                st.lnkscan
                    .page_shots
                    .lock()
                    .unwrap()
                    .insert(p.token.clone(), png);
                // Store exact harvested blocks & rendered HTML for 100% accurate apply-region
                if let Some(ent) = st.lnkscan.tokens.lock().unwrap().get_mut(&p.token) {
                    if !deep.html.is_empty() {
                        ent.raw_html = deep.html;
                    }
                    ent.visual_blocks = deep.blocks.clone();
                }
                let img_url = format!(
                    "/api/lnkscan/media?token={}&kind=page&t={}",
                    p.token,
                    chrono::Utc::now().timestamp_millis()
                );
                let client_blocks: Vec<Value> = deep
                    .blocks
                    .iter()
                    .map(|b| {
                        json!({
                            "id": b.id,
                            "x": b.x,
                            "y": b.y,
                            "w": b.w,
                            "h": b.h,
                            "tag": b.tag,
                            "selector": b.selector,
                            "text": b.text,
                            "word_count": b.word_count,
                        })
                    })
                    .collect();
                Json(json!({
                    "ok": true,
                    "token": p.token,
                    "url": e.url,
                    "width": w,
                    "height": h,
                    "image_url": img_url,
                    "blocks": client_blocks,
                }))
                .into_response()
            } else {
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(json!({ "detail": "Không chụp được ảnh trang web." })),
                )
                    .into_response()
            }
        }
        Err(err) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": err }))).into_response(),
    }
}

async fn lnk_apply_region(
    State(st): State<AppState>,
    Json(p): Json<ApplyRegionPayload>,
) -> Response {
    let mut map = st.lnkscan.tokens.lock().unwrap();
    let Some(entry) = map.get_mut(&p.token) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Phiên quét không tồn tại." })),
        )
            .into_response();
    };

    // Priority 1: Exact selected block IDs from Visual Picker (works for all 4 modes: Range, Multi-Block, Lasso, Resizable Box)
    let (md, wc, cc, excerpt) = if !p.selected_block_ids.is_empty() && !entry.visual_blocks.is_empty()
    {
        let id_set: HashSet<usize> = p.selected_block_ids.iter().copied().collect();
        let chosen: Vec<&VisualBlock> = entry
            .visual_blocks
            .iter()
            .filter(|b| id_set.contains(&b.id))
            .collect();
        build_markdown_from_blocks(&entry.title, &chosen)
    } else if !p.polygon.is_empty() && !entry.visual_blocks.is_empty() {
        // Priority 2: Freehand polygon geometric filter
        let pw = p.page_width.unwrap_or(1280.0).max(1.0);
        let ph = p.page_height.unwrap_or(1800.0).max(1.0);
        let poly_px: Vec<(f64, f64)> = p.polygon.iter().map(|pt| (pt[0] * pw, pt[1] * ph)).collect();
        let chosen: Vec<&VisualBlock> = entry
            .visual_blocks
            .iter()
            .filter(|b| {
                let cx = b.x + b.w * 0.5;
                let cy = b.y + b.h * 0.5;
                point_in_polygon(cx, cy, &poly_px)
                    || point_in_polygon(b.x + 4.0, b.y + 4.0, &poly_px)
            })
            .collect();
        build_markdown_from_blocks(&entry.title, &chosen)
    } else if let (Some(ref cb), false) = (&p.crop_box, entry.visual_blocks.is_empty()) {
        // Priority 3: Crop box geometric filter
        let pw = p.page_width.unwrap_or(1280.0).max(1.0);
        let ph = p.page_height.unwrap_or(1800.0).max(1.0);
        let (x0, y0, x1, y1) = (cb.left * pw, cb.top * ph, cb.right * pw, cb.bottom * ph);
        let chosen: Vec<&VisualBlock> = entry
            .visual_blocks
            .iter()
            .filter(|b| b.x < x1 && (b.x + b.w) > x0 && b.y < y1 && (b.y + b.h) > y0)
            .collect();
        build_markdown_from_blocks(&entry.title, &chosen)
    } else {
        // Priority 4: CSS selector extraction (Start..End or explicit selectors list)
        let doc = Html::parse_document(&entry.raw_html);
        let start_sel = if p.start_selector.trim().is_empty() {
            None
        } else {
            Some(p.start_selector.trim())
        };
        let end_sel = if p.end_selector.trim().is_empty() {
            None
        } else {
            Some(p.end_selector.trim())
        };
        let sels = if p.selectors.is_empty() {
            None
        } else {
            Some(p.selectors.as_slice())
        };
        extract_markdown_from_doc(&doc, &entry.title, start_sel, end_sel, sels)
    };

    let host = entry.host.clone();
    let title = entry.title.clone();
    let site_name = entry
        .article
        .as_ref()
        .map(|a| a.site_name.clone())
        .unwrap_or_else(|| host.clone());
    let next_ch = entry
        .article
        .as_ref()
        .map(|a| a.next_chapter_url.clone())
        .unwrap_or_default();
    let is_webnovel = entry
        .article
        .as_ref()
        .map(|a| a.is_webnovel)
        .unwrap_or(false);

    // Compute normalized crop_box for PNG/slice export from explicit crop_box, polygon bbox, or chosen blocks bbox
    let pw_norm = p.page_width.unwrap_or(1280.0).max(1.0);
    let ph_norm = p.page_height.unwrap_or(1800.0).max(1.0);
    let eff_crop_box: Option<[f64; 4]> = if let Some(ref cb) = p.crop_box {
        Some([
            cb.left.clamp(0.0, 1.0),
            cb.top.clamp(0.0, 1.0),
            cb.right.clamp(0.0, 1.0),
            cb.bottom.clamp(0.0, 1.0),
        ])
    } else if p.polygon.len() >= 3 {
        let mut l = 1.0f64;
        let mut t = 1.0f64;
        let mut r = 0.0f64;
        let mut b = 0.0f64;
        for pt in &p.polygon {
            l = l.min(pt[0]);
            t = t.min(pt[1]);
            r = r.max(pt[0]);
            b = b.max(pt[1]);
        }
        Some([l.clamp(0.0, 1.0), t.clamp(0.0, 1.0), r.clamp(0.0, 1.0), b.clamp(0.0, 1.0)])
    } else if !p.selected_block_ids.is_empty() && !entry.visual_blocks.is_empty() {
        let id_set: HashSet<usize> = p.selected_block_ids.iter().copied().collect();
        let mut l = 1.0f64;
        let mut t = 1.0f64;
        let mut r = 0.0f64;
        let mut b = 0.0f64;
        let mut any = false;
        for blk in &entry.visual_blocks {
            if id_set.contains(&blk.id) {
                any = true;
                l = l.min(blk.x / pw_norm);
                t = t.min(blk.y / ph_norm);
                r = r.max((blk.x + blk.w) / pw_norm);
                b = b.max((blk.y + blk.h) / ph_norm);
            }
        }
        if any {
            Some([
                (l - 0.015).clamp(0.0, 1.0),
                (t - 0.01).clamp(0.0, 1.0),
                (r + 0.015).clamp(0.0, 1.0),
                (b + 0.01).clamp(0.0, 1.0),
            ])
        } else {
            None
        }
    } else {
        None
    };

    entry.crop_box = eff_crop_box;
    entry.article = Some(LnkArticleData {
        title,
        author: String::new(),
        site_name,
        word_count: wc,
        char_count: cc,
        excerpt: excerpt.clone(),
        markdown: md,
        next_chapter_url: next_ch,
        is_article: true,
        is_webnovel,
        is_transcript: false,
        region_applied: true,
    });
    if !excerpt.is_empty() {
        entry.description = excerpt.clone();
    }
    let mut domain_rule_active = entry.domain_rule_active;
    if p.save_for_domain && !host.is_empty() {
        domain_rule_active = true;
        entry.domain_rule_active = true;
    }
    drop(map);

    if p.save_for_domain && !host.is_empty() {
        let mut rules = st.lnkscan.load_domain_rules();
        rules.insert(
            host,
            json!({
                "start_selector": p.start_selector,
                "end_selector": p.end_selector,
                "selectors": p.selectors,
                "crop_box": eff_crop_box,
            }),
        );
        let _ = atomic_write_json(&st.lnkscan.rules_path, &rules);
    }

    Json(json!({
        "ok": true,
        "word_count": wc,
        "char_count": cc,
        "excerpt": excerpt,
        "region_applied": true,
        "domain_rule_active": domain_rule_active,
    }))
    .into_response()
}

async fn lnk_delete_rule(State(st): State<AppState>, Query(q): Query<HostQuery>) -> Json<Value> {
    let mut rules = st.lnkscan.load_domain_rules();
    let removed = rules.remove(&q.host).is_some();
    if removed {
        let _ = atomic_write_json(&st.lnkscan.rules_path, &rules);
    }
    Json(json!({ "ok": true, "removed": removed, "host": q.host }))
}

async fn lnk_export(State(st): State<AppState>, Json(p): Json<ExportPayload>) -> Response {
    match st.lnkscan.enqueue_export(
        &p.token,
        &p.url,
        &p.target,
        p.formats,
        p.quality,
        p.image_quality,
        p.image_format,
        p.chapter_count,
        p.photo_indices,
    ) {
        Ok(v) => Json(v).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_tasks(State(st): State<AppState>) -> Json<Value> {
    let items = st.lnkscan.tasks.lock().unwrap().clone();
    Json(json!({ "items": items }))
}

async fn lnk_clear_tasks(State(st): State<AppState>) -> Json<Value> {
    let mut list = st.lnkscan.tasks.lock().unwrap();
    let before = list.len();
    list.retain(|t| t.status == "running" || t.status == "queued");
    Json(json!({ "cleared": before - list.len() }))
}

async fn lnk_get_settings(State(st): State<AppState>) -> Json<Value> {
    Json(json!(st.lnkscan.load_config()))
}

async fn lnk_put_settings(
    State(st): State<AppState>,
    Json(cfg): Json<LnkScanConfig>,
) -> Json<Value> {
    Json(json!(st.lnkscan.save_config(&cfg)))
}

fn build_auth_status_json(st: &AppState, browser_override: Option<&str>) -> Value {
    let cfg = st.lnkscan.load_config();
    let browsers = cdp::list_chromium_browsers();
    let configured = if cfg.auth_browser.trim().is_empty() {
        "auto".to_string()
    } else {
        cfg.auth_browser.clone()
    };
    let req_b = browser_override
        .filter(|b| !b.is_empty() && *b != "auto")
        .or_else(|| {
            if configured != "auto" {
                Some(configured.as_str())
            } else {
                None
            }
        });
    let chosen = req_b
        .and_then(|wanted| browsers.iter().find(|b| b.0 == wanted))
        .or_else(|| {
            // When auto, prioritize whichever installed browser already has a saved login profile
            browsers.iter().find(|b| {
                let d = paths().data_dir.join(format!("lnkscan_profile_{}", b.0));
                d.is_dir() && get_dir_size_bytes(&d) > 4096
            })
        })
        .or_else(|| browsers.first());
    let (sel_id, sel_name, browser_available) = match chosen {
        Some((id, name, _)) => (*id, *name, true),
        None => ("chrome", "Google Chrome", false),
    };

    let avail_list: Vec<Value> = browsers
        .iter()
        .map(|(id, name, _)| {
            let dir = paths().data_dir.join(format!("lnkscan_profile_{}", id));
            let bytes = get_dir_size_bytes(&dir);
            let has_profile = bytes > 4096;
            let login_open = st.lnkscan.is_auth_browser_open(id);
            let size_mb = ((bytes as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0;
            json!({
                "id": id,
                "name": name,
                "has_profile": has_profile,
                "login_open": login_open,
                "size_mb": size_mb,
                "path": dir.to_string_lossy(),
            })
        })
        .collect();

    let sel_dir = paths().data_dir.join(format!("lnkscan_profile_{}", sel_id));
    let sel_bytes = get_dir_size_bytes(&sel_dir);
    let sel_mb = ((sel_bytes as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0;
    let has_profile = sel_bytes > 4096;
    let login_open = st.lnkscan.is_auth_browser_open(sel_id);

    json!({
        "ok": true,
        "has_profile": has_profile,
        "login_open": login_open,
        "size_mb": sel_mb,
        "selected_browser": sel_id,
        "selected_browser_name": sel_name,
        "configured_browser": configured,
        "browser_available": browser_available,
        "path": sel_dir.to_string_lossy(),
        "available_browsers": avail_list,
    })
}

async fn lnk_auth_status(State(st): State<AppState>, Query(q): Query<BrowserQuery>) -> Json<Value> {
    Json(build_auth_status_json(&st, q.browser.as_deref()))
}

async fn lnk_auth_open(State(st): State<AppState>, Json(p): Json<OpenAuthPayload>) -> Response {
    let browsers = cdp::list_chromium_browsers();
    let cfg = st.lnkscan.load_config();
    let picked = p
        .browser
        .as_deref()
        .filter(|b| !b.is_empty() && *b != "auto")
        .or_else(|| {
            if !cfg.auth_browser.is_empty() && cfg.auth_browser != "auto" {
                Some(cfg.auth_browser.as_str())
            } else {
                None
            }
        })
        .and_then(|wanted| browsers.iter().find(|b| b.0 == wanted))
        .or_else(|| browsers.first());
    let Some((id, name, exe)) = picked else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": "Không tìm thấy Chrome, Edge, Brave hoặc Cốc Cốc trên máy." })),
        )
            .into_response();
    };
    let profile_dir = paths().data_dir.join(format!("lnkscan_profile_{}", id));
    let _ = fs::create_dir_all(&profile_dir);
    let spawn = std::process::Command::new(exe)
        .args([
            &format!("--user-data-dir={}", profile_dir.display()),
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            &p.url,
        ])
        .spawn();
    match spawn {
        Ok(child) => {
            st.lnkscan
                .auth_children
                .lock()
                .unwrap()
                .insert(id.to_string(), child);
            // Return COMPLETE auth status JSON so UI never wipes browser pills or status!
            Json(build_auth_status_json(&st, Some(id))).into_response()
        }
        Err(e) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": format!("Không mở được {}: {}", name, e) })),
        )
            .into_response(),
    }
}

async fn lnk_auth_delete(
    State(st): State<AppState>,
    Query(q): Query<BrowserQuery>,
) -> Json<Value> {
    let id = q.browser.as_deref().unwrap_or("chrome");
    if st.lnkscan.is_auth_browser_open(id) {
        return Json(json!({
            "ok": false,
            "detail": "Hãy đóng cửa sổ trình duyệt đăng nhập trước khi xóa hồ sơ."
        }));
    }
    let dir = paths().data_dir.join(format!("lnkscan_profile_{}", id));
    if dir.is_dir() {
        let _ = fs::remove_dir_all(&dir);
    }
    Json(json!({ "ok": true, "browser": id }))
}

async fn lnk_open_folder(
    State(st): State<AppState>,
    Json(p): Json<OpenFolderPayload>,
) -> Json<Value> {
    let cfg = st.lnkscan.load_config();
    let mut target = p
        .path
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(&cfg.download_dir));
    if !target.exists() {
        target = PathBuf::from(&cfg.download_dir);
        let _ = fs::create_dir_all(&target);
    }
    let is_file = target.is_file();
    let _ = open_in_explorer(&target, is_file);
    Json(json!({ "ok": true, "path": target.to_string_lossy() }))
}

#[derive(Deserialize)]
struct PrefetchStartPayload {
    token: String,
    #[serde(default)]
    photo_indices: Option<Vec<usize>>,
}

#[derive(Deserialize)]
struct OptionalTokenQuery {
    #[serde(default)]
    token: String,
}

async fn lnk_prefetch_start(
    State(st): State<AppState>,
    Json(p): Json<PrefetchStartPayload>,
) -> Response {
    match st.lnkscan.start_prefetch(&p.token, p.photo_indices) {
        Ok(v) => Json(v).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_prefetch_status(
    State(st): State<AppState>,
    Query(q): Query<TokenQuery>,
) -> Json<Value> {
    Json(st.lnkscan.get_prefetch_status(&q.token))
}

async fn lnk_prefetch_cancel(
    State(st): State<AppState>,
    Json(p): Json<TokenQuery>,
) -> Json<Value> {
    Json(st.lnkscan.cancel_prefetch(&p.token))
}

async fn lnk_cache_clear(
    State(st): State<AppState>,
    Query(q): Query<OptionalTokenQuery>,
) -> Json<Value> {
    st.lnkscan.clear_token_cache(&q.token);
    Json(json!({ "ok": true, "token": q.token }))
}
