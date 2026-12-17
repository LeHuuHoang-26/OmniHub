//! Lightweight Chromium DevTools Protocol (CDP) deep-scan helper for LnkScan.
//! - Launches Chrome/Edge/Brave/CocCoc in `--headless=new` with optional saved auth profile
//! - Intercepts Network API JSON (PikPak share/files, SPA galleries) & direct video streams
//! - Scrolls both `window` AND inner virtualized scroll containers (PikPak, Drive, FB)
//! - Exports session cookies via `Network.getAllCookies` for authenticated media/yt-dlp fetches
//! - Harvests granular paragraph & `<br>`-separated text-line blocks via `Range.getBoundingClientRect()`
//!   at `deviceScaleFactor: 1` for 1:1 Visual Region Picker alignment.

use crate::config::get_dir_size_bytes;
use crate::paths::paths;
use crate::win_sys::{create_child_job_for_pid, kill_pid, CREATE_NO_WINDOW};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};
use tokio::process::Command;
use tokio_tungstenite::tungstenite::Message as WsMsg;
use url::Url;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VisualBlock {
    pub id: usize,
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
    pub tag: String,
    pub selector: String,
    pub text: String,
    #[serde(default)]
    pub full_text: String,
    #[serde(default)]
    pub word_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CdpImageItem {
    pub url: String,
    #[serde(default)]
    pub thumb_url: String,
    #[serde(default)]
    pub width: u32,
    #[serde(default)]
    pub height: u32,
    #[serde(default)]
    pub size_bytes: u64,
    #[serde(default)]
    pub alt: String,
    #[serde(default)]
    pub file_id: String,
    #[serde(default)]
    pub is_thumbnail_only: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CdpVideoItem {
    pub url: String,
    #[serde(default)]
    pub hd_url: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub duration: Option<f64>,
    #[serde(default)]
    pub thumbnail: String,
    #[serde(default)]
    pub width: u32,
    #[serde(default)]
    pub height: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CdpCookie {
    pub name: String,
    pub value: String,
    pub domain: String,
    pub path: String,
    #[serde(default)]
    pub secure: bool,
    #[serde(default)]
    pub http_only: bool,
    #[serde(default)]
    pub expires: f64,
}

pub struct DeepScanResult {
    pub html: String,
    pub extra_images: Vec<CdpImageItem>,
    pub api_images: Vec<CdpImageItem>,
    pub videos: Vec<CdpVideoItem>,
    pub cookies: Vec<CdpCookie>,
    pub auth_headers: HashMap<String, String>,
    pub auth_detected: bool,
    pub fullres_resolved_count: usize,
    pub has_thumbnail_only_items: bool,
    pub title: String,
    pub screenshot_png: Option<Vec<u8>>,
    pub page_width: u32,
    pub page_height: u32,
    pub blocks: Vec<VisualBlock>,
}

fn pick_free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .ok()
        .and_then(|l| l.local_addr().ok())
        .map(|a| a.port())
        .unwrap_or(19222)
}

pub fn list_chromium_browsers() -> Vec<(&'static str, &'static str, PathBuf)> {
    let local = std::env::var("LOCALAPPDATA").unwrap_or_default();
    let pf = std::env::var("ProgramFiles").unwrap_or_else(|_| r"C:\Program Files".to_string());
    let pf86 =
        std::env::var("ProgramFiles(x86)").unwrap_or_else(|_| r"C:\Program Files (x86)".to_string());

    let defs = [
        (
            "chrome",
            "Google Chrome",
            vec![
                format!(r"{}\Google\Chrome\Application\chrome.exe", pf),
                format!(r"{}\Google\Chrome\Application\chrome.exe", pf86),
                format!(r"{}\Google\Chrome\Application\chrome.exe", local),
            ],
        ),
        (
            "edge",
            "Microsoft Edge",
            vec![
                format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf86),
                format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf),
            ],
        ),
        (
            "brave",
            "Brave",
            vec![
                format!(r"{}\BraveSoftware\Brave-Browser\Application\brave.exe", pf),
                format!(
                    r"{}\BraveSoftware\Brave-Browser\Application\brave.exe",
                    local
                ),
            ],
        ),
        (
            "coccoc",
            "Cốc Cốc",
            vec![
                format!(r"{}\CocCoc\Browser\Application\browser.exe", local),
                format!(r"{}\CocCoc\Browser\Application\browser.exe", pf),
            ],
        ),
    ];

    let mut found = Vec::new();
    for (id, label, cands) in defs {
        for c in cands {
            let p = PathBuf::from(c);
            if p.is_file() {
                found.push((id, label, p));
                break;
            }
        }
    }
    found
}

pub fn find_chromium_exe(preferred: Option<&str>) -> Option<(&'static str, &'static str, PathBuf)> {
    let found = list_chromium_browsers();
    if let Some(pref) = preferred.filter(|s| !s.is_empty() && *s != "auto") {
        if let Some(hit) = found.iter().find(|b| b.0 == pref) {
            return Some(hit.clone());
        }
    }
    // When "auto", ALWAYS prioritize whichever browser actually has a saved login profile (> 4 KB)
    for b in &found {
        let dir = paths().data_dir.join(format!("lnkscan_profile_{}", b.0));
        if dir.is_dir() && get_dir_size_bytes(&dir) > 4096 {
            return Some(b.clone());
        }
    }
    found.into_iter().next()
}

/// Upgrade common CDN thumbnail URLs to full original resolution when `drill_down` is active.
pub(crate) fn upgrade_image_url_fullres(url: &str) -> String {
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if let Ok(mut parsed) = Url::parse(trimmed) {
        let host = parsed.host_str().unwrap_or("").to_lowercase();
        let path = parsed.path().to_string();

        // PikPak / Aliyun OSS thumbnail query (`?x-oss-process=image/resize...`)
        if let Some(q) = parsed.query() {
            if q.contains("x-oss-process=") {
                let kept: Vec<(String, String)> = parsed
                    .query_pairs()
                    .filter(|(k, _)| k != "x-oss-process")
                    .map(|(k, v)| (k.to_string(), v.to_string()))
                    .collect();
                if kept.is_empty() {
                    parsed.set_query(None);
                } else {
                    parsed.query_pairs_mut().clear().extend_pairs(kept);
                }
                return parsed.to_string();
            }
        }

        // Twitter / X (`pbs.twimg.com/media/...&name=small` -> `name=orig`)
        if host.contains("twimg.com") && path.contains("/media/") {
            let mut pairs: Vec<(String, String)> = parsed
                .query_pairs()
                .filter(|(k, _)| k != "name")
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect();
            pairs.push(("name".to_string(), "orig".to_string()));
            parsed.query_pairs_mut().clear().extend_pairs(pairs);
            return parsed.to_string();
        }

        // Google Photos / Blogger (`=w400-h300...` -> `=s0`)
        if (host.contains("googleusercontent.com") || host.contains("bp.blogspot.com"))
            && path.contains('=')
        {
            if let Some(idx) = path.rfind('=') {
                let new_path = format!("{}=s0", &path[..idx]);
                parsed.set_path(&new_path);
                return parsed.to_string();
            }
        }

        // WordPress resized suffix (`image-300x200.jpg` -> `image.jpg`)
        if let Ok(re) = regex::Regex::new(r"-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp))$") {
            if re.is_match(&path) {
                let upgraded = re.replace(&path, "$1").to_string();
                parsed.set_path(&upgraded);
                return parsed.to_string();
            }
        }
    }
    trimmed.to_string()
}

