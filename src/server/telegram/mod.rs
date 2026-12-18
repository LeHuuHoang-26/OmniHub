//! Native Rust Telegram MTProto module powered by `grammers-client`:
//! - Auth (API ID/Hash, OTP, 2FA, persistent session, logout)
//! - Cached dialogs (60s TTL + `refresh=true`) & server-filtered media listing
//! - Disk-cached thumbnails (`/thumb`), HTTP Range streaming (`/preview`, `/stream`),
//!   and live FFmpeg H.264 compatibility transcoding (`/stream?compat=1`)
//! - Link resolver (`/api/links/resolve`) for `t.me/...`, `t.me/c/...`, ranges `10-25`, + album expansion
//! - Concurrent background download & H.264 MP4 conversion worker with named SSE (`snapshot` / `update`)

pub mod links;
pub mod stream_io;

use crate::config::atomic_write_json;
use crate::paths::{default_downloads_subdir, find_ffmpeg, find_ffprobe, paths};
use crate::state::AppState;
use crate::win_sys::{open_in_explorer, CREATE_NO_WINDOW};
use axum::body::Body;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use grammers_client::grammers_tl_types as tl;
use grammers_client::types::photo_sizes::PhotoSize;
use grammers_client::types::{Chat, LoginToken, Media, Message, PasswordToken};
use grammers_client::{Client, Config as TgClientConfig, SignInError};
use grammers_session::Session as TgSession;
use links::{ext_for_mime, parse_range_header, parse_telegram_links, sanitize_windows_name, ChatRef};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::convert::Infallible;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant};
use stream_io::{
    fetch_mtproto_chunk, reconstruct_stripped_jpeg, spawn_parallel_range_reader, ChunkFetchError,
    MTPROTO_CHUNK_SIZE,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;
use tokio::sync::{broadcast, Mutex as AsyncMutex, Semaphore};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TelegramConfig {
    pub api_id: i32,
    pub api_hash: String,
    pub download_dir: String,
    pub max_concurrent: usize,
    pub organize_by_chat: bool,
    pub include_album: bool,
    pub ensure_h264_mp4: bool,
}

impl Default for TelegramConfig {
    fn default() -> Self {
        Self {
            api_id: 0,
            api_hash: String::new(),
            download_dir: default_downloads_subdir("TelegramVideos")
                .to_string_lossy()
                .to_string(),
            max_concurrent: 2,
            organize_by_chat: true,
            include_album: true,
            ensure_h264_mp4: true,
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct DownloadItem {
    pub id: String,
    pub chat_id: i64,
    pub chat_title: String,
    pub msg_id: i32,
    pub title: String,
    pub filename: String,
    pub media_type: String,
    /// queued | downloading | converting | completed | skipped | cancelled | failed
    pub status: String,
    pub progress: f64,
    pub downloaded_bytes: u64,
    pub total_bytes: u64,
    pub speed_bps: f64,
    pub speed_mbps: f64,
    pub eta_seconds: Option<u64>,
    pub file_path: String,
    pub output_path: String,
    pub note: String,
    pub error: String,
}

#[derive(Debug, Clone)]
struct SseEventMsg {
    event: &'static str,
    data: String,
}

#[derive(Clone)]
struct CachedDialog {
    id: i64,
    title: String,
    kind: &'static str,
    username: String,
    restricted: bool,
    chat: Chat,
}

pub struct TelegramState {
    config_path: PathBuf,
    session_path: PathBuf,
    thumbs_dir: PathBuf,
    client: AsyncMutex<Option<Client>>,
    login_token: AsyncMutex<Option<LoginToken>>,
    password_token: AsyncMutex<Option<PasswordToken>>,
    connected: StdMutex<bool>,
    last_error: StdMutex<String>,
    downloads: Arc<StdMutex<Vec<DownloadItem>>>,
    cancelled_ids: Arc<StdMutex<HashSet<String>>>,
    events_tx: broadcast::Sender<SseEventMsg>,
    dialog_cache: AsyncMutex<HashMap<i64, Chat>>,
    dialog_list_cache: AsyncMutex<Option<(Instant, Vec<CachedDialog>)>>,
    dialogs_fetch_lock: AsyncMutex<()>,
    cached_auth: AsyncMutex<Option<(Instant, Value)>>,
    msg_cache: AsyncMutex<HashMap<(i64, i32), (Instant, Message)>>,
    dc_cache: Arc<StdMutex<HashMap<String, i32>>>,
    dl_sem: Arc<Semaphore>,
    thumb_sem: Arc<Semaphore>,
}

impl TelegramState {
    pub fn new() -> Self {
        let dir = paths().tg_data_dir.clone();
        let thumbs_dir = dir.join("thumbs");
        let _ = fs::create_dir_all(&thumbs_dir);
        let (tx, _) = broadcast::channel(512);
        let cfg_path = dir.join("config.json");
        let max_conc = fs::read_to_string(&cfg_path)
            .ok()
            .and_then(|s| serde_json::from_str::<TelegramConfig>(&s).ok())
            .map(|c| c.max_concurrent.clamp(1, 5))
            .unwrap_or(2);
        Self {
            config_path: cfg_path,
            session_path: dir.join("omnihub_rust.session"),
            thumbs_dir,
            client: AsyncMutex::new(None),
            login_token: AsyncMutex::new(None),
            password_token: AsyncMutex::new(None),
            connected: StdMutex::new(false),
            last_error: StdMutex::new(String::new()),
            downloads: Arc::new(StdMutex::new(Vec::new())),
            cancelled_ids: Arc::new(StdMutex::new(HashSet::new())),
            events_tx: tx,
            dialog_cache: AsyncMutex::new(HashMap::new()),
            dialog_list_cache: AsyncMutex::new(None),
            dialogs_fetch_lock: AsyncMutex::new(()),
            cached_auth: AsyncMutex::new(None),
            msg_cache: AsyncMutex::new(HashMap::new()),
            dc_cache: Arc::new(StdMutex::new(HashMap::new())),
            dl_sem: Arc::new(Semaphore::new(max_conc)),
            thumb_sem: Arc::new(Semaphore::new(4)),
        }
    }

    pub fn load_config(&self) -> TelegramConfig {
        fs::read_to_string(&self.config_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default()
    }

    pub fn save_config(&self, cfg: &TelegramConfig) {
        let _ = atomic_write_json(&self.config_path, cfg);
    }

    pub fn is_connected(&self) -> bool {
        *self.connected.lock().unwrap()
    }

    pub fn active_job_count(&self) -> usize {
        self.downloads
            .lock()
            .unwrap()
            .iter()
            .filter(|d| matches!(d.status.as_str(), "downloading" | "queued" | "converting"))
            .count()
    }

    fn broadcast_snapshot(&self) {
        broadcast_snapshot_raw(&self.downloads, &self.events_tx);
    }

    pub async fn ensure_connected(&self) -> Result<Client, String> {
        let mut guard = self.client.lock().await;
        if let Some(ref c) = *guard {
            return Ok(c.clone());
        }
        let cfg = self.load_config();
        if cfg.api_id <= 0 || cfg.api_hash.trim().is_empty() {
            return Err("Vui lòng cấu hình API ID và API Hash trước.".to_string());
        }
        let session = TgSession::load_file_or_create(&self.session_path)
            .map_err(|e| format!("Không tạo được file session Telegram: {}", e))?;
        let client = Client::connect(TgClientConfig {
            session,
            api_id: cfg.api_id,
            api_hash: cfg.api_hash.clone(),
            params: Default::default(),
        })
        .await
        .map_err(|e| format!("Không kết nối được Telegram MTProto: {}", e))?;

        *self.connected.lock().unwrap() = true;
        *guard = Some(client.clone());
        Ok(client)
    }

    async fn load_or_refresh_dialogs(&self, client: &Client, force_refresh: bool) -> Vec<CachedDialog> {
        if !force_refresh {
            let guard = self.dialog_list_cache.lock().await;
            if let Some((ts, ref list)) = *guard {
                if ts.elapsed() < Duration::from_secs(60) && !list.is_empty() {
                    return list.clone();
                }
            }
        }

        let _fetch_guard = self.dialogs_fetch_lock.lock().await;
        if !force_refresh {
            let guard = self.dialog_list_cache.lock().await;
            if let Some((ts, ref list)) = *guard {
                if ts.elapsed() < Duration::from_secs(60) && !list.is_empty() {
                    return list.clone();
                }
            }
        }

        let mut iter = client.iter_dialogs();
        let mut list = Vec::new();
        let mut map = self.dialog_cache.lock().await;

        while let Ok(Some(dialog)) = iter.next().await {
            let chat = dialog.chat().clone();
            let kind = match &chat {
                Chat::Channel(_) => "channel",
                Chat::Group(_) => "group",
                Chat::User(_) => "user",
            };
            let id = chat.id();
            let title = {
                let n = chat.name().trim();
                if n.is_empty() {
                    format!("Chat {}", id)
                } else {
                    n.to_string()
                }
            };
            let username = chat.username().unwrap_or("").to_string();
            let restricted = is_chat_restricted(&chat);
            map.insert(id, chat.clone());
            list.push(CachedDialog {
                id,
                title,
                kind,
                username,
                restricted,
                chat,
            });
            if list.len() >= 1000 {
                break;
            }
        }
        drop(map);
        *self.dialog_list_cache.lock().await = Some((Instant::now(), list.clone()));
        list
    }

    async fn resolve_chat_by_id(&self, client: &Client, chat_id: i64) -> Option<Chat> {
        let stripped = if chat_id < -1_000_000_000_000 {
            (-chat_id) - 1_000_000_000_000
        } else {
            chat_id.abs()
        };
        {
            let map = self.dialog_cache.lock().await;
            if let Some(c) = map.get(&chat_id).or_else(|| map.get(&stripped)) {
                return Some(c.clone());
            }
        }
        // Populate cache from Telegram dialogs (up to 1000 dialogs)
        let dialogs = self.load_or_refresh_dialogs(client, true).await;
        dialogs
            .into_iter()
            .find(|d| d.id == chat_id || d.id == stripped)
            .map(|d| d.chat)
    }

    async fn cache_message(&self, chat_id: i64, msg: &Message) {
        let mut cache = self.msg_cache.lock().await;
        if cache.len() > 600 {
            let now = Instant::now();
            cache.retain(|_, (ts, _)| now.duration_since(*ts) < Duration::from_secs(600));
            if cache.len() > 500 {
                cache.clear();
            }
        }
        cache.insert((chat_id, msg.id()), (Instant::now(), msg.clone()));
    }

    async fn fetch_message_fresh(&self, client: &Client, chat_id: i64, msg_id: i32) -> Result<(Chat, Message), String> {
        let chat = self
            .resolve_chat_by_id(client, chat_id)
            .await
            .ok_or_else(|| format!("Không tìm thấy kênh/nhóm ID {}.", chat_id))?;
        let packed = chat.pack();
        let msgs = client
            .get_messages_by_id(packed, &[msg_id])
            .await
            .map_err(|e| format!("Không tải được tin nhắn #{}: {}", msg_id, e))?;
        let msg = msgs
            .into_iter()
            .flatten()
            .next()
            .ok_or_else(|| format!("Tin nhắn #{} không tồn tại hoặc đã bị xóa.", msg_id))?;
        self.cache_message(chat_id, &msg).await;
        Ok((chat, msg))
    }

    async fn fetch_message(&self, client: &Client, chat_id: i64, msg_id: i32) -> Result<(Chat, Message), String> {
        // Fast path: 0 network RPCs when Message is already in cache (TTL 15 min)
        let cached_msg = {
            let cache = self.msg_cache.lock().await;
            cache
                .get(&(chat_id, msg_id))
                .filter(|(ts, _)| ts.elapsed() < Duration::from_secs(900))
                .map(|(_, m)| m.clone())
        };
        if let Some(msg) = cached_msg {
            if let Some(chat) = self.resolve_chat_by_id(client, chat_id).await {
                return Ok((chat, msg));
            }
        }
        self.fetch_message_fresh(client, chat_id, msg_id).await
    }

    pub async fn invalidate_auth_cache(&self) {
        *self.cached_auth.lock().await = None;
    }

    pub async fn get_auth_status(&self) -> Value {
        {
            let guard = self.cached_auth.lock().await;
            if let Some((ts, ref val)) = *guard {
                if ts.elapsed() < Duration::from_secs(60) {
                    return val.clone();
                }
            }
        }

        let cfg = self.load_config();
        let configured = cfg.api_id > 0 && !cfg.api_hash.trim().is_empty();
        let mut connected = self.is_connected();
        let mut authorized = false;
        let mut user_info: Value = Value::Null;

        if configured && self.session_path.is_file() {
            if let Ok(client) = self.ensure_connected().await {
                connected = true;
                if let Ok(is_auth) = client.is_authorized().await {
                    authorized = is_auth;
                    if is_auth {
                        if let Ok(me) = client.get_me().await {
                            let full = format!("{} {}", me.first_name(), me.last_name().unwrap_or(""))
                                .trim()
                                .to_string();
                            user_info = json!({
                                "id": me.id(),
                                "name": if full.is_empty() { me.username().unwrap_or("Telegram").to_string() } else { full },
                                "username": me.username(),
                                "phone": me.phone(),
                            });
                        }
                    }
                }
            }
        }

        // Native Rust grammers-mtproto uses compiled native AES-IGE (equivalent to cryptg)
        let res = json!({
            "configured": configured,
            "connected": connected,
            "authorized": authorized,
            "cryptg_enabled": true,
            "ffmpeg_enabled": find_ffmpeg().is_some(),
            "api_id": if cfg.api_id > 0 { json!(cfg.api_id) } else { Value::Null },
            "user": user_info,
            "error": self.last_error.lock().unwrap().clone(),
        });
        if authorized {
            *self.cached_auth.lock().await = Some((Instant::now(), res.clone()));
        }
        res
    }

    pub async fn prewarm(&self) {
        let cfg = self.load_config();
        if cfg.api_id <= 0 || cfg.api_hash.trim().is_empty() || !self.session_path.is_file() {
            return;
        }
        let status = self.get_auth_status().await;
        if status["authorized"].as_bool().unwrap_or(false) {
            if let Ok(client) = self.ensure_connected().await {
                let _ = self.load_or_refresh_dialogs(&client, false).await;
            }
        }
    }

    pub async fn disconnect(&self) {
        *self.client.lock().await = None;
        *self.connected.lock().unwrap() = false;
        *self.cached_auth.lock().await = None;
        *self.dialog_list_cache.lock().await = None;
        self.dialog_cache.lock().await.clear();
        self.msg_cache.lock().await.clear();
        self.dc_cache.lock().unwrap().clear();
    }

    pub fn spawn_download_task(self: &Arc<Self>, item_id: String) {
        let tg = self.clone();
        tokio::spawn(async move {
            let _permit = match tg.dl_sem.clone().acquire_owned().await {
                Ok(p) => p,
                Err(_) => return,
            };

            let Some(item) = tg
                .downloads
                .lock()
                .unwrap()
                .iter()
                .find(|x| x.id == item_id)
                .cloned()
            else {
                return;
            };

            if tg.cancelled_ids.lock().unwrap().contains(&item_id) || item.status == "cancelled" {
                return;
            }

            update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                d.status = "downloading".to_string();
                d.note.clear();
                d.error.clear();
            });

            let res = run_single_download(&tg, &item).await;
            match res {
                Ok((final_path, skipped, note)) => {
                    let path_s = final_path.to_string_lossy().to_string();
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = if skipped { "skipped" } else { "completed" }.to_string();
                        d.progress = 100.0;
                        d.speed_bps = 0.0;
                        d.speed_mbps = 0.0;
                        d.eta_seconds = None;
                        d.file_path = path_s.clone();
                        d.output_path = path_s;
                        d.note = note;
                    });
                }
                Err(err) if err == "__CANCELLED__" => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "cancelled".to_string();
                        d.speed_bps = 0.0;
                        d.speed_mbps = 0.0;
                        d.eta_seconds = None;
                    });
                }
                Err(err) => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "failed".to_string();
                        d.speed_bps = 0.0;
                        d.speed_mbps = 0.0;
                        d.eta_seconds = None;
                        d.error = err;
                    });
                }
            }
        });
    }

    pub fn spawn_convert_task(self: &Arc<Self>, item_id: String, src_path: PathBuf) {
        let tg = self.clone();
        tokio::spawn(async move {
            let _permit = match tg.dl_sem.clone().acquire_owned().await {
                Ok(p) => p,
                Err(_) => return,
            };
            if tg.cancelled_ids.lock().unwrap().contains(&item_id) {
                return;
            }
            update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                d.status = "converting".to_string();
                d.progress = 50.0;
                d.note = "Đang chuyển đổi sang MP4 (H.264)...".to_string();
            });
            match convert_video_to_h264_mp4(&src_path).await {
                Ok((out_path, converted)) => {
                    let path_s = out_path.to_string_lossy().to_string();
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = if converted { "completed" } else { "skipped" }.to_string();
                        d.progress = 100.0;
                        d.file_path = path_s.clone();
                        d.output_path = path_s;
                        d.filename = out_path
                            .file_name()
                            .and_then(|n| n.to_str())
                            .unwrap_or(&d.filename)
                            .to_string();
                        d.note = if converted {
                            "Đã chuyển sang H.264 MP4 chuẩn".to_string()
                        } else {
                            "Video đã chuẩn H.264 MP4".to_string()
                        };
                    });
                }
                Err(e) => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "failed".to_string();
                        d.error = e;
                    });
                }
            }
        });
    }
}

