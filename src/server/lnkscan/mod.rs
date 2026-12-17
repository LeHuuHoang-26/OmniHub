//! Native Rust LnkScan module (/api/lnkscan/*):
//! HTML/Article/Markdown/Image/Video scanner, high-res image upgrader, live resolution/format
//! transcoder (`image` crate), Chromium auth profile manager, and async export queue.

pub mod cdp;

use crate::config::{atomic_write_json, get_dir_size_bytes};
use crate::paths::{default_downloads_subdir, find_deno, find_ytdlp, paths};
use crate::state::AppState;
use crate::win_sys::{open_in_explorer, CREATE_NO_WINDOW};
use axum::extract::{Query, State};
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use image::imageops::FilterType;
use image::{GenericImageView, ImageFormat};
use regex::Regex;
use scraper::{Html, Selector};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::Cursor;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use tokio::process::Command;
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
            download_dir: default_downloads_subdir("LnkScan").to_string_lossy().to_string(),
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

#[derive(Debug, Clone, Serialize)]
pub struct LnkPhotoItem {
    pub index: usize,
    pub url: String,
    pub alt: String,
    pub preview_url: String,
    pub full_url: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct LnkArticleData {
    pub title: String,
    pub author: String,
    pub site_name: String,
    pub word_count: usize,
    pub markdown: String,
    pub next_chapter_url: String,
    pub is_article: bool,
}

#[derive(Debug, Clone)]
pub struct ScannedEntry {
    pub token: String,
    pub url: String,
    pub host: String,
    pub title: String,
    pub kind: String,
    pub thumb_url: String,
    pub photos: Vec<LnkPhotoItem>,
    pub videos: Vec<String>,
    pub article: Option<LnkArticleData>,
}

#[derive(Debug, Clone, Serialize)]
pub struct LnkTask {
    pub id: String,
    pub target: String,
    pub title: String,
    pub url: String,
    pub status: String,
    pub progress: f64,
    pub output_paths: Vec<String>,
    pub error: String,
}

pub struct LnkScanState {
    config_path: PathBuf,
    rules_path: PathBuf,
    http: reqwest::Client,
    tokens: Mutex<HashMap<String, ScannedEntry>>,
    media_cache: Mutex<HashMap<String, (Vec<u8>, String)>>,
    tasks: Arc<Mutex<Vec<LnkTask>>>,
}

impl LnkScanState {
    pub fn new() -> Self {
        let p = paths();
        let http = reqwest::Client::builder()
            .user_agent("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
            .timeout(std::time::Duration::from_secs(25))
            .build()
            .unwrap_or_default();
        Self {
            config_path: p.data_dir.join("lnkscan_config.json"),
            rules_path: p.data_dir.join("lnkscan_domain_rules.json"),
            http,
            tokens: Mutex::new(HashMap::new()),
            media_cache: Mutex::new(HashMap::new()),
            tasks: Arc::new(Mutex::new(Vec::new())),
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
    }

    pub fn active_job_count(&self) -> usize {
        self.tasks
            .lock()
            .unwrap()
            .iter()
            .filter(|t| t.status == "running" || t.status == "queued")
            .count()
    }

    pub async fn scan_text(
        &self,
        text: &str,
        deep_scan: bool,
        use_auth_profile: Option<bool>,
        max_images: usize,
    ) -> Result<Value, String> {
        let url_re = Regex::new(r"https?://[^\s<>]+").unwrap();
        let mut urls: Vec<String> = Vec::new();
        let mut seen = HashSet::new();
        for m in url_re.find_iter(text) {
            let u = m.as_str().trim_end_matches(|c| matches!(c, ')' | ']' | ',' | '.')).to_string();
            if seen.insert(u.clone()) {
                urls.push(u);
                if urls.len() >= 15 {
                    break;
                }
            }
        }
        if urls.is_empty() {
            return Err("Không tìm thấy đường dẫn hợp lệ (bắt đầu bằng http:// hoặc https://).".to_string());
        }

        let cfg = self.load_config();
        let eff_auth = use_auth_profile.unwrap_or(cfg.use_auth_profile);
        let eff_browser = cfg.auth_browser.clone();

        let mut items = Vec::new();
        for url in urls {
            match self
                .scan_single_url(&url, deep_scan, eff_auth, &eff_browser, max_images)
                .await
            {
                Ok(item_json) => items.push(item_json),
                Err(err) => {
                    items.push(json!({
                        "url": url,
                        "ok": false,
                        "error": err,
                        "photos": [],
                        "videos": [],
                    }));
                }
            }
        }
        Ok(json!({ "items": items, "count": items.len() }))
    }

    async fn scan_single_url(
        &self,
        raw_url: &str,
        deep_scan: bool,
        use_auth_profile: bool,
        preferred_browser: &str,
        max_images: usize,
    ) -> Result<Value, String> {
        let parsed = Url::parse(raw_url).map_err(|e| format!("URL không hợp lệ: {}", e))?;
        let host = parsed.host_str().unwrap_or("").to_lowercase();
        let token = uuid::Uuid::new_v4().simple().to_string()[..12].to_string();

        if deep_scan {
            let deep = cdp::deep_scan_url(
                raw_url,
                use_auth_profile,
                Some(preferred_browser),
                max_images,
                false,
            )
            .await?;
            let (mut entry, _) = extract_from_html(&token, &parsed, &host, &deep.html, max_images);
            if !deep.title.trim().is_empty() {
                entry.title = deep.title;
            }
            let mut seen: HashSet<String> = entry.photos.iter().map(|p| p.url.clone()).collect();
            for u in deep.extra_image_urls {
                if entry.photos.len() >= max_images {
                    break;
                }
                if seen.insert(u.clone()) {
                    let idx = entry.photos.len();
                    entry.photos.push(LnkPhotoItem {
                        index: idx,
                        url: u,
                        alt: String::new(),
                        preview_url: format!("/api/lnkscan/media?token={}&kind=photo&idx={}&size=thumb", token, idx),
                        full_url: format!("/api/lnkscan/media?token={}&kind=photo&idx={}&size=full", token, idx),
                    });
                }
            }
            if entry.thumb_url.is_empty() {
                if let Some(first) = entry.photos.first() {
                    entry.thumb_url = first.url.clone();
                }
            }
            let res = serialize_scanned(&entry);
            self.tokens.lock().unwrap().insert(token, entry);
            return Ok(res);
        }

        let resp = self
            .http
            .get(raw_url)
            .send()
            .await
            .map_err(|e| format!("Không truy cập được trang: {}", e))?;
        let final_url = resp.url().clone();
        let ctype = resp
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_lowercase();

        // Direct image URL
        if ctype.starts_with("image/") {
            let photo = LnkPhotoItem {
                index: 0,
                url: final_url.to_string(),
                alt: "Image".to_string(),
                preview_url: format!("/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb", token),
                full_url: format!("/api/lnkscan/media?token={}&kind=photo&idx=0&size=full", token),
            };
            let entry = ScannedEntry {
                token: token.clone(),
                url: final_url.to_string(),
                host: host.clone(),
                title: final_url.path().rsplit('/').next().unwrap_or("Image").to_string(),
                kind: "image".to_string(),
                thumb_url: final_url.to_string(),
                photos: vec![photo.clone()],
                videos: Vec::new(),
                article: None,
            };
            let res = serialize_scanned(&entry);
            self.tokens.lock().unwrap().insert(token, entry);
            return Ok(res);
        }

        let html_text = resp
            .text()
            .await
            .map_err(|e| format!("Không đọc được HTML: {}", e))?;

        let (entry, res) = extract_from_html(&token, &final_url, &host, &html_text, max_images);
        self.tokens.lock().unwrap().insert(token, entry);
        Ok(res)
    }

    pub async fn fetch_media(
        &self,
        token: &str,
        kind: &str,
        idx: usize,
        size: &str,
        quality: &str,
        fmt: &str,
    ) -> Option<(Vec<u8>, String)> {
        let img_url = {
            let map = self.tokens.lock().unwrap();
            let entry = map.get(token)?;
            if kind == "thumb" {
                if !entry.thumb_url.is_empty() {
                    entry.thumb_url.clone()
                } else {
                    entry.photos.first()?.url.clone()
                }
            } else {
                entry.photos.get(idx)?.url.clone()
            }
        };

        let cache_key = format!("{}|{}|{}|{}", img_url, size, quality, fmt);
        let cached_final = self.media_cache.lock().unwrap().get(&cache_key).cloned();
        if let Some(hit) = cached_final {
            return Some(hit);
        }

        let raw_key = format!("RAW|{}", img_url);
        let cached_raw = self.media_cache.lock().unwrap().get(&raw_key).cloned();
        let (raw_bytes, raw_mime) = if let Some(hit) = cached_raw {
            hit
        } else {
            let resp = self.http.get(&img_url).send().await.ok()?;
            if !resp.status().is_success() {
                return None;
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
            let bytes = resp.bytes().await.ok()?.to_vec();
            let mut mc = self.media_cache.lock().unwrap();
            if mc.len() > 80 {
                mc.clear();
            }
            mc.insert(raw_key, (bytes.clone(), mime.clone()));
            (bytes, mime)
        };

        let size_s = size.to_string();
        let quality_s = quality.to_string();
        let fmt_s = fmt.to_string();
        let (out_bytes, out_mime) = tokio::task::spawn_blocking(move || {
            transform_image_bytes(raw_bytes, raw_mime, &size_s, &quality_s, &fmt_s)
        })
        .await
        .ok()?;

        let mut mc = self.media_cache.lock().unwrap();
        if mc.len() > 80 {
            mc.clear();
        }
        mc.insert(cache_key, (out_bytes.clone(), out_mime.clone()));
        Some((out_bytes, out_mime))
    }

    pub fn enqueue_export(
        &self,
        token: &str,
        url: &str,
        target: &str,
        formats: Vec<String>,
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
            output_paths: Vec::new(),
            error: String::new(),
        };
        self.tasks.lock().unwrap().insert(0, task.clone());

        let tasks_arc = self.tasks.clone();
        let http = self.http.clone();
        let img_q = image_quality.unwrap_or(cfg.image_quality.clone());
        let img_f = image_format.unwrap_or(cfg.image_format.clone());
        let out_dir = PathBuf::from(&cfg.download_dir);
        let target_s = target.to_string();
        let tid = task_id.clone();

        tokio::spawn(async move {
            let _ = fs::create_dir_all(&out_dir);
            set_task_status(&tasks_arc, &tid, "running", 10.0, None, None);

            let safe_title: String = title
                .chars()
                .map(|c| if c.is_alphanumeric() || c == ' ' || c == '-' || c == '_' { c } else { '_' })
                .take(64)
                .collect::<String>()
                .trim()
                .to_string();
            let base_name = if safe_title.is_empty() { "lnkscan_item".to_string() } else { safe_title };

            let result: Result<Vec<String>, String> = match target_s.as_str() {
                "article" => {
                    let mut saved = Vec::new();
                    if let Some(art) = entry.as_ref().and_then(|e| e.article.as_ref()) {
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
                                            let (ch_entry, _) = extract_from_html("ch", &fu, &h, &ht, 100);
                                            if let Some(ca) = ch_entry.article {
                                                full_md.push_str("\n\n---\n\n");
                                                full_md.push_str(&ca.markdown);
                                                next_u = ca.next_chapter_url;
                                                set_task_status(
                                                    &tasks_arc,
                                                    &tid,
                                                    "running",
                                                    10.0 + 80.0 * (ch_i as f64 / max_ch as f64),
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
                        if formats.is_empty() || formats.iter().any(|f| f == "md") {
                            let md_path = out_dir.join(format!("{}.md", base_name));
                            fs::write(&md_path, &full_md)
                                .map_err(|e| format!("Lỗi lưu Markdown: {}", e))
                                .map(|_| saved.push(md_path.to_string_lossy().to_string()))
                                .map(|_| saved)
                        } else {
                            Ok(saved)
                        }
                    } else {
                        Err("Không có nội dung bài viết để xuất.".to_string())
                    }
                }
                "images" => {
                    let photos = entry.as_ref().map(|e| e.photos.clone()).unwrap_or_default();
                    let chosen: Vec<LnkPhotoItem> = if let Some(ref idxs) = photo_indices {
                        let set: HashSet<usize> = idxs.iter().copied().collect();
                        photos.into_iter().filter(|p| set.contains(&p.index)).collect()
                    } else {
                        photos
                    };
                    if chosen.is_empty() {
                        Err("Không có ảnh nào để tải.".to_string())
                    } else {
                        let img_dir = out_dir.join(&base_name);
                        let _ = fs::create_dir_all(&img_dir);
                        let mut saved = Vec::new();
                        let total = chosen.len() as f64;
                        for (i, p) in chosen.iter().enumerate() {
                            if let Ok(resp) = http.get(&p.url).send().await {
                                if resp.status().is_success() {
                                    let mime = resp
                                        .headers()
                                        .get(header::CONTENT_TYPE)
                                        .and_then(|v| v.to_str().ok())
                                        .unwrap_or("image/jpeg")
                                        .to_string();
                                    if let Ok(raw) = resp.bytes().await {
                                        let q_c = img_q.clone();
                                        let f_c = img_f.clone();
                                        if let Ok((bytes, out_mime)) = tokio::task::spawn_blocking(move || {
                                            transform_image_bytes(raw.to_vec(), mime, "full", &q_c, &f_c)
                                        })
                                        .await
                                        {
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
                                    }
                                }
                            }
                            set_task_status(&tasks_arc, &tid, "running", 10.0 + 85.0 * ((i + 1) as f64 / total), None, None);
                        }
                        Ok(saved)
                    }
                }
                "video" => {
                    let ytdlp_path = match find_ytdlp() {
                        Some(p) => Ok(p),
                        None => {
                            set_task_status(&tasks_arc, &tid, "running", 15.0, None, None);
                            ensure_ytdlp_downloaded(&http).await
                        }
                    };
                    match ytdlp_path {
                        Ok(ytdlp) => {
                            let mut cmd = Command::new(ytdlp);
                            cmd.args([
                                "--no-playlist",
                                "-o",
                                &out_dir.join("%(title).80s.%(ext)s").to_string_lossy(),
                                &eff_url,
                            ])
                            .creation_flags(CREATE_NO_WINDOW);
                            if let Some(deno) = find_deno() {
                                if let Some(d) = deno.parent() {
                                    let cp = std::env::var("PATH").unwrap_or_default();
                                    cmd.env("PATH", format!("{};{}", d.display(), cp));
                                }
                            }
                            match cmd.output().await {
                                Ok(o) if o.status.success() => Ok(vec![out_dir.to_string_lossy().to_string()]),
                                Ok(o) => Err(String::from_utf8_lossy(&o.stderr).trim().to_string()),
                                Err(e) => Err(format!("Không chạy được yt-dlp: {}", e)),
                            }
                        }
                        Err(e) => Err(e),
                    }
                }
                _ => Err("Loại xuất không hỗ trợ.".to_string()),
            };

            match result {
                Ok(paths_out) => set_task_status(&tasks_arc, &tid, "done", 100.0, Some(paths_out), None),
                Err(err) => set_task_status(&tasks_arc, &tid, "error", 0.0, None, Some(err)),
            }
        });

        Ok(json!({ "ok": true, "task": task }))
    }
}

fn set_task_status(
    tasks: &Arc<Mutex<Vec<LnkTask>>>,
    id: &str,
    status: &str,
    progress: f64,
    outputs: Option<Vec<String>>,
    err: Option<String>,
) {
    if let Ok(mut list) = tasks.lock() {
        if let Some(t) = list.iter_mut().find(|x| x.id == id) {
            t.status = status.to_string();
            t.progress = progress;
            if let Some(o) = outputs {
                t.output_paths = o;
            }
            if let Some(e) = err {
                t.error = e;
            }
        }
    }
}

fn extract_from_html(
    token: &str,
    base_url: &Url,
    host: &str,
    html_text: &str,
    max_images: usize,
) -> (ScannedEntry, Value) {
    let doc = Html::parse_document(html_text);
    let title = doc
        .select(&Selector::parse("meta[property='og:title']").unwrap())
        .next()
        .and_then(|el| el.value().attr("content"))
        .or_else(|| doc.select(&Selector::parse("title").unwrap()).next().map(|_| ""))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| {
            doc.select(&Selector::parse("title").unwrap())
                .next()
                .map(|el| el.text().collect::<String>().trim().to_string())
                .unwrap_or_else(|| host.to_string())
        });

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
        .unwrap_or_default();

    // Extract images
    let mut photos = Vec::new();
    let mut seen_img = HashSet::new();
    if let Ok(img_sel) = Selector::parse("img") {
        for el in doc.select(&img_sel) {
            let raw_src = el
                .value()
                .attr("data-original")
                .or_else(|| el.value().attr("data-src"))
                .or_else(|| el.value().attr("src"))
                .unwrap_or("")
                .trim();
            if raw_src.is_empty() || raw_src.starts_with("data:") {
                continue;
            }
            if let Ok(abs) = base_url.join(raw_src) {
                let u = abs.to_string();
                if seen_img.insert(u.clone()) {
                    let idx = photos.len();
                    photos.push(LnkPhotoItem {
                        index: idx,
                        url: u,
                        alt: el.value().attr("alt").unwrap_or("").trim().to_string(),
                        preview_url: format!("/api/lnkscan/media?token={}&kind=photo&idx={}&size=thumb", token, idx),
                        full_url: format!("/api/lnkscan/media?token={}&kind=photo&idx={}&size=full", token, idx),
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
            preview_url: format!("/api/lnkscan/media?token={}&kind=photo&idx=0&size=thumb", token),
            full_url: format!("/api/lnkscan/media?token={}&kind=photo&idx=0&size=full", token),
        });
    }

    // Extract embedded videos
    let mut videos = Vec::new();
    if host.contains("youtube.com") || host.contains("youtu.be") || host.contains("tiktok.com") {
        videos.push(base_url.to_string());
    }
    if let Ok(vid_sel) = Selector::parse("video[src], video source[src]") {
        for el in doc.select(&vid_sel) {
            if let Some(src) = el.value().attr("src") {
                if let Ok(abs) = base_url.join(src) {
                    videos.push(abs.to_string());
                }
            }
        }
    }

    // Extract readable article markdown
    let mut md_lines = vec![format!("# {}", title), String::new()];
    let container_sel = Selector::parse("article, main, .chapter-c, #chapter-c, body").unwrap();
    let p_sel = Selector::parse("h1, h2, h3, p, pre, li").unwrap();
    let mut word_count = 0usize;
    if let Some(root) = doc.select(&container_sel).next() {
        for el in root.select(&p_sel) {
            let txt = el.text().collect::<String>();
            let clean = txt.split_whitespace().collect::<Vec<_>>().join(" ");
            if clean.len() < 4 {
                continue;
            }
            word_count += clean.split_whitespace().count();
            match el.value().name() {
                "h1" => md_lines.push(format!("# {}\n", clean)),
                "h2" => md_lines.push(format!("## {}\n", clean)),
                "h3" => md_lines.push(format!("### {}\n", clean)),
                "pre" => md_lines.push(format!("```\n{}\n```\n", txt.trim())),
                "li" => md_lines.push(format!("- {}", clean)),
                _ => md_lines.push(format!("{}\n", clean)),
            }
        }
    }

    let next_chapter_url = doc
        .select(&Selector::parse("a[rel='next']").unwrap())
        .next()
        .and_then(|el| el.value().attr("href"))
        .and_then(|h| base_url.join(h).ok())
        .map(|u| u.to_string())
        .unwrap_or_default();

    let is_article = word_count >= 35;
    let article = if is_article {
        Some(LnkArticleData {
            title: title.clone(),
            author: String::new(),
            site_name: site_name.clone(),
            word_count,
            markdown: md_lines.join("\n"),
            next_chapter_url,
            is_article: true,
        })
    } else {
        None
    };

    let thumb = if !og_image.is_empty() {
        og_image
    } else {
        photos.first().map(|p| p.url.clone()).unwrap_or_default()
    };

    let entry = ScannedEntry {
        token: token.to_string(),
        url: base_url.to_string(),
        host: host.to_string(),
        title,
        kind: if !videos.is_empty() {
            "video"
        } else if is_article {
            "article"
        } else {
            "images"
        }
        .to_string(),
        thumb_url: thumb,
        photos,
        videos,
        article,
    };
    let json_val = serialize_scanned(&entry);
    (entry, json_val)
}

fn serialize_scanned(e: &ScannedEntry) -> Value {
    json!({
        "ok": true,
        "token": e.token,
        "url": e.url,
        "host": e.host,
        "title": e.title,
        "kind": e.kind,
        "thumb_url": format!("/api/lnkscan/media?token={}&kind=thumb", e.token),
        "photo_count": e.photos.len(),
        "photos": e.photos,
        "video_count": e.videos.len(),
        "videos": e.videos,
        "has_article": e.article.is_some(),
        "article": e.article.as_ref().map(|a| json!({
            "title": a.title,
            "site_name": a.site_name,
            "word_count": a.word_count,
            "has_next_chapter": !a.next_chapter_url.is_empty(),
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

fn find_chromium_browsers() -> Vec<(&'static str, &'static str, PathBuf)> {
    let local = std::env::var("LOCALAPPDATA").unwrap_or_default();
    let pf = std::env::var("ProgramFiles").unwrap_or_else(|_| r"C:\Program Files".to_string());
    let pf86 = std::env::var("ProgramFiles(x86)").unwrap_or_else(|_| r"C:\Program Files (x86)".to_string());

    let defs = [
        ("chrome", "Google Chrome", vec![
            format!(r"{}\Google\Chrome\Application\chrome.exe", pf),
            format!(r"{}\Google\Chrome\Application\chrome.exe", pf86),
            format!(r"{}\Google\Chrome\Application\chrome.exe", local),
        ]),
        ("edge", "Microsoft Edge", vec![
            format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf86),
            format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf),
        ]),
        ("coccoc", "Cốc Cốc", vec![
            format!(r"{}\CocCoc\Browser\Application\browser.exe", local),
            format!(r"{}\CocCoc\Browser\Application\browser.exe", pf),
        ]),
    ];

    let mut out = Vec::new();
    for (id, label, cands) in defs {
        for c in cands {
            let p = PathBuf::from(c);
            if p.is_file() {
                out.push((id, label, p));
                break;
            }
        }
    }
    out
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
        .route("/api/lnkscan/tasks", get(lnk_tasks))
        .route("/api/lnkscan/tasks/clear", post(lnk_clear_tasks))
        .route("/api/lnkscan/settings", get(lnk_get_settings).put(lnk_put_settings))
        .route("/api/lnkscan/auth-profile", get(lnk_auth_status).delete(lnk_auth_delete))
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
fn def_thumb() -> String { "thumb".to_string() }
fn def_full() -> String { "full".to_string() }
fn def_orig() -> String { "original".to_string() }

#[derive(Deserialize)]
struct TokenQuery {
    token: String,
}
#[derive(Deserialize)]
struct HostQuery {
    host: String,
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
    image_quality: Option<String>,
    image_format: Option<String>,
    #[serde(default = "def_one")]
    chapter_count: usize,
    photo_indices: Option<Vec<usize>>,
}
fn def_art() -> String { "article".to_string() }
fn def_one() -> usize { 1 }

#[derive(Deserialize)]
struct OpenAuthPayload {
    #[serde(default = "def_pikpak")]
    url: String,
    browser: Option<String>,
}
fn def_pikpak() -> String { "https://mypikpak.com".to_string() }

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
        .scan_text(&p.text, p.deep_scan, p.use_auth_profile, p.max_images.clamp(20, 1500))
        .await
    {
        Ok(v) => Json(v).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_media(State(st): State<AppState>, Query(q): Query<MediaQuery>) -> Response {
    match st
        .lnkscan
        .fetch_media(&q.token, &q.kind, q.idx, &q.size, &q.quality, &q.fmt)
        .await
    {
        Some((bytes, mime)) => (
            [
                (header::CONTENT_TYPE, mime),
                (header::CACHE_CONTROL, "private, max-age=1800".to_string()),
            ],
            bytes,
        )
            .into_response(),
        None => (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy ảnh xem trước." }))).into_response(),
    }
}

async fn lnk_article(State(st): State<AppState>, Query(q): Query<TokenQuery>) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&q.token).cloned();
    if let Some(art) = entry.and_then(|e| e.article) {
        Json(json!({
            "title": art.title,
            "author": art.author,
            "site_name": art.site_name,
            "word_count": art.word_count,
            "markdown": art.markdown,
            "has_next_chapter": !art.next_chapter_url.is_empty(),
        }))
        .into_response()
    } else {
        (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy nội dung bài viết." }))).into_response()
    }
}

async fn lnk_summarize(
    State(st): State<AppState>,
    Json(p): Json<TokenQuery>,
) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&p.token).cloned();
    let Some(art) = entry.and_then(|e| e.article) else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy bài viết để tóm tắt." }))).into_response();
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
        Ok(summary) => Json(json!({ "ok": true, "summary": summary, "title": art.title })).into_response(),
        Err(e) => (StatusCode::SERVICE_UNAVAILABLE, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn lnk_visual_pick(
    State(st): State<AppState>,
    Json(p): Json<TokenQuery>,
) -> Response {
    let entry = st.lnkscan.tokens.lock().unwrap().get(&p.token).cloned();
    let Some(e) = entry else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Phiên quét không tồn tại." }))).into_response();
    };
    let cfg = st.lnkscan.load_config();
    match cdp::deep_scan_url(&e.url, cfg.use_auth_profile, Some(&cfg.auth_browser), 50, true).await {
        Ok(deep) => {
            if let Some(png) = deep.screenshot_png {
                let (w, h) = image::load_from_memory(&png)
                    .map(|im| im.dimensions())
                    .unwrap_or((1280, 1800));
                use base64::Engine;
                let data_url = format!(
                    "data:image/png;base64,{}",
                    base64::engine::general_purpose::STANDARD.encode(&png)
                );
                Json(json!({
                    "ok": true,
                    "token": p.token,
                    "url": e.url,
                    "width": w,
                    "height": h,
                    "screenshot": data_url,
                }))
                .into_response()
            } else {
                (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({ "detail": "Không chụp được ảnh trang web." }))).into_response()
            }
        }
        Err(err) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": err }))).into_response(),
    }
}

async fn lnk_apply_region() -> Json<Value> {
    Json(json!({ "ok": true }))
}

async fn lnk_delete_rule(State(st): State<AppState>, Query(q): Query<HostQuery>) -> Json<Value> {
    let mut rules: HashMap<String, Value> = fs::read_to_string(&st.lnkscan.rules_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default();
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

async fn lnk_auth_status(Query(q): Query<BrowserQuery>) -> Json<Value> {
    let browsers = find_chromium_browsers();
    let selected = q
        .browser
        .as_deref()
        .filter(|b| !b.is_empty() && *b != "auto")
        .unwrap_or_else(|| browsers.first().map(|x| x.0).unwrap_or("chrome"));
    let list: Vec<Value> = browsers
        .iter()
        .map(|(id, name, _)| {
            let dir = paths().data_dir.join(format!("lnkscan_profile_{}", id));
            let bytes = get_dir_size_bytes(&dir);
            json!({
                "id": id,
                "name": name,
                "saved": bytes > 4096,
                "size_mb": ((bytes as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0,
                "profile_dir": dir.to_string_lossy(),
            })
        })
        .collect();
    let sel_dir = paths().data_dir.join(format!("lnkscan_profile_{}", selected));
    let sel_mb = ((get_dir_size_bytes(&sel_dir) as f64 / (1024.0 * 1024.0)) * 10.0).round() / 10.0;
    Json(json!({
        "browser": selected,
        "profile_dir": sel_dir.to_string_lossy(),
        "saved": sel_mb > 0.0,
        "size_mb": sel_mb,
        "browsers": list,
    }))
}

async fn lnk_auth_open(Json(p): Json<OpenAuthPayload>) -> Response {
    let browsers = find_chromium_browsers();
    let picked = p
        .browser
        .as_deref()
        .and_then(|wanted| browsers.iter().find(|b| b.0 == wanted))
        .or_else(|| browsers.first());
    let Some((id, name, exe)) = picked else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": "Không tìm thấy Chrome, Edge hoặc Cốc Cốc trên máy." })),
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
            &p.url,
        ])
        .spawn();
    match spawn {
        Ok(_) => Json(json!({
            "ok": true,
            "browser": id,
            "name": name,
            "profile_dir": profile_dir.to_string_lossy(),
        }))
        .into_response(),
        Err(e) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": format!("Không mở được {}: {}", name, e) })),
        )
            .into_response(),
    }
}

async fn lnk_auth_delete(Query(q): Query<BrowserQuery>) -> Json<Value> {
    let id = q.browser.as_deref().unwrap_or("chrome");
    let dir = paths().data_dir.join(format!("lnkscan_profile_{}", id));
    if dir.is_dir() {
        let _ = fs::remove_dir_all(&dir);
    }
    Json(json!({ "ok": true, "browser": id }))
}

async fn lnk_open_folder(State(st): State<AppState>, Json(p): Json<OpenFolderPayload>) -> Json<Value> {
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