/// Format matching session cookies into an HTTP `Cookie` header value for `target_url`.
pub(crate) fn format_cookie_header(cookies: &[CdpCookie], target_url: &str) -> Option<String> {
    if cookies.is_empty() {
        return None;
    }
    let parsed = Url::parse(target_url).ok()?;
    let host = parsed.host_str()?.to_lowercase();
    let req_path = parsed.path();
    let is_https = parsed.scheme() == "https";

    let mut pairs: Vec<String> = Vec::new();
    let mut seen = HashSet::new();
    for c in cookies {
        if c.secure && !is_https {
            continue;
        }
        let dom = c.domain.trim_start_matches('.').to_lowercase();
        let host_ok = host == dom || host.ends_with(&format!(".{}", dom));
        if !host_ok {
            continue;
        }
        if !c.path.is_empty() && !req_path.starts_with(&c.path) {
            continue;
        }
        if seen.insert(c.name.clone()) {
            pairs.push(format!("{}={}", c.name, c.value));
        }
    }
    if pairs.is_empty() {
        None
    } else {
        Some(pairs.join("; "))
    }
}

/// Write CDP session cookies in Netscape `cookies.txt` format so `yt-dlp --cookies` can authenticate.
pub(crate) fn write_netscape_cookies(cookies: &[CdpCookie], dest: &Path) -> std::io::Result<()> {
    let mut out = String::from("# Netscape HTTP Cookie File\n");
    for c in cookies {
        let domain = if c.domain.starts_with('.') {
            c.domain.clone()
        } else {
            format!(".{}", c.domain)
        };
        let include_sub = if domain.starts_with('.') { "TRUE" } else { "FALSE" };
        let path = if c.path.is_empty() { "/" } else { &c.path };
        let secure = if c.secure { "TRUE" } else { "FALSE" };
        let exp = if c.expires > 0.0 {
            c.expires as i64
        } else {
            2_147_483_647
        };
        let name = c.name.replace(['\t', '\r', '\n'], "");
        let value = c.value.replace(['\t', '\r', '\n'], "");
        if name.is_empty() {
            continue;
        }
        out.push_str(&format!(
            "{}\t{}\t{}\t{}\t{}\t{}\t{}\n",
            domain, include_sub, path, secure, exp, name, value
        ));
    }
    fs::write(dest, out)
}