fn is_chat_restricted(chat: &Chat) -> bool {
    match chat {
        Chat::Channel(ch) => ch.raw.noforwards || ch.raw.restricted,
        Chat::Group(g) => match &g.raw {
            tl::enums::Chat::Channel(c) => c.noforwards || c.restricted,
            tl::enums::Chat::Chat(c) => c.noforwards,
            _ => false,
        },
        Chat::User(_) => false,
    }
}

fn broadcast_snapshot_raw(
    downloads: &Arc<StdMutex<Vec<DownloadItem>>>,
    tx: &broadcast::Sender<SseEventMsg>,
) {
    let snap = downloads.lock().unwrap().clone();
    if let Ok(data) = serde_json::to_string(&json!({ "items": snap })) {
        let _ = tx.send(SseEventMsg {
            event: "snapshot",
            data,
        });
    }
}

fn update_dl_item<F: FnOnce(&mut DownloadItem)>(
    downloads: &Arc<StdMutex<Vec<DownloadItem>>>,
    tx: &broadcast::Sender<SseEventMsg>,
    id: &str,
    f: F,
) {
    let updated = {
        let mut list = downloads.lock().unwrap();
        if let Some(d) = list.iter_mut().find(|x| x.id == id) {
            f(d);
            Some(d.clone())
        } else {
            None
        }
    };
    if let Some(item) = updated {
        if let Ok(data) = serde_json::to_string(&json!({ "item": item })) {
            let _ = tx.send(SseEventMsg {
                event: "update",
                data,
            });
        }
    }
}

struct MediaMeta {
    kind: &'static str,
    filename: String,
    mime: String,
    size: u64,
    width: i32,
    height: i32,
    duration: f64,
    has_thumb: bool,
}

fn classify_media(msg: &Message) -> Option<MediaMeta> {
    let media = msg.media()?;
    match media {
        Media::Photo(p) => {
            let sz = p.size().max(0) as u64;
            let thumbs = p.thumbs();
            let (mut w, mut h) = (0, 0);
            for t in &thumbs {
                if let PhotoSize::Size(s) = t {
                    if s.width > w {
                        w = s.width;
                        h = s.height;
                    }
                } else if let PhotoSize::Progressive(s) = t {
                    if s.width > w {
                        w = s.width;
                        h = s.height;
                    }
                }
            }
            Some(MediaMeta {
                kind: "photo",
                filename: format!("photo_{}.jpg", msg.id()),
                mime: "image/jpeg".to_string(),
                size: sz,
                width: w,
                height: h,
                duration: 0.0,
                has_thumb: true,
            })
        }
        Media::Document(doc) => {
            let mime = doc
                .mime_type()
                .unwrap_or("application/octet-stream")
                .to_lowercase();
            let sz = doc.size().max(0) as u64;
            let raw_name = doc.name();
            let name_lc = raw_name.to_lowercase();
            let is_video_ext = [
                ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv", ".wmv", ".3gp",
            ]
            .iter()
            .any(|e| name_lc.ends_with(e));
            let is_img_ext = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"]
                .iter()
                .any(|e| name_lc.ends_with(e));

            let kind = if mime.starts_with("video/") || is_video_ext {
                "video"
            } else if mime.starts_with("image/") || is_img_ext {
                "photo"
            } else {
                "document"
            };
            let eff_mime = if mime == "application/octet-stream" && kind == "video" {
                "video/mp4".to_string()
            } else if mime == "application/octet-stream" && kind == "photo" {
                "image/jpeg".to_string()
            } else {
                mime
            };
            let fname = if !raw_name.trim().is_empty() {
                sanitize_windows_name(
                    raw_name,
                    &format!("{}_{}.{}", kind, msg.id(), ext_for_mime(&eff_mime)),
                )
            } else {
                format!("{}_{}.{}", kind, msg.id(), ext_for_mime(&eff_mime))
            };
            let (w, h) = doc.resolution().unwrap_or((0, 0));
            let duration = doc.duration().unwrap_or(0.0);
            let has_thumb = !doc.thumbs().is_empty() || kind == "photo";
            Some(MediaMeta {
                kind,
                filename: fname,
                mime: eff_mime,
                size: sz,
                width: w,
                height: h,
                duration,
                has_thumb,
            })
        }
        _ => None,
    }
}

/// Probe a video file with `ffprobe` to check if it needs remux or H.264 transcoding.
/// Returns `(needs_work, can_copy_video)` where `can_copy_video = true` means video stream is already
/// standard H.264 8-bit (`yuv420p`, level <= 51) and only needs MP4 container remux.
async fn probe_video_compatibility(path: &Path) -> (bool, bool) {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    let is_mp4 = ext == "mp4";

    let Some(ffprobe) = find_ffprobe() else {
        // Without ffprobe, only convert non-mp4 containers
        return (!is_mp4, true);
    };

    let out = Command::new(ffprobe)
        .args([
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,pix_fmt,level",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            &path.to_string_lossy(),
        ])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .await;

    let Ok(o) = out else {
        return (!is_mp4, true);
    };
    if !o.status.success() {
        return (!is_mp4, false);
    }
    let stdout = String::from_utf8_lossy(&o.stdout);
    let lines: Vec<&str> = stdout.lines().map(str::trim).filter(|s| !s.is_empty()).collect();
    let codec = lines.first().copied().unwrap_or("").to_lowercase();
    let pix_fmt = lines.get(1).copied().unwrap_or("").to_lowercase();
    let level: i32 = lines.get(2).and_then(|s| s.parse().ok()).unwrap_or(41);

    let video_compat = codec == "h264"
        && (pix_fmt.is_empty() || pix_fmt == "yuv420p" || pix_fmt == "yuvj420p")
        && level <= 51;

    if is_mp4 && video_compat {
        (false, true)
    } else {
        (true, video_compat)
    }
}

/// Convert or remux a video file into standard H.264 `yuv420p` + AAC `.mp4` with `+faststart`.
async fn convert_video_to_h264_mp4(src: &Path) -> Result<(PathBuf, bool), String> {
    let (needs_work, can_copy_v) = probe_video_compatibility(src).await;
    if !needs_work {
        return Ok((src.to_path_buf(), false));
    }
    let Some(ffmpeg) = find_ffmpeg() else {
        return Err("Chưa tìm thấy ffmpeg.exe để chuyển đổi video sang MP4 chuẩn.".to_string());
    };

    let target_mp4 = src.with_extension("mp4");
    let tmp_out = src.with_extension("h264_tmp.mp4");

    let mut args: Vec<String> = vec![
        "-y".into(),
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-i".into(),
        src.to_string_lossy().to_string(),
        "-map".into(),
        "0:v:0".into(),
        "-map".into(),
        "0:a:0?".into(),
    ];
    if can_copy_v {
        args.extend(["-c:v".into(), "copy".into()]);
    } else {
        args.extend([
            "-c:v".into(),
            "libx264".into(),
            "-preset".into(),
            "veryfast".into(),
            "-crf".into(),
            "22".into(),
            "-pix_fmt".into(),
            "yuv420p".into(),
            "-profile:v".into(),
            "high".into(),
            "-level".into(),
            "4.1".into(),
        ]);
    }
    args.extend([
        "-c:a".into(),
        "aac".into(),
        "-b:a".into(),
        "192k".into(),
        "-movflags".into(),
        "+faststart".into(),
        tmp_out.to_string_lossy().to_string(),
    ]);

    let out = Command::new(&ffmpeg)
        .args(&args)
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .await
        .map_err(|e| format!("Lỗi chạy ffmpeg: {}", e))?;

    if !out.status.success() || !tmp_out.is_file() {
        let _ = fs::remove_file(&tmp_out);
        let err_msg = String::from_utf8_lossy(&out.stderr).trim().to_string();
        return Err(if err_msg.is_empty() {
            "FFmpeg chuyển đổi MP4 thất bại.".to_string()
        } else {
            format!("FFmpeg lỗi: {}", err_msg.chars().take(200).collect::<String>())
        });
    }

    if src == target_mp4 {
        let _ = fs::remove_file(src);
        fs::rename(&tmp_out, &target_mp4)
            .map_err(|e| format!("Không ghi đè được file MP4 sau chuyển đổi: {}", e))?;
    } else {
        if target_mp4.exists() {
            let _ = fs::remove_file(&target_mp4);
        }
        fs::rename(&tmp_out, &target_mp4)
            .map_err(|e| format!("Không lưu được file MP4 sau chuyển đổi: {}", e))?;
        let _ = fs::remove_file(src);
    }
    Ok((target_mp4, true))
}

fn unique_target_path(dir: &Path, filename: &str) -> PathBuf {
    let base = dir.join(filename);
    if !base.exists() {
        return base;
    }
    let stem = base
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("file")
        .to_string();
    let ext = base
        .extension()
        .and_then(|s| s.to_str())
        .map(|e| format!(".{}", e))
        .unwrap_or_default();
    for i in 1..999 {
        let cand = dir.join(format!("{} ({}){}", stem, i, ext));
        if !cand.exists() {
            return cand;
        }
    }
    dir.join(format!("{}_{}{}", stem, uuid::Uuid::new_v4().simple(), ext))
}