/// Parse PikPak / SPA cloud-drive JSON responses (`share/detail`, `drive/v1/files`, etc.)
/// into clean high-res images & playable videos (excluding all UI/marketing junk).
pub(crate) fn parse_media_api_json(
    api_url: &str,
    body_text: &str,
) -> (Vec<CdpImageItem>, Vec<CdpVideoItem>) {
    let mut images = Vec::new();
    let mut videos = Vec::new();
    let Ok(val) = serde_json::from_str::<Value>(body_text) else {
        return (images, videos);
    };

    let mut file_nodes: Vec<&Value> = Vec::new();
    // PikPak share/detail & drive/v1/files layouts
    if let Some(arr) = val.get("files").and_then(|v| v.as_array()) {
        file_nodes.extend(arr.iter());
    }
    if let Some(arr) = val
        .get("data")
        .and_then(|d| d.get("files"))
        .and_then(|v| v.as_array())
    {
        file_nodes.extend(arr.iter());
    }
    if let Some(arr) = val.get("items").and_then(|v| v.as_array()) {
        file_nodes.extend(arr.iter());
    }
    // Single file response (`drive/v1/files/<id>`)
    if file_nodes.is_empty()
        && (val.get("web_content_link").is_some()
            || val.get("medias").is_some()
            || val.get("thumbnail_link").is_some())
    {
        file_nodes.push(&val);
    }

    let is_pikpak = api_url.to_lowercase().contains("mypikpak")
        || api_url.to_lowercase().contains("pikpak");

    for f in file_nodes {
        let kind = f["kind"].as_str().unwrap_or("").to_lowercase();
        if kind.contains("folder") {
            continue;
        }
        let name = f["name"]
            .as_str()
            .or_else(|| f["title"].as_str())
            .unwrap_or("")
            .trim()
            .to_string();
        let name_lc = name.to_lowercase();
        let mime = f["mime_type"]
            .as_str()
            .or_else(|| f["mimeType"].as_str())
            .unwrap_or("")
            .to_lowercase();

        let web_link = f["web_content_link"]
            .as_str()
            .unwrap_or("")
            .trim()
            .to_string();
        let thumb_link = f["thumbnail_link"]
            .as_str()
            .unwrap_or("")
            .trim()
            .to_string();

        let is_video = mime.starts_with("video/")
            || [".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts"]
                .iter()
                .any(|ext| name_lc.ends_with(ext));
        let is_image = mime.starts_with("image/")
            || [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"]
                .iter()
                .any(|ext| name_lc.ends_with(ext));

        // Gather media variants from `medias[]` array (PikPak returns transcoded SD/HD & original URLs here)
        let mut best_hd = String::new();
        let mut best_hd_h = 0u32;
        let mut best_sd = String::new();
        let mut best_sd_h = 0u32;
        let mut media_w = 0u32;
        let mut media_h = 0u32;
        let mut media_dur: Option<f64> = None;

        if let Some(medias) = f.get("medias").and_then(|m| m.as_array()) {
            for m in medias {
                let u = m["link"]["url"]
                    .as_str()
                    .or_else(|| m["url"].as_str())
                    .unwrap_or("")
                    .trim();
                if !u.starts_with("http") {
                    continue;
                }
                let mw = m["video"]["width"].as_u64().unwrap_or(0) as u32;
                let mh = m["video"]["height"].as_u64().unwrap_or(0) as u32;
                if let Some(d) = m["video"]["duration"].as_f64() {
                    if d > 0.0 {
                        media_dur = Some(if d > 10_000.0 { d / 1000.0 } else { d });
                    }
                }
                if mh >= best_hd_h {
                    best_hd_h = mh;
                    best_hd = u.to_string();
                    if mw > media_w {
                        media_w = mw;
                    }
                    if mh > media_h {
                        media_h = mh;
                    }
                }
                if (mh > 0 && mh <= 720 && mh >= best_sd_h) || (best_sd.is_empty() && !u.contains(".m3u8")) {
                    best_sd_h = mh;
                    best_sd = u.to_string();
                }
            }
        }

        if is_video {
            let vmeta = &f["video_media_metadata"];
            let vw = vmeta["width"].as_u64().unwrap_or(media_w as u64) as u32;
            let vh = vmeta["height"].as_u64().unwrap_or(media_h as u64) as u32;
            let dur = vmeta["duration"]
                .as_f64()
                .or_else(|| vmeta["duration"].as_str().and_then(|s| s.parse::<f64>().ok()))
                .map(|d| if d > 10_000.0 { d / 1000.0 } else { d })
                .or(media_dur);

            let primary = if !best_sd.is_empty() {
                best_sd
            } else if !best_hd.is_empty() {
                best_hd.clone()
            } else if web_link.starts_with("http") {
                web_link.clone()
            } else {
                String::new()
            };
            let hd = if !best_hd.is_empty() && best_hd != primary {
                best_hd
            } else if web_link.starts_with("http") && web_link != primary {
                web_link
            } else {
                String::new()
            };

            if !primary.is_empty() {
                videos.push(CdpVideoItem {
                    url: primary,
                    hd_url: hd,
                    title: name,
                    duration: dur,
                    thumbnail: thumb_link,
                    width: vw,
                    height: vh,
                });
            }
        } else if is_image || (is_pikpak && !thumb_link.is_empty()) {
            let imeta = &f["image_media_metadata"];
            let iw = imeta["width"].as_u64().unwrap_or(media_w as u64) as u32;
            let ih = imeta["height"].as_u64().unwrap_or(media_h as u64) as u32;
            let size_bytes = f["size"]
                .as_u64()
                .or_else(|| f["size"].as_str().and_then(|s| s.parse::<u64>().ok()))
                .unwrap_or(0);
            let file_id = f["id"].as_str().unwrap_or("").trim().to_string();
            let has_real_fullres = web_link.starts_with("http") || !best_hd.is_empty();
            let best_img = if web_link.starts_with("http") {
                web_link
            } else if !best_hd.is_empty() {
                best_hd
            } else if thumb_link.starts_with("http") {
                upgrade_image_url_fullres(&thumb_link)
            } else {
                String::new()
            };
            if !best_img.is_empty() {
                images.push(CdpImageItem {
                    url: best_img,
                    thumb_url: thumb_link,
                    width: iw,
                    height: ih,
                    size_bytes,
                    alt: name,
                    file_id,
                    is_thumbnail_only: !has_real_fullres,
                });
            }
        }
    }

    (images, videos)
}

fn is_interesting_api_url(url: &str, mime: &str) -> bool {
    let u = url.to_lowercase();
    let m = mime.to_lowercase();
    if !m.contains("json") && !u.contains("/drive/v1/") {
        return false;
    }
    u.contains("mypikpak")
        || u.contains("pikpak")
        || u.contains("/drive/v1/share")
        || u.contains("/drive/v1/files")
        || u.contains("share/detail")
        || u.contains("file/list")
}

fn is_direct_video_network_url(url: &str, mime: &str) -> bool {
    let u = url.to_lowercase();
    let m = mime.to_lowercase();
    if !u.starts_with("http") {
        return false;
    }
    // Skip DASH/HLS small segments
    if u.contains(".ts?") || u.ends_with(".ts") || u.contains(".m4s") || u.contains("bytestart=") || u.contains("seg-") {
        return false;
    }
    if m.starts_with("video/") || m.contains("mpegurl") {
        return true;
    }
    let path_only = u.split('?').next().unwrap_or(&u);
    path_only.ends_with(".mp4")
        || path_only.ends_with(".webm")
        || path_only.ends_with(".m4v")
        || path_only.ends_with(".m3u8")
}

/// Deep-scan a JS-rendered URL via headless Chromium CDP.
pub async fn deep_scan_url(
    url: &str,
    use_auth_profile: bool,
    preferred_browser: Option<&str>,
    max_images: usize,
    capture_screenshot: bool,
    drill_down: bool,
) -> Result<DeepScanResult, String> {
    let Some((browser_id, browser_name, exe)) = find_chromium_exe(preferred_browser) else {
        return Err("Không tìm thấy Chrome, Edge, Brave hoặc Cốc Cốc để quét sâu JS.".to_string());
    };

    let port = pick_free_port();
    let mut temp_profile: Option<PathBuf> = None;
    let mut using_saved_profile = false;
    let user_data_dir = if use_auth_profile {
        let saved = paths().data_dir.join(format!("lnkscan_profile_{}", browser_id));
        if saved.is_dir() {
            using_saved_profile = true;
            saved
        } else {
            let tmp = std::env::temp_dir()
                .join(format!("omnihub_cdp_{}", uuid::Uuid::new_v4().simple()));
            let _ = fs::create_dir_all(&tmp);
            temp_profile = Some(tmp.clone());
            tmp
        }
    } else {
        let tmp =
            std::env::temp_dir().join(format!("omnihub_cdp_{}", uuid::Uuid::new_v4().simple()));
        let _ = fs::create_dir_all(&tmp);
        temp_profile = Some(tmp.clone());
        tmp
    };

    let mut child = Command::new(&exe)
        .args([
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--mute-audio",
            "--disable-blink-features=AutomationControlled",
            "--force-device-scale-factor=1",
            "--window-size=1280,1800",
            &format!("--remote-debugging-port={}", port),
            &format!("--user-data-dir={}", user_data_dir.display()),
            "about:blank",
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
        .map_err(|e| format!("Không khởi chạy được trình duyệt headless: {}", e))?;

    let pid = child.id().unwrap_or(0);
    let _job = create_child_job_for_pid(pid);

    let res = run_cdp_session(
        port,
        url,
        max_images,
        capture_screenshot,
        drill_down,
        using_saved_profile,
        browser_name,
    )
    .await;

    if pid != 0 {
        kill_pid(pid);
    }
    let _ = child.kill().await;
    if let Some(tmp) = temp_profile {
        let _ = remove_dir_quiet(&tmp);
    }
    res
}

fn remove_dir_quiet(p: &Path) -> std::io::Result<()> {
    fs::remove_dir_all(p)
}

struct CdpNetTracker {
    api_reqs: Vec<(String, String)>,
    seen_req_ids: HashSet<String>,
    video_urls: Vec<String>,
    auth_headers: HashMap<String, String>,
    file_info_url: String,
    file_info_headers: HashMap<String, String>,
    api_origin: String,
    share_id: String,
    pass_code_token: String,
}

impl CdpNetTracker {
    fn new() -> Self {
        Self {
            api_reqs: Vec::new(),
            seen_req_ids: HashSet::new(),
            video_urls: Vec::new(),
            auth_headers: HashMap::new(),
            file_info_url: String::new(),
            file_info_headers: HashMap::new(),
            api_origin: String::new(),
            share_id: String::new(),
            pass_code_token: String::new(),
        }
    }

    fn capture_share_params(&mut self, url: &str) {
        if let Ok(parsed) = Url::parse(url) {
            if self.api_origin.is_empty() && url.contains("/drive/v1/") {
                if let Some(host) = parsed.host_str() {
                    let port = parsed.port().map(|p| format!(":{}", p)).unwrap_or_default();
                    self.api_origin = format!("{}://{}{}", parsed.scheme(), host, port);
                }
            }
            for (k, v) in parsed.query_pairs() {
                if k == "share_id" && !v.is_empty() && self.share_id.is_empty() {
                    self.share_id = v.to_string();
                } else if k == "pass_code_token" && !v.is_empty() && self.pass_code_token.is_empty() {
                    self.pass_code_token = v.to_string();
                }
            }
        }
    }

    fn has_file_info_template(&self) -> bool {
        !self.file_info_url.is_empty()
            && self
                .file_info_headers
                .keys()
                .any(|k| k.eq_ignore_ascii_case("x-captcha-token"))
    }

    fn on_event(&mut self, v: &Value) {
        let method = v.get("method").and_then(|m| m.as_str()).unwrap_or("");
        if method == "Network.requestWillBeSent" {
            let req = &v["params"]["request"];
            let url = req["url"].as_str().unwrap_or("");
            if url.contains("/drive/v1/") || url.contains("mypikpak") || url.contains("pikpak") {
                self.capture_share_params(url);
                let http_method = req["method"].as_str().unwrap_or("GET");
                let is_fi = url.contains("/share/file_info") && http_method.eq_ignore_ascii_case("GET");
                if is_fi {
                    self.file_info_url = url.to_string();
                    self.file_info_headers.clear();
                }
                if let Some(hdrs) = req["headers"].as_object() {
                    for (k, val) in hdrs {
                        let kl = k.to_lowercase();
                        if let Some(s) = val.as_str() {
                            if s.trim().is_empty() {
                                continue;
                            }
                            if kl.starts_with("x-") || kl == "authorization" || kl == "accept" {
                                if is_fi {
                                    self.file_info_headers.insert(k.clone(), s.to_string());
                                }
                                if (kl.starts_with("x-") || kl == "authorization") && !is_fi {
                                    self.auth_headers.insert(k.clone(), s.to_string());
                                }
                            }
                        }
                    }
                }
            }
        } else if method == "Network.responseReceived" {
            let params = &v["params"];
            let req_id = params["requestId"].as_str().unwrap_or("");
            let resp = &params["response"];
            let url = resp["url"].as_str().unwrap_or("");
            let mime = resp["mimeType"].as_str().unwrap_or("");
            let status = resp["status"].as_u64().unwrap_or(0);
            if status >= 200 && status < 400 {
                if !req_id.is_empty()
                    && is_interesting_api_url(url, mime)
                    && self.seen_req_ids.insert(req_id.to_string())
                {
                    self.capture_share_params(url);
                    self.api_reqs.push((req_id.to_string(), url.to_string()));
                }
                if is_direct_video_network_url(url, mime)
                    && !self.video_urls.iter().any(|x| x == url)
                {
                    self.video_urls.push(url.to_string());
                }
            }
        }
    }
}

async fn run_cdp_session(
    port: u16,
    target_url: &str,
    max_images: usize,
    capture_screenshot: bool,
    drill_down: bool,
    using_saved_profile: bool,
    browser_name: &str,
) -> Result<DeepScanResult, String> {
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(3))
        .build()
        .map_err(|e| e.to_string())?;
    let list_url = format!("http://127.0.0.1:{}/json", port);

    let mut ws_url = String::new();
    let deadline = Instant::now() + Duration::from_secs(12);
    while Instant::now() < deadline {
        if let Ok(resp) = http.get(&list_url).send().await {
            if let Ok(arr) = resp.json::<Vec<Value>>().await {
                if let Some(page) = arr.iter().find(|v| v["type"] == "page") {
                    if let Some(u) = page["webSocketDebuggerUrl"].as_str() {
                        ws_url = u.to_string();
                        break;
                    }
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    if ws_url.is_empty() {
        return Err(if using_saved_profile {
            format!(
                "Hồ sơ phiên đăng nhập {} đang bị khóa — hãy đóng hẳn cửa sổ {} đăng nhập (kể cả icon chạy ngầm dưới khay) rồi quét lại.",
                browser_name, browser_name
            )
        } else {
            "Trình duyệt headless không phản hồi cổng CDP.".to_string()
        });
    }

    let (mut ws, _) = tokio_tungstenite::connect_async(&ws_url)
        .await
        .map_err(|e| format!("Lỗi kết nối WebSocket CDP: {}", e))?;

    let mut seq = 0u64;
    let mut tracker = CdpNetTracker::new();

    macro_rules! cdp_call {
        ($method:expr, $params:expr, $timeout:expr) => {{
            seq += 1;
            let call_id = seq;
            let payload = json!({ "id": call_id, "method": $method, "params": $params }).to_string();
            ws.send(WsMsg::Text(payload.into()))
                .await
                .map_err(|e| format!("CDP send error: {}", e))?;
            let end = Instant::now() + Duration::from_secs($timeout);
            let mut found_val: Result<Value, String> = Err("CDP timeout".to_string());
            while Instant::now() < end {
                let rem = end.saturating_duration_since(Instant::now());
                match tokio::time::timeout(rem, ws.next()).await {
                    Ok(Some(Ok(WsMsg::Text(txt)))) => {
                        if let Ok(v) = serde_json::from_str::<Value>(txt.as_str()) {
                            if v.get("id").and_then(|x| x.as_u64()) == Some(call_id) {
                                found_val = Ok(v);
                                break;
                            } else {
                                tracker.on_event(&v);
                            }
                        }
                    }
                    Ok(Some(Ok(_))) => continue,
                    _ => break,
                }
            }
            found_val
        }};
    }

    macro_rules! pump_events {
        ($ms:expr) => {{
            let end = Instant::now() + Duration::from_millis($ms);
            while Instant::now() < end {
                let rem = end.saturating_duration_since(Instant::now());
                match tokio::time::timeout(rem, ws.next()).await {
                    Ok(Some(Ok(WsMsg::Text(txt)))) => {
                        if let Ok(v) = serde_json::from_str::<Value>(txt.as_str()) {
                            tracker.on_event(&v);
                        }
                    }
                    Ok(Some(Ok(_))) => continue,
                    _ => break,
                }
            }
        }};
    }

    let _ = cdp_call!("Page.enable", json!({}), 5);
    let _ = cdp_call!("Runtime.enable", json!({}), 5);
    let _ = cdp_call!(
        "Network.enable",
        json!({ "maxTotalBufferSize": 16_777_216, "maxResourceBufferSize": 4_194_304 }),
        5
    );
    let _ = cdp_call!(
        "Emulation.setDeviceMetricsOverride",
        json!({
            "width": 1280,
            "height": 1800,
            "deviceScaleFactor": 1,
            "mobile": false
        }),
        5
    );

    cdp_call!("Page.navigate", json!({ "url": target_url }), 20)?;
    // Pump network events while SPA (PikPak / Facebook / Webnovel) boots and fetches API JSON
    pump_events!(3200);

    // Dual auto-scroll: scrolls BOTH `window` AND the largest scrollable inner container
    // (critical for PikPak, Google Drive, Notion, and virtualized galleries)
    let scroll_js = r#"(() => {
        let maxEl = null;
        let maxDiff = 60;
        for (const el of document.querySelectorAll('div, main, section')) {
            const st = getComputedStyle(el);
            if (st.overflowY === 'auto' || st.overflowY === 'scroll' || st.overflowY === 'overlay') {
                const diff = el.scrollHeight - el.clientHeight;
                if (diff > maxDiff && el.clientHeight >= 220) {
                    maxDiff = diff;
                    maxEl = el;
                }
            }
        }
        window.scrollBy(0, window.innerHeight * 1.25);
        if (maxEl) {
            maxEl.scrollTop += Math.max(600, maxEl.clientHeight * 0.9);
            return maxEl.scrollHeight + (document.body ? document.body.scrollHeight : 0);
        }
        return document.body ? document.body.scrollHeight : 0;
    })()"#;

    let mut last_height = 0i64;
    let mut stable_ticks = 0u8;
    for _ in 0..12 {
        let h = cdp_call!(
            "Runtime.evaluate",
            json!({ "expression": scroll_js, "returnByValue": true }),
            8
        )
        .ok()
        .and_then(|v| v["result"]["result"]["value"].as_i64())
        .unwrap_or(0);
        pump_events!(550);
        if h > 0 && h == last_height {
            stable_ticks += 1;
            if stable_ticks >= 2 {
                break;
            }
        } else {
            last_height = h;
            stable_ticks = 0;
        }
    }

    if capture_screenshot {
        let _ = cdp_call!(
            "Runtime.evaluate",
            json!({ "expression": "window.scrollTo(0, 0);", "returnByValue": true }),
            5
        );
        pump_events!(250);
    }

    // Read captured PikPak / cloud-drive API JSON response bodies
    let mut api_images: Vec<CdpImageItem> = Vec::new();
    let mut api_videos: Vec<CdpVideoItem> = Vec::new();
    let reqs_snapshot = tracker.api_reqs.clone();
    for (req_id, api_url) in reqs_snapshot.into_iter().take(24) {
        if let Ok(body_resp) = cdp_call!(
            "Network.getResponseBody",
            json!({ "requestId": req_id }),
            5
        ) {
            let result = &body_resp["result"];
            if let Some(body_str) = result["body"].as_str() {
                let decoded = if result["base64Encoded"].as_bool().unwrap_or(false) {
                    use base64::Engine;
                    base64::engine::general_purpose::STANDARD
                        .decode(body_str)
                        .ok()
                        .and_then(|b| String::from_utf8(b).ok())
                        .unwrap_or_default()
                } else {
                    body_str.to_string()
                };
                if !decoded.is_empty() {
                    if tracker.pass_code_token.is_empty() {
                        if let Ok(jv) = serde_json::from_str::<Value>(&decoded) {
                            if let Some(pct) = jv["pass_code_token"].as_str() {
                                if !pct.is_empty() {
                                    tracker.pass_code_token = pct.to_string();
                                }
                            }
                        }
                    }
                    let (imgs, vids) = parse_media_api_json(&api_url, &decoded);
                    api_images.extend(imgs);
                    api_videos.extend(vids);
                }
            }
        }
    }

    // Also extract PikPak SSR Nuxt payload (`window.useNuxtApp().payload`) when share list is hydrated in HTML
    let is_pikpak_target = target_url.to_lowercase().contains("pikpak");
    if is_pikpak_target {
        let nuxt_js = r#"(() => {
            const app = typeof window.useNuxtApp === 'function' ? window.useNuxtApp() : null;
            const payload = app && app.payload ? app.payload : null;
            const files = [];
            const seenIds = new Set();
            let shareId = '', passToken = '';
            const seenObj = new Set();
            const walk = (obj, depth) => {
                if (!obj || typeof obj !== 'object' || depth > 8 || seenObj.has(obj)) return;
                seenObj.add(obj);
                if (typeof obj.pass_code_token === 'string' && obj.pass_code_token) passToken = obj.pass_code_token;
                if (typeof obj.share_id === 'string' && obj.share_id) shareId = obj.share_id;
                if (Array.isArray(obj)) {
                    for (const it of obj) {
                        if (it && typeof it === 'object' && it.kind === 'drive#file' && it.id) {
                            if (!seenIds.has(it.id)) {
                                seenIds.add(it.id);
                                files.push({
                                    id: it.id,
                                    kind: it.kind,
                                    name: it.name || '',
                                    mime_type: it.mime_type || '',
                                    size: it.size || '',
                                    thumbnail_link: it.thumbnail_link || '',
                                    web_content_link: it.web_content_link || '',
                                    medias: Array.isArray(it.medias) ? it.medias : [],
                                    image_media_metadata: it.image_media_metadata || {},
                                    video_media_metadata: it.video_media_metadata || {}
                                });
                            }
                        } else {
                            walk(it, depth + 1);
                        }
                    }
                    return;
                }
                for (const k of Object.keys(obj)) walk(obj[k], depth + 1);
            };
            walk(payload, 0);
            if (!shareId) {
                const parts = location.pathname.split('/').filter(Boolean);
                if (parts[0] === 's' && parts[1]) shareId = parts[1];
            }
            return { shareId, passToken, files };
        })()"#;
        if let Ok(nr) = cdp_call!(
            "Runtime.evaluate",
            json!({ "expression": nuxt_js, "returnByValue": true }),
            8
        ) {
            let nv = &nr["result"]["result"]["value"];
            if tracker.share_id.is_empty() {
                if let Some(sid) = nv["shareId"].as_str() {
                    if !sid.is_empty() {
                        tracker.share_id = sid.to_string();
                    }
                }
            }
            if tracker.pass_code_token.is_empty() {
                if let Some(pt) = nv["passToken"].as_str() {
                    if !pt.is_empty() {
                        tracker.pass_code_token = pt.to_string();
                    }
                }
            }
            if tracker.api_origin.is_empty() {
                tracker.api_origin = "https://api-drive.mypikpak.com".to_string();
            }
            if nv["files"].as_array().map(|a| !a.is_empty()).unwrap_or(false) {
                if let Ok(raw_json) = serde_json::to_string(nv) {
                    let (n_imgs, n_vids) = parse_media_api_json(target_url, &raw_json);
                    let mut existing_ids: HashSet<String> = api_images
                        .iter()
                        .filter(|x| !x.file_id.is_empty())
                        .map(|x| x.file_id.clone())
                        .collect();
                    for im in n_imgs {
                        if im.file_id.is_empty() || existing_ids.insert(im.file_id.clone()) {
                            api_images.push(im);
                        }
                    }
                    for v in n_vids {
                        if !api_videos.iter().any(|x| x.url == v.url) {
                            api_videos.push(v);
                        }
                    }
                }
            }
        }
    }

    // Resolve TRUE 4K `web_content_link` for PikPak/drive items that only returned thumbnails in list API!
    let mut fullres_resolved_count = api_images.iter().filter(|i| !i.is_thumbnail_only).count();
    let mut auth_detected = tracker
        .auth_headers
        .keys()
        .any(|k| k.eq_ignore_ascii_case("authorization"));

    let pending_ids: Vec<String> = api_images
        .iter()
        .filter(|i| i.is_thumbnail_only && !i.file_id.is_empty())
        .map(|i| i.file_id.clone())
        .take(max_images.min(300))
        .collect();

    // On real PikPak shares, scroll top & double-click the 1st item so PikPak's own JS mints a valid `x-captcha-token`
    // and fires GET `/drive/v1/share/file_info` with all required `x-*` headers!
    if is_pikpak_target && !pending_ids.is_empty() && !tracker.has_file_info_template() {
        let _ = cdp_call!(
            "Runtime.evaluate",
            json!({
                "expression": r#"(() => {
                    window.scrollTo(0, 0);
                    for (const el of document.querySelectorAll('div, main, section')) {
                        if (el.scrollTop > 0) el.scrollTop = 0;
                    }
                })()"#,
                "returnByValue": true
            }),
            5
        );
        pump_events!(400);
        let _ = cdp_call!(
            "Runtime.evaluate",
            json!({
                "expression": r#"(() => {
                    const imgs = Array.from(document.querySelectorAll('img')).filter(i => {
                        const a = (i.alt || '').toLowerCase();
                        return a.endsWith('.png') || a.endsWith('.jpg') || a.endsWith('.jpeg') || a.endsWith('.webp');
                    });
                    if (imgs[0]) {
                        imgs[0].scrollIntoView();
                        imgs[0].click();
                        const c = imgs[0].closest('[class*="item"],[class*="file"],[class*="row"],li,tr');
                        if (c) { c.click(); c.dispatchEvent(new MouseEvent('dblclick', {bubbles:true})); }
                    }
                })()"#,
                "returnByValue": true
            }),
            5
        );
        let wait_end = Instant::now() + Duration::from_millis(6500);
        while Instant::now() < wait_end && !tracker.has_file_info_template() {
            pump_events!(350);
        }
    }

    if !pending_ids.is_empty() && (!tracker.api_origin.is_empty() || !tracker.file_info_url.is_empty()) {
        let ids_json = serde_json::to_string(&pending_ids).unwrap_or_else(|_| "[]".to_string());
        // When we captured exact GET `share/file_info` headers, use ONLY those exact headers (do NOT pollute with stale /about headers!)
        let use_exact_fi = tracker.has_file_info_template();
        let req_hdrs = if use_exact_fi {
            tracker.file_info_headers.clone()
        } else {
            tracker.auth_headers.clone()
        };
        let hdrs_json = serde_json::to_string(&req_hdrs).unwrap_or_else(|_| "{}".to_string());
        let exact_fi_flag = if use_exact_fi { "true" } else { "false" };
        let tpl_url_json =
            serde_json::to_string(&tracker.file_info_url).unwrap_or_else(|_| "\"\"".to_string());
        let origin_json =
            serde_json::to_string(&tracker.api_origin).unwrap_or_else(|_| "\"\"".to_string());
        let share_json =
            serde_json::to_string(&tracker.share_id).unwrap_or_else(|_| "\"\"".to_string());
        let pct_json =
            serde_json::to_string(&tracker.pass_code_token).unwrap_or_else(|_| "\"\"".to_string());

        let resolve_js = format!(
            r#"(async () => {{
                const ids = {ids_json};
                const baseHdrs = {hdrs_json};
                const exactFi = {exact_fi_flag};
                const tplUrl = {tpl_url_json};
                const apiOrigin = {origin_json};
                const shareId = {share_json};
                const passToken = {pct_json};
                let hasAuth = exactFi || Object.keys(baseHdrs).some(k => k.toLowerCase() === 'authorization');
                if (!exactFi && !hasAuth) {{
                    try {{
                        for (let i = 0; i < localStorage.length; i++) {{
                            const k = localStorage.key(i) || '';
                            if (k.startsWith('credentials_') || k.includes('token')) {{
                                const raw = localStorage.getItem(k) || '';
                                if (raw.includes('access_token')) {{
                                    const obj = JSON.parse(raw);
                                    if (obj && obj.access_token) {{
                                        baseHdrs['Authorization'] = (obj.token_type || 'Bearer') + ' ' + obj.access_token;
                                        hasAuth = true;
                                        break;
                                    }}
                                }}
                            }}
                        }}
                    }} catch {{}}
                }}
                const out = {{}};
                const batchSize = 8;
                for (let i = 0; i < ids.length; i += batchSize) {{
                    const chunk = ids.slice(i, i + batchSize);
                    await Promise.all(chunk.map(async (fid) => {{
                        try {{
                            let u = '';
                            if (tplUrl && tplUrl.startsWith('http')) {{
                                const parsed = new URL(tplUrl);
                                parsed.searchParams.set('file_id', fid);
                                u = parsed.toString();
                            }} else if (shareId) {{
                                u = apiOrigin + '/drive/v1/share/file_info?share_id=' + encodeURIComponent(shareId)
                                    + '&file_id=' + encodeURIComponent(fid)
                                    + (passToken ? '&pass_code_token=' + encodeURIComponent(passToken) : '');
                            }} else {{
                                u = apiOrigin + '/drive/v1/files/' + encodeURIComponent(fid);
                            }}
                            const r = await fetch(u, exactFi ? {{ headers: baseHdrs }} : {{ headers: baseHdrs, credentials: 'include' }});
                            if (!r.ok) return;
                            const d = await r.json();
                            const fi = d.file_info || d.file || d;
                            let best = fi.web_content_link || '';
                            let w = (fi.image_media_metadata && fi.image_media_metadata.width) || 0;
                            let h = (fi.image_media_metadata && fi.image_media_metadata.height) || 0;
                            let sz = Number(fi.size || 0) || 0;
                            if (!best && Array.isArray(fi.medias)) {{
                                let maxH = 0;
                                for (const m of fi.medias) {{
                                    const mu = (m.link && m.link.url) || m.url || '';
                                    const mh = (m.video && m.video.height) || 0;
                                    if (mu.startsWith('http') && mh >= maxH) {{
                                        maxH = mh;
                                        best = mu;
                                    }}
                                }}
                            }}
                            if (best && best.startsWith('http')) {{
                                out[fid] = {{ url: best, width: Number(w || 0), height: Number(h || 0), size: sz }};
                            }}
                        }} catch {{}}
                    }}));
                }}
                return {{ hasAuth, resolved: out }};
            }})()"#,
            ids_json = ids_json,
            hdrs_json = hdrs_json,
            exact_fi_flag = exact_fi_flag,
            tpl_url_json = tpl_url_json,
            origin_json = origin_json,
            share_json = share_json,
            pct_json = pct_json
        );

        if let Ok(res_val) = cdp_call!(
            "Runtime.evaluate",
            json!({ "expression": resolve_js, "returnByValue": true, "awaitPromise": true }),
            35
        ) {
            let rv = &res_val["result"]["result"]["value"];
            if rv["hasAuth"].as_bool().unwrap_or(false) {
                auth_detected = true;
            }
            if let Some(resolved_map) = rv["resolved"].as_object() {
                for im in &mut api_images {
                    if let Some(hit) = resolved_map.get(&im.file_id) {
                        if let Some(u) = hit["url"].as_str() {
                            if u.starts_with("http") {
                                im.url = u.to_string();
                                im.is_thumbnail_only = false;
                                let rw = hit["width"].as_u64().unwrap_or(0) as u32;
                                let rh = hit["height"].as_u64().unwrap_or(0) as u32;
                                let rsz = hit["size"].as_u64().unwrap_or(0);
                                if rw > 0 {
                                    im.width = rw;
                                }
                                if rh > 0 {
                                    im.height = rh;
                                }
                                if rsz > 0 {
                                    im.size_bytes = rsz;
                                }
                                fullres_resolved_count += 1;
                            }
                        }
                    }
                }
            }
        }
    }

    // Harvest rendered DOM + clean high-res images + `<video>` tags + GRANULAR line/paragraph blocks
    let harvest_js = format!(
        r#"(() => {{
            const DRILL = {drill_flag};
            const isJunkImg = (u) => {{
                const lc = String(u || '').toLowerCase();
                return !lc.startsWith('http')
                    || lc.includes('rsrc.php')
                    || lc.includes('fb_icon')
                    || lc.includes('favicon')
                    || lc.includes('emoji')
                    || lc.includes('sprite')
                    || lc.includes('spacer')
                    || lc.includes('blank.gif')
                    || lc.includes('/icons/')
                    || lc.includes('/avatar/')
                    || lc.includes('lh3.googleusercontent.com/a/')
                    || lc.endsWith('.svg')
                    || lc.endsWith('.ico');
            }};
            const imgMap = new Map();
            const addImg = (u, w, h, alt) => {{
                if (!u || typeof u !== 'string') return;
                const s = u.trim();
                if (isJunkImg(s)) return;
                const pw = Number(w || 0), ph = Number(h || 0);
                if ((pw > 0 && pw < 160) && (ph > 0 && ph < 160)) return;
                const prev = imgMap.get(s);
                if (!prev || (pw * ph) > (prev.width * prev.height)) {{
                    imgMap.set(s, {{ url: s, width: pw, height: ph, alt: String(alt || '').trim().slice(0, 120) }});
                }}
            }};
            for (const img of document.querySelectorAll('img')) {{
                const nw = img.naturalWidth || img.width || 0;
                const nh = img.naturalHeight || img.height || 0;
                const alt = img.getAttribute('alt') || '';
                let bestUrl = null;
                if (DRILL) {{
                    const parentA = img.closest('a[href]');
                    if (parentA) {{
                        const href = parentA.getAttribute('href') || '';
                        if (/\.(jpe?g|png|webp|avif)(\?|$)/i.test(href)) {{
                            bestUrl = href;
                        }}
                    }}
                }}
                if (!bestUrl) {{
                    bestUrl = img.getAttribute('data-original')
                        || img.getAttribute('data-full-src')
                        || img.getAttribute('data-lazy-src')
                        || img.getAttribute('data-src');
                }}
                const ss = img.getAttribute('srcset');
                if (!bestUrl && ss) {{
                    const parts = ss.split(',').map(x => x.trim().split(/\s+/)).filter(p => p[0]);
                    if (parts.length) bestUrl = parts[parts.length - 1][0];
                }}
                if (!bestUrl) bestUrl = img.currentSrc || img.src;
                if (bestUrl) {{
                    try {{ bestUrl = new URL(bestUrl, location.href).href; }} catch {{}}
                    addImg(bestUrl, nw, nh, alt);
                }}
            }}
            for (const el of document.querySelectorAll('[style*="background-image"]')) {{
                const r = el.getBoundingClientRect();
                if (r.width < 180 && r.height < 180) continue;
                const bg = el.style.backgroundImage || '';
                const m = bg.match(/url\(["']?(https?:\/\/[^"')]+)["']?\)/i);
                if (m) addImg(m[1], Math.round(r.width), Math.round(r.height), '');
            }}

            const domVideos = [];
            for (const vid of document.querySelectorAll('video')) {{
                const srcs = [];
                if (vid.currentSrc && vid.currentSrc.startsWith('http')) srcs.push(vid.currentSrc);
                if (vid.src && vid.src.startsWith('http')) srcs.push(vid.src);
                for (const s of vid.querySelectorAll('source[src]')) {{
                    if (s.src && s.src.startsWith('http')) srcs.push(s.src);
                }}
                for (const u of srcs) {{
                    if (!domVideos.some(v => v.url === u)) {{
                        domVideos.push({{
                            url: u,
                            hd_url: '',
                            title: document.title || '',
                            duration: Number.isFinite(vid.duration) && vid.duration > 0 ? vid.duration : null,
                            thumbnail: vid.poster || '',
                            width: vid.videoWidth || 0,
                            height: vid.videoHeight || 0
                        }});
                    }}
                }}
            }}

            const maxShotH = 7200;
            const pageW = 1280;
            const pageH = Math.min(maxShotH, Math.max(document.body ? document.body.scrollHeight : 1800, 900));

            const blocks = [];
            if ({want_blocks}) {{
                const cssPath = (el) => {{
                    if (el.id && /^[A-Za-z_][\w-]*$/.test(el.id)) return '#' + el.id;
                    const parts = [];
                    let cur = el;
                    for (let d = 0; d < 5 && cur && cur.nodeType === 1 && cur.tagName !== 'HTML'; d++) {{
                        let s = cur.tagName.toLowerCase();
                        if (cur.id && /^[A-Za-z_][\w-]*$/.test(cur.id)) {{ parts.unshift('#' + cur.id); break; }}
                        const parent = cur.parentElement;
                        if (parent) {{
                            const sibs = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
                            if (sibs.length > 1) s += ':nth-of-type(' + (sibs.indexOf(cur) + 1) + ')';
                        }}
                        parts.unshift(s);
                        cur = parent;
                    }}
                    return parts.join(' > ');
                }};
                const sy = window.scrollY || 0;
                const seenKeys = new Set();
                let bid = 0;

                const pushBlock = (x, top, w, h, tag, selector, fullTxt) => {{
                    if (blocks.length >= 420) return;
                    if (w < 40 || h < 12 || top >= pageH || top + h <= 0) return;
                    const oneLine = fullTxt.replace(/\s+/g, ' ').trim();
                    if (oneLine.length < 6) return;
                    const key = Math.round(x/6) + ':' + Math.round(top/6) + ':' + Math.round(w/6) + ':' + Math.round(h/6);
                    if (seenKeys.has(key)) return;
                    seenKeys.add(key);
                    const wc = oneLine.split(/\s+/).filter(Boolean).length;
                    blocks.push({{
                        id: ++bid,
                        x: Math.max(0, Math.min(pageW - 4, x)),
                        y: Math.max(0, Math.min(pageH - 4, top)),
                        w: Math.max(12, Math.min(pageW - Math.max(0, x), w)),
                        h: Math.max(12, Math.min(pageH - Math.max(0, top), h)),
                        tag,
                        selector,
                        text: oneLine.slice(0, 120),
                        full_text: fullTxt.slice(0, 12000),
                        word_count: wc
                    }});
                }};

                // Split any `<br>`-separated or multi-text-node container (like `#vungdoc > div` on webnovels)
                // into granular per-paragraph/per-line VisualBlocks using Range.getBoundingClientRect()!
                const splitElementTextLines = (el, sel) => {{
                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                    const range = document.createRange();
                    let added = 0;
                    let node;
                    while ((node = walker.nextNode())) {{
                        if (blocks.length >= 420) break;
                        const pEl = node.parentElement;
                        if (!pEl || pEl.closest('script,style,noscript,svg,button')) continue;
                        const raw = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
                        if (raw.length < 6) continue;
                        try {{
                            range.selectNodeContents(node);
                            const r = range.getBoundingClientRect();
                            if (r.width >= 30 && r.height >= 12) {{
                                pushBlock(r.left, r.top + sy, r.width, r.height, 'p', sel, raw);
                                added++;
                            }}
                        }} catch {{}}
                    }}
                    return added;
                }};

                const candidates = document.querySelectorAll('h1,h2,h3,h4,p,blockquote,pre,li,figure,div,section,article');
                for (const el of candidates) {{
                    if (blocks.length >= 420) break;
                    const tag = el.tagName.toLowerCase();
                    if (el.closest('script,style,noscript,svg')) continue;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    const top = r.top + sy;
                    if (r.width < 60 || r.height < 14 || top >= pageH || top + r.height <= 0) continue;

                    const hasBlockChildren = !!el.querySelector('p,h1,h2,h3,h4,blockquote,pre,li');
                    const hasBrChildren = el.querySelectorAll('br').length >= 1;

                    if (tag === 'div' || tag === 'section' || tag === 'article') {{
                        const directTxt = Array.from(el.childNodes)
                            .filter(n => n.nodeType === 3)
                            .map(n => n.textContent || '')
                            .join(' ')
                            .replace(/\s+/g, ' ')
                            .trim();
                        if (hasBlockChildren && directTxt.length < 20) continue;
                        // If this container holds `<br>`-separated lines (typical Vietnamese webnovel chapter!),
                        // split it into individual granular paragraph blocks instead of 1 giant block!
                        if (!hasBlockChildren && (hasBrChildren || r.height > 220)) {{
                            const added = splitElementTextLines(el, cssPath(el));
                            if (added > 0) continue;
                        }}
                        if (!hasBlockChildren && r.height > 1800 && directTxt.length < 24) continue;
                    }} else if (tag === 'p' && hasBrChildren && r.height > 200) {{
                        const added = splitElementTextLines(el, cssPath(el));
                        if (added > 0) continue;
                    }}

                    const fullTxt = (el.innerText || '').trim().replace(/\n{{3,}}/g, '\n\n');
                    pushBlock(r.left, top, r.width, r.height, tag, cssPath(el), fullTxt);
                }}

                // Drop giant wrapper blocks that completely enclose >= 2 finer inner blocks
                const filtered = blocks.filter((outer) => {{
                    const oArea = outer.w * outer.h;
                    let enclosed = 0;
                    for (const inner of blocks) {{
                        if (inner.id === outer.id) continue;
                        if (inner.w * inner.h >= oArea * 0.92) continue;
                        if (inner.x >= outer.x - 6 && inner.y >= outer.y - 6
                            && (inner.x + inner.w) <= (outer.x + outer.w + 6)
                            && (inner.y + inner.h) <= (outer.y + outer.h + 6)) {{
                            enclosed++;
                            if (enclosed >= 2) return false;
                        }}
                    }}
                    return true;
                }});
                blocks.length = 0;
                filtered.sort((a, b) => (a.y - b.y) || (a.x - b.x));
                filtered.forEach((b, i) => {{ b.id = i + 1; blocks.push(b); }});
            }}
            return {{
                title: document.title || '',
                html: document.documentElement ? document.documentElement.outerHTML : '',
                images: Array.from(imgMap.values()).slice(0, {max_img}),
                videos: domVideos,
                pageWidth: pageW,
                pageHeight: pageH,
                blocks
            }};
        }})()"#,
        drill_flag = if drill_down { "true" } else { "false" },
        want_blocks = if capture_screenshot { "true" } else { "false" },
        max_img = max_images
    );

    let eval_resp = cdp_call!(
        "Runtime.evaluate",
        json!({ "expression": harvest_js, "returnByValue": true }),
        15
    )?;
    let val = &eval_resp["result"]["result"]["value"];
    let title = val["title"].as_str().unwrap_or("").to_string();
    let html = val["html"].as_str().unwrap_or("").to_string();
    let page_width = val["pageWidth"].as_u64().unwrap_or(1280) as u32;
    let page_height = val["pageHeight"].as_u64().unwrap_or(1800) as u32;
    let mut extra_images: Vec<CdpImageItem> = val["images"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|x| serde_json::from_value::<CdpImageItem>(x.clone()).ok())
                .collect()
        })
        .unwrap_or_default();
    if drill_down {
        for im in &mut extra_images {
            im.url = upgrade_image_url_fullres(&im.url);
        }
    }

    let mut videos = api_videos;
    if let Some(arr) = val["videos"].as_array() {
        for x in arr {
            if let Ok(dv) = serde_json::from_value::<CdpVideoItem>(x.clone()) {
                if !videos.iter().any(|v| v.url == dv.url) {
                    videos.push(dv);
                }
            }
        }
    }
    for net_v in tracker.video_urls.clone() {
        if !videos.iter().any(|v| v.url == net_v || v.hd_url == net_v) {
            videos.push(CdpVideoItem {
                url: net_v,
                hd_url: String::new(),
                title: title.clone(),
                duration: None,
                thumbnail: String::new(),
                width: 0,
                height: 0,
            });
        }
    }

    let blocks: Vec<VisualBlock> = val["blocks"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|b| serde_json::from_value::<VisualBlock>(b.clone()).ok())
                .collect()
        })
        .unwrap_or_default();

    // Export session cookies for authenticated media proxy & yt-dlp
    let mut cookies: Vec<CdpCookie> = Vec::new();
    if let Ok(ck_resp) = cdp_call!("Network.getAllCookies", json!({}), 5) {
        if let Some(arr) = ck_resp["result"]["cookies"].as_array() {
            for c in arr {
                let name = c["name"].as_str().unwrap_or("").to_string();
                let value = c["value"].as_str().unwrap_or("").to_string();
                let domain = c["domain"].as_str().unwrap_or("").to_string();
                let path = c["path"].as_str().unwrap_or("/").to_string();
                if !name.is_empty() && !domain.is_empty() {
                    cookies.push(CdpCookie {
                        name,
                        value,
                        domain,
                        path,
                        secure: c["secure"].as_bool().unwrap_or(false),
                        http_only: c["httpOnly"].as_bool().unwrap_or(false),
                        expires: c["expires"].as_f64().unwrap_or(0.0),
                    });
                }
            }
        }
    }

    let mut screenshot_png = None;
    if capture_screenshot {
        if let Ok(sc) = cdp_call!(
            "Page.captureScreenshot",
            json!({
                "format": "png",
                "fromSurface": true,
                "captureBeyondViewport": true,
                "clip": {
                    "x": 0,
                    "y": 0,
                    "width": page_width,
                    "height": page_height,
                    "scale": 1
                }
            }),
            18
        ) {
            if let Some(b64) = sc["result"]["data"].as_str() {
                use base64::Engine;
                if let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(b64) {
                    screenshot_png = Some(bytes);
                }
            }
        }
    }

    let has_thumbnail_only_items = api_images.iter().any(|i| i.is_thumbnail_only);
    if !auth_detected && using_saved_profile && !cookies.is_empty() {
        // Check if meaningful session cookies exist for target host (e.g., Facebook c_user, Pixiv PHPSESSID, etc.)
        if let Ok(pu) = Url::parse(target_url) {
            let th = pu.host_str().unwrap_or("").to_lowercase();
            auth_detected = cookies.iter().any(|c| {
                let dom = c.domain.trim_start_matches('.').to_lowercase();
                (th == dom || th.ends_with(&format!(".{}", dom)))
                    && matches!(
                        c.name.to_lowercase().as_str(),
                        "c_user" | "xs" | "sessionid" | "phpsessid" | "auth_token" | "sid" | "sapisid"
                    )
            });
        }
    }

    Ok(DeepScanResult {
        html,
        extra_images,
        api_images,
        videos,
        cookies,
        auth_headers: tracker.auth_headers,
        auth_detected,
        fullres_resolved_count,
        has_thumbnail_only_items,
        title,
        screenshot_png,
        page_width,
        page_height,
        blocks,
    })
}