async fn run_single_download(tg: &TelegramState, item: &DownloadItem) -> Result<(PathBuf, bool, String), String> {
    let client = tg.ensure_connected().await?;
    let (chat, msg) = tg.fetch_message(&client, item.chat_id, item.msg_id).await?;
    let media = msg
        .media()
        .ok_or_else(|| format!("Tin nhắn #{} không có tệp đính kèm.", item.msg_id))?;
    let meta = classify_media(&msg)
        .ok_or_else(|| "Định dạng media không hỗ trợ tải xuống.".to_string())?;

    let cfg = tg.load_config();
    let mut target_dir = PathBuf::from(&cfg.download_dir);
    if cfg.organize_by_chat {
        let folder = sanitize_windows_name(
            if item.chat_title.is_empty() {
                chat.name()
            } else {
                &item.chat_title
            },
            &format!("chat_{}", chat.id()),
        );
        target_dir = target_dir.join(folder);
    }
    fs::create_dir_all(&target_dir)
        .map_err(|e| format!("Không tạo được thư mục lưu: {}", e))?;

    let chosen_name = if item.filename.trim().is_empty() || item.filename == "media.bin" {
        meta.filename.clone()
    } else {
        sanitize_windows_name(&item.filename, &meta.filename)
    };

    // Check if identical file already exists with same size -> skip
    let exact_path = target_dir.join(&chosen_name);
    if exact_path.is_file() && meta.size > 0 {
        if let Ok(md) = fs::metadata(&exact_path) {
            if md.len() == meta.size {
                return Ok((exact_path, true, "Đã tồn tại trên máy".to_string()));
            }
        }
    }

    let final_path = unique_target_path(&target_dir, &chosen_name);
    let part_path = final_path.with_extension(format!(
        "{}.part",
        final_path.extension().and_then(|e| e.to_str()).unwrap_or("tmp")
    ));

    update_dl_item(&tg.downloads, &tg.events_tx, &item.id, |d| {
        d.filename = final_path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or(&chosen_name)
            .to_string();
        d.total_bytes = meta.size;
    });

    let Some(mut location) = media_to_input_location(&media) else {
        return Err("Định dạng media không hỗ trợ tải xuống.".to_string());
    };
    let dc_key = format!("m:{}:{}", item.chat_id, item.msg_id);
    let end_byte = if meta.size > 0 { meta.size - 1 } else { u64::MAX / 2 };

    let mut file = tokio::fs::File::create(&part_path)
        .await
        .map_err(|e| format!("Không tạo được file tạm: {}", e))?;

    let mut downloaded = 0u64;
    let started = Instant::now();
    let mut last_emit = Instant::now();
    let mut refreshed_ref = false;

    'dl_outer: loop {
        let mut rx = spawn_parallel_range_reader(
            client.clone(),
            location.clone(),
            downloaded,
            end_byte,
            dc_key.clone(),
            tg.dc_cache.clone(),
        );

        while let Some(chunk_res) = rx.recv().await {
            if tg.cancelled_ids.lock().unwrap().contains(&item.id) {
                drop(rx);
                drop(file);
                let _ = fs::remove_file(&part_path);
                return Err("__CANCELLED__".to_string());
            }
            match chunk_res {
                Ok(chunk) => {
                    file.write_all(&chunk)
                        .await
                        .map_err(|e| format!("Lỗi ghi đĩa: {}", e))?;
                    downloaded = downloaded.saturating_add(chunk.len() as u64);
                    if last_emit.elapsed().as_millis() >= 250 {
                        last_emit = Instant::now();
                        let elapsed = started.elapsed().as_secs_f64().max(0.05);
                        let speed_bps = downloaded as f64 / elapsed;
                        let speed_mbps = ((speed_bps / (1024.0 * 1024.0)) * 100.0).round() / 100.0;
                        let pct = if meta.size > 0 {
                            ((downloaded as f64 / meta.size as f64) * 100.0).min(99.5)
                        } else {
                            50.0
                        };
                        let eta = if meta.size > downloaded && speed_bps > 100.0 {
                            Some(((meta.size - downloaded) as f64 / speed_bps).ceil() as u64)
                        } else {
                            None
                        };
                        update_dl_item(&tg.downloads, &tg.events_tx, &item.id, |d| {
                            d.downloaded_bytes = downloaded;
                            d.progress = (pct * 10.0).round() / 10.0;
                            d.speed_bps = speed_bps;
                            d.speed_mbps = speed_mbps;
                            d.eta_seconds = eta;
                        });
                    }
                }
                Err(ChunkFetchError::FileReferenceExpired) if !refreshed_ref => {
                    refreshed_ref = true;
                    drop(rx);
                    if let Ok((_, fresh_msg)) = tg.fetch_message_fresh(&client, item.chat_id, item.msg_id).await {
                        if let Some(fresh_media) = fresh_msg.media() {
                            if let Some(fresh_loc) = media_to_input_location(&fresh_media) {
                                location = fresh_loc;
                                continue 'dl_outer;
                            }
                        }
                    }
                    drop(file);
                    let _ = fs::remove_file(&part_path);
                    return Err("File reference Telegram đã hết hạn, vui lòng thử lại.".to_string());
                }
                Err(ChunkFetchError::FileReferenceExpired) => {
                    drop(file);
                    let _ = fs::remove_file(&part_path);
                    return Err("File reference Telegram đã hết hạn, vui lòng thử lại.".to_string());
                }
                Err(ChunkFetchError::Fatal(e)) => {
                    drop(file);
                    let _ = fs::remove_file(&part_path);
                    return Err(format!("Lỗi tải từ Telegram: {}", e));
                }
            }
        }
        break 'dl_outer;
    }

    let _ = file.flush().await;
    drop(file);
    fs::rename(&part_path, &final_path)
        .map_err(|e| format!("Không lưu được file hoàn tất: {}", e))?;

    // Optional FFmpeg H.264/MP4 check & conversion (covers non-MP4 AND HEVC/10-bit MP4!)
    if cfg.ensure_h264_mp4 && meta.kind == "video" && find_ffmpeg().is_some() {
        let (needs_work, _) = probe_video_compatibility(&final_path).await;
        if needs_work {
            update_dl_item(&tg.downloads, &tg.events_tx, &item.id, |d| {
                d.status = "converting".to_string();
                d.downloaded_bytes = downloaded;
                d.progress = 99.0;
                d.speed_bps = 0.0;
                d.speed_mbps = 0.0;
                d.eta_seconds = None;
                d.note = "Đang chuyển đổi sang H.264 MP4 chuẩn...".to_string();
            });
            if let Ok((mp4_path, converted)) = convert_video_to_h264_mp4(&final_path).await {
                let note = if converted {
                    "Đã chuyển đổi H.264 MP4".to_string()
                } else {
                    String::new()
                };
                return Ok((mp4_path, false, note));
            }
        }
    }

    Ok((final_path, false, String::new()))
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/modules/telegram/", get(serve_telegram_index))
        .route("/api/auth/status", get(auth_status))
        .route("/api/auth/config", post(auth_config))
        .route("/api/auth/send-code", post(auth_send_code))
        .route("/api/auth/verify-code", post(auth_verify_code))
        .route("/api/auth/verify-password", post(auth_verify_password))
        .route("/api/auth/logout", post(auth_logout))
        .route("/api/dialogs", get(get_dialogs))
        .route("/api/chats/{chat_id}/media", get(get_chat_media))
        .route("/api/chats/{chat_id}/videos", get(get_chat_media))
        .route("/api/chats/{chat_id}/messages/{msg_id}/thumb", get(get_msg_thumb))
        .route("/api/chats/{chat_id}/messages/{msg_id}/preview", get(get_msg_preview))
        .route("/api/chats/{chat_id}/messages/{msg_id}/stream", get(get_msg_stream))
        .route("/api/links/resolve", post(resolve_links))
        .route("/api/downloads", get(list_downloads).post(enqueue_downloads))
        .route("/api/downloads/events", get(downloads_sse))
        .route("/api/downloads/{item_id}/cancel", post(cancel_download))
        .route("/api/downloads/{item_id}/retry", post(retry_download))
        .route("/api/downloads/{item_id}", delete(delete_download))
        .route("/api/downloads/clear", post(clear_downloads))
        .route("/api/downloads/fix-existing", post(fix_existing))
        .route("/api/settings", get(get_settings).put(put_settings))
        .route("/api/system/open-folder", post(open_folder))
}

async fn serve_telegram_index() -> Response {
    let idx = paths().tg_static_dir.join("index.html");
    let raw = fs::read_to_string(&idx)
        .unwrap_or_else(|_| "<h1>Telegram index.html not found</h1>".to_string());
    (
        [
            (header::CONTENT_TYPE, "text/html; charset=utf-8"),
            (header::CACHE_CONTROL, "no-cache, no-store, must-revalidate"),
        ],
        raw,
    )
        .into_response()
}

async fn auth_status(State(st): State<AppState>) -> Json<Value> {
    Json(st.telegram.get_auth_status().await)
}

#[derive(Deserialize)]
struct ApiCfgPayload {
    api_id: i32,
    api_hash: String,
}
#[derive(Deserialize)]
struct PhonePayload {
    phone: String,
}
#[derive(Deserialize)]
struct CodePayload {
    code: String,
}
#[derive(Deserialize)]
struct PasswordPayload {
    password: String,
}
#[derive(Deserialize)]
struct DialogsQuery {
    #[serde(default)]
    search: String,
    #[serde(default = "def_all")]
    filter: String,
    #[serde(default)]
    refresh: String,
}
fn def_all() -> String {
    "all".to_string()
}

#[derive(Deserialize)]
struct MediaQuery {
    #[serde(default = "def_30")]
    limit: usize,
    #[serde(default)]
    offset_id: i32,
    #[serde(default)]
    search: String,
    #[serde(default = "def_all")]
    media_type: String,
    #[serde(default)]
    include_docs: String,
}
fn def_30() -> usize {
    30
}

#[derive(Deserialize)]
struct StreamQuery {
    #[serde(default)]
    compat: String,
    #[serde(default)]
    t: Option<f64>,
}

#[derive(Deserialize)]
struct ResolveLinksPayload {
    text: String,
    #[serde(default)]
    include_album: Option<bool>,
}

#[derive(Deserialize)]
struct EnqueuePayload {
    #[serde(default)]
    items: Vec<Value>,
    #[serde(default)]
    force: bool,
}

#[derive(Deserialize)]
struct SettingsPayload {
    download_dir: String,
    #[serde(default = "def_2")]
    max_concurrent: usize,
    #[serde(default = "def_t")]
    organize_by_chat: bool,
    #[serde(default = "def_t")]
    include_album: bool,
    #[serde(default = "def_t")]
    ensure_h264_mp4: bool,
}
fn def_2() -> usize {
    2
}
fn def_t() -> bool {
    true
}

#[derive(Deserialize)]
struct OpenFolderPayload {
    path: Option<String>,
    #[serde(default)]
    select_file: bool,
}

fn is_truthy(s: &str) -> bool {
    matches!(s.trim().to_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

async fn auth_config(State(st): State<AppState>, Json(p): Json<ApiCfgPayload>) -> Response {
    if p.api_id <= 0 || p.api_hash.trim().len() < 16 {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "API ID hoặc API Hash không hợp lệ." })),
        )
            .into_response();
    }
    let mut cfg = st.telegram.load_config();
    cfg.api_id = p.api_id;
    cfg.api_hash = p.api_hash.trim().to_string();
    st.telegram.save_config(&cfg);
    st.telegram.disconnect().await;
    Json(st.telegram.get_auth_status().await).into_response()
}

async fn auth_send_code(State(st): State<AppState>, Json(p): Json<PhonePayload>) -> Response {
    let phone = p.phone.trim();
    if phone.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "Vui lòng nhập số điện thoại (vd +84912345678)." })),
        )
            .into_response();
    }
    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    };
    match client.request_login_code(phone).await {
        Ok(tok) => {
            *st.telegram.login_token.lock().await = Some(tok);
            Json(json!({ "ok": true, "phone": phone })).into_response()
        }
        Err(e) => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": format!("Không gửi được mã OTP: {}", e) })),
        )
            .into_response(),
    }
}

async fn auth_verify_code(State(st): State<AppState>, Json(p): Json<CodePayload>) -> Response {
    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    };
    let Some(tok) = st.telegram.login_token.lock().await.take() else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "Chưa yêu cầu mã OTP. Hãy gửi mã lại." })),
        )
            .into_response();
    };
    match client.sign_in(&tok, p.code.trim()).await {
        Ok(_) => {
            let _ = client.session().save_to_file(&st.telegram.session_path);
            st.telegram.invalidate_auth_cache().await;
            *st.telegram.dialog_list_cache.lock().await = None;
            Json(json!({
                "ok": true,
                "status": "authorized",
                "needs_password": false,
                "auth": st.telegram.get_auth_status().await,
            }))
            .into_response()
        }
        Err(SignInError::PasswordRequired(pw_tok)) => {
            *st.telegram.password_token.lock().await = Some(pw_tok);
            Json(json!({
                "ok": true,
                "status": "2fa_required",
                "needs_password": true,
            }))
            .into_response()
        }
        Err(e) => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": format!("Mã OTP không hợp lệ: {}", e) })),
        )
            .into_response(),
    }
}

async fn auth_verify_password(State(st): State<AppState>, Json(p): Json<PasswordPayload>) -> Response {
    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    };
    let Some(pw_tok) = st.telegram.password_token.lock().await.take() else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "Phiên 2FA đã hết hạn, vui lòng đăng nhập lại." })),
        )
            .into_response();
    };
    match client.check_password(pw_tok, p.password.trim()).await {
        Ok(_) => {
            let _ = client.session().save_to_file(&st.telegram.session_path);
            st.telegram.invalidate_auth_cache().await;
            *st.telegram.dialog_list_cache.lock().await = None;
            Json(json!({
                "ok": true,
                "status": "authorized",
                "auth": st.telegram.get_auth_status().await,
            }))
            .into_response()
        }
        Err(e) => (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": format!("Mật khẩu 2FA không đúng: {}", e) })),
        )
            .into_response(),
    }
}

async fn auth_logout(State(st): State<AppState>) -> Json<Value> {
    if let Ok(client) = st.telegram.ensure_connected().await {
        let _ = client.sign_out_disconnect().await;
    }
    st.telegram.disconnect().await;
    let _ = fs::remove_file(&st.telegram.session_path);
    Json(st.telegram.get_auth_status().await)
}

async fn get_dialogs(State(st): State<AppState>, Query(q): Query<DialogsQuery>) -> Response {
    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::UNAUTHORIZED, Json(json!({ "detail": e }))).into_response(),
    };
    let force = is_truthy(&q.refresh);
    let dialogs = st.telegram.load_or_refresh_dialogs(&client, force).await;
    let search_lc = q.search.trim().to_lowercase();

    let items: Vec<Value> = dialogs
        .into_iter()
        .filter(|d| q.filter == "all" || q.filter == d.kind)
        .filter(|d| {
            search_lc.is_empty()
                || d.title.to_lowercase().contains(&search_lc)
                || d.username.to_lowercase().contains(&search_lc)
        })
        .take(300)
        .map(|d| {
            json!({
                "id": d.id,
                "title": d.title,
                "type": d.kind,
                "username": if d.username.is_empty() { Value::Null } else { Value::String(d.username) },
                "restricted": d.restricted,
            })
        })
        .collect();

    Json(json!({ "items": items })).into_response()
}

fn media_to_input_location(media: &Media) -> Option<tl::enums::InputFileLocation> {
    match media {
        Media::Photo(p) => p.to_raw_input_location(),
        Media::Document(d) => d.to_raw_input_location(),
        _ => None,
    }
}

fn extract_inline_thumb_jpeg(media: &Media) -> Option<Vec<u8>> {
    let thumbs = match media {
        Media::Photo(p) => p.thumbs(),
        Media::Document(d) => d.thumbs(),
        _ => Vec::new(),
    };
    for t in &thumbs {
        if let PhotoSize::Cached(c) = t {
            if !c.bytes.is_empty() {
                return Some(c.bytes.clone());
            }
        }
    }
    for t in &thumbs {
        if let PhotoSize::Stripped(s) = t {
            if let Some(jpg) = reconstruct_stripped_jpeg(&s.bytes) {
                return Some(jpg);
            }
        }
    }
    None
}

fn serialize_media_msg(chat_id: i64, chat_title: &str, msg: &Message) -> Option<Value> {
    let meta = classify_media(msg)?;
    let msg_id = msg.id();
    let caption = msg.text().to_string();
    let title = if caption.trim().is_empty() {
        meta.filename.clone()
    } else {
        caption.chars().take(80).collect()
    };
    let thumb_blur = msg
        .media()
        .as_ref()
        .and_then(extract_inline_thumb_jpeg)
        .map(|jpg| {
            use base64::Engine;
            format!(
                "data:image/jpeg;base64,{}",
                base64::engine::general_purpose::STANDARD.encode(jpg)
            )
        });
    Some(json!({
        "chat_id": chat_id,
        "chat_title": chat_title,
        "msg_id": msg_id,
        "media_type": meta.kind,
        "file_name": meta.filename,
        "filename": meta.filename,
        "suggested_filename": meta.filename,
        "title": title,
        "caption": caption,
        "mime_type": meta.mime,
        "size": meta.size,
        "size_bytes": meta.size,
        "size_mb": ((meta.size as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
        "width": meta.width,
        "height": meta.height,
        "duration": meta.duration,
        "has_thumb": meta.has_thumb,
        "thumb_blur": thumb_blur,
        "date": msg.date().to_rfc3339(),
        "grouped_id": msg.grouped_id(),
        "thumb_url": format!("/api/chats/{}/messages/{}/thumb", chat_id, msg_id),
        "preview_url": format!("/api/chats/{}/messages/{}/preview", chat_id, msg_id),
        "stream_url": format!("/api/chats/{}/messages/{}/stream", chat_id, msg_id),
    }))
}

async fn get_chat_media(
    State(st): State<AppState>,
    AxumPath(chat_id): AxumPath<i64>,
    Query(q): Query<MediaQuery>,
) -> Response {
    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::UNAUTHORIZED, Json(json!({ "detail": e }))).into_response(),
    };
    let Some(chat) = st.telegram.resolve_chat_by_id(&client, chat_id).await else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Không tìm thấy kênh/nhóm. Hãy bấm Làm mới danh sách Kênh/Nhóm." })),
        )
            .into_response();
    };
    let chat_title = chat.name().to_string();
    let restricted = is_chat_restricted(&chat);
    let inc_docs = is_truthy(&q.include_docs);
    let limit = q.limit.clamp(1, 100);
    let search_lc = q.search.trim().to_lowercase();

    let mut items = Vec::new();
    let mut next_offset = 0i32;
    let mut hit_end = true;

    // Fast path: use Telegram server-side media filter when not mixing generic docs with photos/videos
    let use_server_filter = !inc_docs || q.media_type == "photo";
    if use_server_filter {
        let filter = match q.media_type.as_str() {
            "video" => tl::enums::MessagesFilter::InputMessagesFilterVideo,
            "photo" => tl::enums::MessagesFilter::InputMessagesFilterPhotos,
            _ => tl::enums::MessagesFilter::InputMessagesFilterPhotoVideo,
        };
        let mut iter = client.search_messages(&chat).filter(filter);
        if q.offset_id > 0 {
            iter = iter.offset_id(q.offset_id);
        }
        if !search_lc.is_empty() {
            iter = iter.query(q.search.trim());
        }
        let mut scanned = 0usize;
        while let Ok(Some(msg)) = iter.next().await {
            scanned += 1;
            next_offset = msg.id();
            if let Some(ser) = serialize_media_msg(chat_id, &chat_title, &msg) {
                let kind = ser["media_type"].as_str().unwrap_or("");
                if q.media_type != "all" && q.media_type != kind {
                    continue;
                }
                st.telegram.cache_message(chat_id, &msg).await;
                items.push(ser);
                if items.len() >= limit {
                    hit_end = false;
                    break;
                }
            }
            if scanned >= 1000 {
                hit_end = false;
                break;
            }
        }
    } else {
        // When `include_docs=true` (for videos/photos sent as uncompressed files), scan messages with larger budget
        let mut msgs = client.iter_messages(&chat);
        if q.offset_id > 0 {
            msgs = msgs.offset_id(q.offset_id);
        }
        let mut scanned = 0usize;
        while let Ok(Some(msg)) = msgs.next().await {
            scanned += 1;
            next_offset = msg.id();
            if let Some(ser) = serialize_media_msg(chat_id, &chat_title, &msg) {
                let kind = ser["media_type"].as_str().unwrap_or("");
                if kind == "document" && !inc_docs {
                    continue;
                }
                if q.media_type != "all" && q.media_type != kind {
                    continue;
                }
                if !search_lc.is_empty() {
                    let hay = format!(
                        "{} {}",
                        ser["caption"].as_str().unwrap_or(""),
                        ser["file_name"].as_str().unwrap_or("")
                    )
                    .to_lowercase();
                    if !hay.contains(&search_lc) {
                        continue;
                    }
                }
                st.telegram.cache_message(chat_id, &msg).await;
                items.push(ser);
                if items.len() >= limit {
                    hit_end = false;
                    break;
                }
            }
            if scanned >= 1500 {
                hit_end = false;
                break;
            }
        }
    }

    Json(json!({
        "chat_id": chat_id,
        "chat_title": chat_title,
        "restricted": restricted,
        "items": items,
        "has_more": !hit_end && next_offset > 1,
        "next_offset_id": next_offset,
    }))
    .into_response()
}

async fn get_msg_thumb(
    State(st): State<AppState>,
    AxumPath((chat_id, msg_id)): AxumPath<(i64, i32)>,
) -> Response {
    let cache_path = st
        .telegram
        .thumbs_dir
        .join(format!("{}_{}.jpg", chat_id, msg_id));
    if let Ok(bytes) = tokio::fs::read(&cache_path).await {
        if bytes.len() > 64 {
            return (
                [
                    (header::CONTENT_TYPE, "image/jpeg"),
                    (header::CACHE_CONTROL, "private, max-age=86400"),
                ],
                bytes,
            )
                .into_response();
        }
    }

    let _thumb_permit = match st.telegram.thumb_sem.clone().acquire_owned().await {
        Ok(p) => p,
        Err(_) => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
    };
    if let Ok(bytes) = tokio::fs::read(&cache_path).await {
        if bytes.len() > 64 {
            return (
                [
                    (header::CONTENT_TYPE, "image/jpeg"),
                    (header::CACHE_CONTROL, "private, max-age=86400"),
                ],
                bytes,
            )
                .into_response();
        }
    }

    let Ok(client) = st.telegram.ensure_connected().await else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let Ok((_chat, msg)) = st.telegram.fetch_message(&client, chat_id, msg_id).await else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(media) = msg.media() else {
        return StatusCode::NOT_FOUND.into_response();
    };

    let thumbs = match &media {
        Media::Photo(p) => p.thumbs(),
        Media::Document(d) => d.thumbs(),
        _ => Vec::new(),
    };

    // Prefer real medium JPEG thumbnail (`Size` / `Progressive`) over tiny `Stripped`
    let remote_thumb_loc = thumbs
        .iter()
        .filter(|t| matches!(t, PhotoSize::Size(_) | PhotoSize::Progressive(_)) && t.size() > 0)
        .min_by_key(|t| {
            let sz = t.size() as isize;
            (sz - 40_000).abs()
        })
        .and_then(|t| t.to_raw_input_location());

    let dc_key = format!("m:{}:{}", chat_id, msg_id);
    let mut buf = Vec::new();

    if let Some(loc) = remote_thumb_loc {
        let mut offset = 0u64;
        while offset < 2 * 1024 * 1024 {
            match fetch_mtproto_chunk(
                &client,
                &loc,
                offset,
                MTPROTO_CHUNK_SIZE,
                &dc_key,
                &st.telegram.dc_cache,
            )
            .await
            {
                Ok(chunk) => {
                    let eof = (chunk.len() as u64) < MTPROTO_CHUNK_SIZE;
                    buf.extend_from_slice(&chunk);
                    offset += chunk.len() as u64;
                    if eof || chunk.is_empty() {
                        break;
                    }
                }
                Err(ChunkFetchError::FileReferenceExpired) => {
                    // Refresh cached message once and retry thumb download
                    if let Ok((_, fresh_msg)) = st.telegram.fetch_message_fresh(&client, chat_id, msg_id).await {
                        if let Some(fm) = fresh_msg.media() {
                            let ft = match &fm {
                                Media::Photo(p) => p.thumbs(),
                                Media::Document(d) => d.thumbs(),
                                _ => Vec::new(),
                            };
                            if let Some(floc) = ft
                                .iter()
                                .filter(|t| matches!(t, PhotoSize::Size(_) | PhotoSize::Progressive(_)) && t.size() > 0)
                                .min_by_key(|t| (t.size() as isize - 40_000).abs())
                                .and_then(|t| t.to_raw_input_location())
                            {
                                if let Ok(chunk) = fetch_mtproto_chunk(
                                    &client,
                                    &floc,
                                    0,
                                    MTPROTO_CHUNK_SIZE,
                                    &dc_key,
                                    &st.telegram.dc_cache,
                                )
                                .await
                                {
                                    buf = chunk;
                                }
                            }
                        }
                    }
                    break;
                }
                Err(_) => break,
            }
        }
    }

    // Fallback to inline `Cached` / `Stripped` JPEG or full photo if remote thumb unavailable
    if buf.is_empty() {
        if let Some(inline_jpg) = extract_inline_thumb_jpeg(&media) {
            buf = inline_jpg;
        } else if matches!(media, Media::Photo(_)) {
            if let Some(loc) = media_to_input_location(&media) {
                if let Ok(chunk) = fetch_mtproto_chunk(
                    &client,
                    &loc,
                    0,
                    MTPROTO_CHUNK_SIZE,
                    &dc_key,
                    &st.telegram.dc_cache,
                )
                .await
                {
                    buf = chunk;
                }
            }
        }
    }

    if buf.is_empty() {
        return StatusCode::NOT_FOUND.into_response();
    }
    let _ = fs::write(&cache_path, &buf);
    (
        [
            (header::CONTENT_TYPE, "image/jpeg"),
            (header::CACHE_CONTROL, "private, max-age=86400"),
        ],
        buf,
    )
        .into_response()
}

/// Shared 64-bit Range-capable parallel MTProto media streamer for `/preview` and `/stream`.
/// Fixes both >2GB `i32` overflow and `OFFSET_INVALID` on unbuffered seeks, with 4-way read-ahead.
async fn stream_raw_media(
    st: &AppState,
    chat_id: i64,
    msg_id: i32,
    req_headers: &HeaderMap,
) -> Response {
    let Ok(client) = st.telegram.ensure_connected().await else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let Ok((_chat, msg)) = st.telegram.fetch_message(&client, chat_id, msg_id).await else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(meta) = classify_media(&msg) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(media) = msg.media() else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(location) = media_to_input_location(&media) else {
        return StatusCode::NOT_FOUND.into_response();
    };

    let total_size = meta.size;
    let mime = meta.mime;
    let dc_key = format!("m:{}:{}", chat_id, msg_id);
    let range_hdr = req_headers
        .get(header::RANGE)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);

    let (status, start, end, content_range) = if let (Some(rh), true) = (range_hdr, total_size > 0) {
        if let Some((s, e)) = parse_range_header(&rh, total_size) {
            (
                StatusCode::PARTIAL_CONTENT,
                s,
                e,
                Some(format!("bytes {}-{}/{}", s, e, total_size)),
            )
        } else {
            return Response::builder()
                .status(StatusCode::RANGE_NOT_SATISFIABLE)
                .header(header::CONTENT_RANGE, format!("bytes */{}", total_size))
                .body(Body::empty())
                .unwrap_or_else(|_| StatusCode::RANGE_NOT_SATISFIABLE.into_response());
        }
    } else {
        let e = if total_size > 0 {
            total_size - 1
        } else {
            u64::MAX / 2
        };
        (StatusCode::OK, 0u64, e, None)
    };

    let want_len = if total_size > 0 {
        Some(end.saturating_sub(start).saturating_add(1))
    } else {
        None
    };

    let st_clone = st.clone();
    let dc_cache = st.telegram.dc_cache.clone();

    let stream = async_stream::stream! {
        let mut cur_offset = start;
        let mut cur_loc = location;
        let mut refreshed = false;

        'stream_outer: loop {
            let mut rx = spawn_parallel_range_reader(
                client.clone(),
                cur_loc.clone(),
                cur_offset,
                end,
                dc_key.clone(),
                dc_cache.clone(),
            );
            while let Some(res) = rx.recv().await {
                match res {
                    Ok(chunk) => {
                        cur_offset = cur_offset.saturating_add(chunk.len() as u64);
                        yield Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from(chunk));
                    }
                    Err(ChunkFetchError::FileReferenceExpired) if !refreshed => {
                        refreshed = true;
                        drop(rx);
                        if let Ok((_, fresh_msg)) = st_clone.telegram.fetch_message_fresh(&client, chat_id, msg_id).await {
                            if let Some(fm) = fresh_msg.media() {
                                if let Some(floc) = media_to_input_location(&fm) {
                                    cur_loc = floc;
                                    continue 'stream_outer;
                                }
                            }
                        }
                        break 'stream_outer;
                    }
                    Err(e) => {
                        tracing::warn!("Telegram stream error chat={} msg={} offset={}: {:?}", chat_id, msg_id, cur_offset, e);
                        break 'stream_outer;
                    }
                }
            }
            break 'stream_outer;
        }
    };

    let mut builder = Response::builder()
        .status(status)
        .header(header::CONTENT_TYPE, mime)
        .header(header::ACCEPT_RANGES, "bytes")
        .header(header::CACHE_CONTROL, "private, max-age=3600");
    if let Some(cl) = want_len {
        builder = builder.header(header::CONTENT_LENGTH, cl.to_string());
    }
    if let Some(cr) = content_range {
        builder = builder.header(header::CONTENT_RANGE, cr);
    }
    builder
        .body(Body::from_stream(stream))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

async fn get_msg_preview(
    State(st): State<AppState>,
    AxumPath((chat_id, msg_id)): AxumPath<(i64, i32)>,
    req_headers: HeaderMap,
) -> Response {
    stream_raw_media(&st, chat_id, msg_id, &req_headers).await
}

async fn get_msg_stream(
    State(st): State<AppState>,
    AxumPath((chat_id, msg_id)): AxumPath<(i64, i32)>,
    Query(q): Query<StreamQuery>,
    req_headers: HeaderMap,
) -> Response {
    if !is_truthy(&q.compat) {
        return stream_raw_media(&st, chat_id, msg_id, &req_headers).await;
    }

    // Live H.264 compatibility transcoding (`?compat=1[&t=<sec>]`) for 4K / HEVC / 10-bit / MKV / MOV
    let Some(ffmpeg) = find_ffmpeg() else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": "Chưa tìm thấy ffmpeg.exe để chuyển mã xem trước H.264." })),
        )
            .into_response();
    };

    // FFmpeg pulls from our local 64-bit Range-capable `/stream` so moov-at-end 2.7GB+ MP4 works instantly
    let src_url = format!(
        "{}/api/chats/{}/messages/{}/stream",
        paths().hub_url(),
        chat_id,
        msg_id
    );
    let mut args: Vec<String> = vec![
        "-hide_banner".into(),
        "-loglevel".into(),
        "error".into(),
        "-reconnect".into(),
        "1".into(),
        "-reconnect_streamed".into(),
        "1".into(),
        "-reconnect_delay_max".into(),
        "2".into(),
    ];
    if let Some(seek_sec) = q.t.filter(|v| v.is_finite() && *v > 0.5) {
        args.push("-ss".into());
        args.push(format!("{:.2}", seek_sec));
    }
    args.extend([
        "-i".into(),
        src_url,
        "-map".into(),
        "0:v:0".into(),
        "-map".into(),
        "0:a:0?".into(),
        // Cap live preview transcode to 1080p so 4K/2.7GB HEVC videos start & play smoothly in real time
        "-vf".into(),
        "scale='min(1920,iw)':-2:flags=fast_bilinear".into(),
        "-c:v".into(),
        "libx264".into(),
        "-preset".into(),
        "ultrafast".into(),
        "-tune".into(),
        "zerolatency".into(),
        "-crf".into(),
        "24".into(),
        "-pix_fmt".into(),
        "yuv420p".into(),
        "-profile:v".into(),
        "high".into(),
        "-level".into(),
        "4.1".into(),
        "-c:a".into(),
        "aac".into(),
        "-b:a".into(),
        "128k".into(),
        "-ac".into(),
        "2".into(),
        "-movflags".into(),
        "frag_keyframe+empty_moov+default_base_moof".into(),
        "-f".into(),
        "mp4".into(),
        "pipe:1".into(),
    ]);

    let child = Command::new(ffmpeg)
        .args(&args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .creation_flags(CREATE_NO_WINDOW)
        .spawn();

    let Ok(mut child) = child else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    let Some(mut stdout) = child.stdout.take() else {
        let _ = child.kill().await;
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    if let Some(mut stderr) = child.stderr.take() {
        let st_log = st.clone();
        tokio::spawn(async move {
            let mut err_buf = Vec::new();
            let _ = stderr.read_to_end(&mut err_buf).await;
            let msg = String::from_utf8_lossy(&err_buf).trim().to_string();
            if !msg.is_empty() {
                st_log.log_info(
                    "omnihub.telegram.ffmpeg",
                    &format!("compat stream msg#{}: {}", msg_id, msg.chars().take(280).collect::<String>()),
                );
            }
        });
    }

    let stream = async_stream::stream! {
        let _guard = child; // kill_on_drop terminates ffmpeg immediately when user closes preview
        let mut buf = vec![0u8; 64 * 1024];
        loop {
            match stdout.read(&mut buf).await {
                Ok(0) => break,
                Ok(n) => {
                    yield Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::copy_from_slice(&buf[..n]));
                }
                Err(_) => break,
            }
        }
    };

    Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, "video/mp4")
        .header(header::CACHE_CONTROL, "no-store")
        .body(Body::from_stream(stream))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

async fn resolve_links(
    State(st): State<AppState>,
    Json(p): Json<ResolveLinksPayload>,
) -> Response {
    let (parsed, mut errors) = parse_telegram_links(&p.text, 200);
    if parsed.is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({
                "detail": errors.first().cloned().unwrap_or_else(|| "Không tìm thấy link Telegram hợp lệ.".to_string()),
                "errors": errors,
                "items": [],
                "video_count": 0,
                "photo_count": 0,
                "non_media_count": 0,
            })),
        )
            .into_response();
    }

    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::UNAUTHORIZED, Json(json!({ "detail": e }))).into_response(),
    };

    let cfg = st.telegram.load_config();
    let include_album = p.include_album.unwrap_or(cfg.include_album);

    let mut items = Vec::new();
    let mut seen_keys: HashSet<(i64, i32)> = HashSet::new();
    let mut video_count = 0usize;
    let mut photo_count = 0usize;
    let mut non_media_count = 0usize;

    for link in parsed {
        let chat = match &link.chat_ref {
            ChatRef::Public(uname) => match client.resolve_username(uname).await {
                Ok(Some(c)) => Some(c),
                Ok(None) => {
                    errors.push(format!("Không tìm thấy kênh/nhóm @{}", uname));
                    None
                }
                Err(e) => {
                    errors.push(format!("Lỗi tra cứu @{}: {}", uname, e));
                    None
                }
            },
            ChatRef::Private(cid) => {
                let c = st.telegram.resolve_chat_by_id(&client, *cid).await;
                if c.is_none() {
                    errors.push(format!(
                        "Không tìm thấy kênh riêng tư {} (hãy tham gia kênh và bấm Làm mới danh sách).",
                        cid
                    ));
                }
                c
            }
        };
        let Some(chat) = chat else { continue; };
        let chat_id = chat.id();
        let chat_title = chat.name().to_string();
        st.telegram.dialog_cache.lock().await.insert(chat_id, chat.clone());
        let packed = chat.pack();

        for chunk in link.message_ids.chunks(50) {
            match client.get_messages_by_id(packed, chunk).await {
                Ok(msgs) => {
                    let mut album_probes: Vec<(i32, i64)> = Vec::new();
                    for msg in msgs.into_iter().flatten() {
                        if let Some(gid) = msg.grouped_id() {
                            if include_album && !link.single {
                                album_probes.push((msg.id(), gid));
                            }
                        }
                        if !seen_keys.insert((chat_id, msg.id())) {
                            continue;
                        }
                        if let Some(ser) = serialize_media_msg(chat_id, &chat_title, &msg) {
                            st.telegram.cache_message(chat_id, &msg).await;
                            match ser["media_type"].as_str().unwrap_or("") {
                                "video" => video_count += 1,
                                "photo" => photo_count += 1,
                                _ => {}
                            }
                            items.push(ser);
                        } else {
                            non_media_count += 1;
                        }
                    }

                    // Expand Telegram album (same grouped_id in ±10 message window)
                    let mut seen_groups: HashSet<i64> = HashSet::new();
                    for (anchor_id, gid) in album_probes {
                        if !seen_groups.insert(gid) {
                            continue;
                        }
                        let lo = (anchor_id - 10).max(1);
                        let hi = anchor_id + 10;
                        let ids: Vec<i32> = (lo..=hi).collect();
                        if let Ok(neighbors) = client.get_messages_by_id(packed, &ids).await {
                            for nmsg in neighbors.into_iter().flatten() {
                                if nmsg.grouped_id() == Some(gid) && seen_keys.insert((chat_id, nmsg.id())) {
                                    if let Some(ser) = serialize_media_msg(chat_id, &chat_title, &nmsg) {
                                        st.telegram.cache_message(chat_id, &nmsg).await;
                                        match ser["media_type"].as_str().unwrap_or("") {
                                            "video" => video_count += 1,
                                            "photo" => photo_count += 1,
                                            _ => {}
                                        }
                                        items.push(ser);
                                    }
                                }
                            }
                        }
                    }
                }
                Err(e) => errors.push(format!("Lỗi lấy tin nhắn ({}): {}", link.raw, e)),
            }
        }
    }

    Json(json!({
        "items": items,
        "count": items.len(),
        "video_count": video_count,
        "photo_count": photo_count,
        "non_media_count": non_media_count,
        "errors": errors,
    }))
    .into_response()
}

async fn list_downloads(State(st): State<AppState>) -> Json<Value> {
    let items = st.telegram.downloads.lock().unwrap().clone();
    Json(json!({ "items": items }))
}

async fn downloads_sse(
    State(st): State<AppState>,
) -> Sse<impl futures_util::Stream<Item = Result<Event, Infallible>>> {
    let mut rx = st.telegram.events_tx.subscribe();
    let initial = serde_json::to_string(&json!({
        "items": st.telegram.downloads.lock().unwrap().clone(),
    }))
    .unwrap_or_else(|_| r#"{"items":[]}"#.to_string());

    let stream = async_stream::stream! {
        yield Ok(Event::default().event("snapshot").data(initial));
        loop {
            match rx.recv().await {
                Ok(msg) => {
                    yield Ok(Event::default().event(msg.event).data(msg.data));
                }
                Err(broadcast::error::RecvError::Lagged(_)) => continue,
                Err(broadcast::error::RecvError::Closed) => break,
            }
        }
    };
    Sse::new(stream).keep_alive(KeepAlive::default())
}

async fn enqueue_downloads(State(st): State<AppState>, Json(p): Json<EnqueuePayload>) -> Json<Value> {
    let mut added = Vec::new();
    let mut ids_to_run = Vec::new();
    {
        let mut list = st.telegram.downloads.lock().unwrap();
        for raw in p.items {
            let chat_id = raw.get("chat_id").and_then(|v| v.as_i64()).unwrap_or(0);
            let msg_id = raw.get("msg_id").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            if !p.force
                && chat_id != 0
                && msg_id != 0
                && list.iter().any(|x| {
                    x.chat_id == chat_id
                        && x.msg_id == msg_id
                        && matches!(x.status.as_str(), "queued" | "downloading" | "converting")
                })
            {
                continue;
            }
            let id = uuid::Uuid::new_v4().simple().to_string()[..10].to_string();
            let fname = raw
                .get("suggested_filename")
                .or_else(|| raw.get("file_name"))
                .or_else(|| raw.get("filename"))
                .and_then(|v| v.as_str())
                .filter(|s| !s.trim().is_empty())
                .unwrap_or("media.bin")
                .to_string();
            let total_bytes = raw
                .get("size")
                .or_else(|| raw.get("size_bytes"))
                .and_then(|v| v.as_u64())
                .unwrap_or(0);
            let item = DownloadItem {
                id: id.clone(),
                chat_id,
                chat_title: raw
                    .get("chat_title")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                msg_id,
                title: raw
                    .get("title")
                    .or_else(|| raw.get("caption"))
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or(&fname)
                    .to_string(),
                filename: fname,
                media_type: raw
                    .get("media_type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("video")
                    .to_string(),
                status: "queued".to_string(),
                progress: 0.0,
                downloaded_bytes: 0,
                total_bytes,
                speed_bps: 0.0,
                speed_mbps: 0.0,
                eta_seconds: None,
                file_path: String::new(),
                output_path: String::new(),
                note: String::new(),
                error: String::new(),
            };
            // Push at end because `app.js` reverses `state.downloads` to render newest first
            list.push(item.clone());
            added.push(item);
            ids_to_run.push(id);
        }
    }
    st.telegram.broadcast_snapshot();
    for id in ids_to_run {
        st.telegram.spawn_download_task(id);
    }
    Json(json!({
        "ok": true,
        "count": added.len(),
        "added": added,
    }))
}

async fn cancel_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    st.telegram.cancelled_ids.lock().unwrap().insert(item_id.clone());
    update_dl_item(&st.telegram.downloads, &st.telegram.events_tx, &item_id, |d| {
        d.status = "cancelled".to_string();
        d.speed_bps = 0.0;
        d.speed_mbps = 0.0;
        d.eta_seconds = None;
    });
    Json(json!({ "ok": true }))
}

async fn retry_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    st.telegram.cancelled_ids.lock().unwrap().remove(&item_id);
    let exists = {
        let mut list = st.telegram.downloads.lock().unwrap();
        if let Some(d) = list.iter_mut().find(|x| x.id == item_id) {
            d.status = "queued".to_string();
            d.progress = 0.0;
            d.downloaded_bytes = 0;
            d.error.clear();
            d.note.clear();
            true
        } else {
            false
        }
    };
    st.telegram.broadcast_snapshot();
    if exists {
        st.telegram.spawn_download_task(item_id);
    }
    Json(json!({ "ok": exists }))
}

async fn delete_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    st.telegram.cancelled_ids.lock().unwrap().insert(item_id.clone());
    st.telegram.downloads.lock().unwrap().retain(|x| x.id != item_id);
    st.telegram.broadcast_snapshot();
    Json(json!({ "ok": true }))
}

async fn clear_downloads(State(st): State<AppState>) -> Json<Value> {
    let cleared = {
        let mut list = st.telegram.downloads.lock().unwrap();
        let before = list.len();
        list.retain(|x| matches!(x.status.as_str(), "downloading" | "queued" | "converting"));
        before - list.len()
    };
    st.telegram.broadcast_snapshot();
    Json(json!({ "cleared": cleared }))
}

async fn fix_existing(State(st): State<AppState>) -> Response {
    if find_ffmpeg().is_none() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "Chưa tìm thấy ffmpeg.exe để chuyển đổi video sang MP4 (H.264)." })),
        )
            .into_response();
    }
    let root = PathBuf::from(st.telegram.load_config().download_dir);
    let mut scanned = 0usize;
    let mut to_convert: Vec<PathBuf> = Vec::new();
    let mut stack = vec![root];

    while let Some(dir) = stack.pop() {
        if let Ok(rd) = fs::read_dir(&dir) {
            for ent in rd.flatten() {
                let p = ent.path();
                if p.is_dir() {
                    stack.push(p);
                    continue;
                }
                let ext = p
                    .extension()
                    .and_then(|e| e.to_str())
                    .unwrap_or("")
                    .to_lowercase();
                if matches!(ext.as_str(), "mp4" | "mkv" | "mov" | "webm" | "avi" | "ts" | "flv" | "m4v") {
                    scanned += 1;
                    let (needs_work, _) = probe_video_compatibility(&p).await;
                    if needs_work {
                        to_convert.push(p);
                    }
                }
            }
        }
    }

    let mut queued = 0usize;
    let mut jobs: Vec<(String, PathBuf)> = Vec::new();
    {
        let mut list = st.telegram.downloads.lock().unwrap();
        for p in to_convert {
            let id = uuid::Uuid::new_v4().simple().to_string()[..10].to_string();
            let fname = p
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("video.mp4")
                .to_string();
            let size = fs::metadata(&p).map(|m| m.len()).unwrap_or(0);
            list.push(DownloadItem {
                id: id.clone(),
                chat_id: 0,
                chat_title: "Chuyển đổi H.264 MP4".to_string(),
                msg_id: 0,
                title: fname.clone(),
                filename: fname,
                media_type: "video".to_string(),
                status: "queued".to_string(),
                progress: 0.0,
                downloaded_bytes: size,
                total_bytes: size,
                speed_bps: 0.0,
                speed_mbps: 0.0,
                eta_seconds: None,
                file_path: p.to_string_lossy().to_string(),
                output_path: p.to_string_lossy().to_string(),
                note: "Chờ chuyển sang H.264 MP4".to_string(),
                error: String::new(),
            });
            jobs.push((id, p));
            queued += 1;
        }
    }
    if queued > 0 {
        st.telegram.broadcast_snapshot();
        for (id, p) in jobs {
            st.telegram.spawn_convert_task(id, p);
        }
    }

    Json(json!({
        "ok": true,
        "scanned": scanned,
        "queued": queued,
        "fixed": queued,
    }))
    .into_response()
}

async fn get_settings(State(st): State<AppState>) -> Json<Value> {
    let cfg = st.telegram.load_config();
    let home = std::env::var("USERPROFILE").unwrap_or_else(|_| ".".to_string());
    let presets = vec![
        json!({ "label": "Downloads\\TelegramVideos", "path": format!(r"{}\Downloads\TelegramVideos", home) }),
        json!({ "label": "Videos\\TelegramVideos", "path": format!(r"{}\Videos\TelegramVideos", home) }),
        json!({ "label": "Desktop\\TelegramVideos", "path": format!(r"{}\Desktop\TelegramVideos", home) }),
    ];
    Json(json!({
        "settings": {
            "download_dir": cfg.download_dir,
            "max_concurrent": cfg.max_concurrent,
            "organize_by_chat": cfg.organize_by_chat,
            "include_album": cfg.include_album,
            "ensure_h264_mp4": cfg.ensure_h264_mp4,
        },
        "presets": presets,
        "ffmpeg_enabled": find_ffmpeg().is_some(),
        "cryptg_enabled": true,
    }))
}

async fn put_settings(State(st): State<AppState>, Json(p): Json<SettingsPayload>) -> Json<Value> {
    let mut cfg = st.telegram.load_config();
    cfg.download_dir = p.download_dir;
    cfg.max_concurrent = p.max_concurrent.clamp(1, 5);
    cfg.organize_by_chat = p.organize_by_chat;
    cfg.include_album = p.include_album;
    cfg.ensure_h264_mp4 = p.ensure_h264_mp4;
    st.telegram.save_config(&cfg);
    Json(json!({ "ok": true, "settings": cfg }))
}

async fn open_folder(State(st): State<AppState>, Json(p): Json<OpenFolderPayload>) -> Json<Value> {
    let cfg = st.telegram.load_config();
    let target = p
        .path
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(&cfg.download_dir));
    let _ = fs::create_dir_all(if target.is_file() {
        target.parent().unwrap_or(&target)
    } else {
        &target
    });
    let _ = open_in_explorer(&target, p.select_file);
    Json(json!({ "ok": true, "path": target.to_string_lossy() }))
}
