//! Native Rust Telegram MTProto module powered by `grammers-client`:
//! - Auth (API ID/Hash, OTP, 2FA, persistent session, logout)
//! - Dialogs & media listing (with type/size/mime/pagination)
//! - Disk-cached thumbnails (`/thumb`) & HTTP Range streaming previews (`/preview`)
//! - Link resolver (`/api/links/resolve`) for `t.me/...`, `t.me/c/...`, ranges `10-25`
//! - Concurrent background download worker with live SSE progress, cancel, retry & FFmpeg MP4 remux

pub mod links;

use crate::config::atomic_write_json;
use crate::paths::{default_downloads_subdir, find_ffmpeg, paths};
use crate::state::AppState;
use crate::win_sys::{open_in_explorer, CREATE_NO_WINDOW};
use axum::body::Body;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use grammers_client::types::{Chat, Downloadable, LoginToken, Media, Message, PasswordToken};
use grammers_client::{Client, Config as TgClientConfig, SignInError};
use grammers_session::Session as TgSession;
use links::{ext_for_mime, parse_range_header, parse_telegram_links, sanitize_windows_name, ChatRef};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::convert::Infallible;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Instant;
use tokio::io::AsyncWriteExt;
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
    pub status: String, // queued | downloading | converting | done | cancelled | error
    pub progress: f64,
    pub downloaded_bytes: u64,
    pub total_bytes: u64,
    pub speed_mbps: f64,
    pub output_path: String,
    pub error: String,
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
    cancelled_ids: Arc<StdMutex<std::collections::HashSet<String>>>,
    events_tx: broadcast::Sender<String>,
    dialog_cache: AsyncMutex<HashMap<i64, Chat>>,
    dl_sem: Arc<Semaphore>,
}

impl TelegramState {
    pub fn new() -> Self {
        let dir = paths().tg_data_dir.clone();
        let thumbs_dir = dir.join("thumbs");
        let _ = fs::create_dir_all(&thumbs_dir);
        let (tx, _) = broadcast::channel(256);
        let cfg_path = dir.join("config.json");
        let max_conc = fs::read_to_string(&cfg_path)
            .ok()
            .and_then(|s| serde_json::from_str::<TelegramConfig>(&s).ok())
            .map(|c| c.max_concurrent.clamp(1, 4))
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
            cancelled_ids: Arc::new(StdMutex::new(std::collections::HashSet::new())),
            events_tx: tx,
            dialog_cache: AsyncMutex::new(HashMap::new()),
            dl_sem: Arc::new(Semaphore::new(max_conc)),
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

    async fn resolve_chat_by_id(&self, client: &Client, chat_id: i64) -> Option<Chat> {
        if let Some(c) = self.dialog_cache.lock().await.get(&chat_id).cloned() {
            return Some(c);
        }
        // Refresh dialog cache once to locate chat_id (including -100... stripped channel IDs)
        let stripped = if chat_id < -1_000_000_000_000 {
            (-chat_id) - 1_000_000_000_000
        } else {
            chat_id.abs()
        };
        let mut iter = client.iter_dialogs();
        let mut cache = self.dialog_cache.lock().await;
        let mut found = None;
        while let Ok(Some(dialog)) = iter.next().await {
            let ch = dialog.chat().clone();
            let id = ch.id();
            if id == chat_id || id == stripped {
                found = Some(ch.clone());
            }
            cache.insert(id, ch);
            if cache.len() >= 300 && found.is_some() {
                break;
            }
        }
        found
    }

    async fn fetch_message(&self, client: &Client, chat_id: i64, msg_id: i32) -> Result<(Chat, Message), String> {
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
        Ok((chat, msg))
    }

    pub async fn get_auth_status(&self) -> Value {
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

        // Native Rust grammers-mtproto always uses compiled native AES-IGE (equivalent to cryptg)
        json!({
            "configured": configured,
            "connected": connected,
            "authorized": authorized,
            "cryptg_enabled": true,
            "ffmpeg_enabled": find_ffmpeg().is_some(),
            "api_id": if cfg.api_id > 0 { json!(cfg.api_id) } else { Value::Null },
            "user": user_info,
            "error": self.last_error.lock().unwrap().clone(),
        })
    }

    pub async fn disconnect(&self) {
        *self.client.lock().await = None;
        *self.connected.lock().unwrap() = false;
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
                d.error.clear();
            });

            let res = run_single_download(&tg, &item).await;
            match res {
                Ok(final_path) => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "done".to_string();
                        d.progress = 100.0;
                        d.speed_mbps = 0.0;
                        d.output_path = final_path.to_string_lossy().to_string();
                    });
                }
                Err(err) if err == "__CANCELLED__" => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "cancelled".to_string();
                        d.speed_mbps = 0.0;
                    });
                }
                Err(err) => {
                    update_dl_item(&tg.downloads, &tg.events_tx, &item_id, |d| {
                        d.status = "error".to_string();
                        d.speed_mbps = 0.0;
                        d.error = err;
                    });
                }
            }
        });
    }
}

fn broadcast_snapshot_raw(
    downloads: &Arc<StdMutex<Vec<DownloadItem>>>,
    tx: &broadcast::Sender<String>,
) {
    let snap = downloads.lock().unwrap().clone();
    if let Ok(payload) = serde_json::to_string(&json!({ "type": "snapshot", "items": snap })) {
        let _ = tx.send(payload);
    }
}

fn update_dl_item<F: FnOnce(&mut DownloadItem)>(
    downloads: &Arc<StdMutex<Vec<DownloadItem>>>,
    tx: &broadcast::Sender<String>,
    id: &str,
    f: F,
) {
    {
        let mut list = downloads.lock().unwrap();
        if let Some(d) = list.iter_mut().find(|x| x.id == id) {
            f(d);
        }
    }
    broadcast_snapshot_raw(downloads, tx);
}

fn classify_media(msg: &Message) -> Option<(&'static str, String, String, u64)> {
    let media = msg.media()?;
    match media {
        Media::Photo(p) => {
            let sz = p.size().max(0) as u64;
            Some(("photo", format!("photo_{}.jpg", msg.id()), "image/jpeg".to_string(), sz))
        }
        Media::Document(doc) => {
            let mime = doc.mime_type().unwrap_or("application/octet-stream").to_string();
            let sz = doc.size().max(0) as u64;
            let raw_name = doc.name();
            let kind = if mime.starts_with("video/") {
                "video"
            } else if mime.starts_with("image/") {
                "photo"
            } else {
                "document"
            };
            let fname = if !raw_name.trim().is_empty() {
                sanitize_windows_name(raw_name, &format!("file_{}.{}", msg.id(), ext_for_mime(&mime)))
            } else {
                format!("{}_{}.{}", kind, msg.id(), ext_for_mime(&mime))
            };
            Some((kind, fname, mime, sz))
        }
        _ => None,
    }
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

async fn run_single_download(tg: &TelegramState, item: &DownloadItem) -> Result<PathBuf, String> {
    let client = tg.ensure_connected().await?;
    let (chat, msg) = tg.fetch_message(&client, item.chat_id, item.msg_id).await?;
    let media = msg
        .media()
        .ok_or_else(|| format!("Tin nhắn #{} không có tệp đính kèm.", item.msg_id))?;
    let (kind, detected_name, _mime, total_bytes) = classify_media(&msg)
        .ok_or_else(|| "Định dạng media không hỗ trợ tải xuống.".to_string())?;

    let cfg = tg.load_config();
    let mut target_dir = PathBuf::from(&cfg.download_dir);
    if cfg.organize_by_chat {
        let folder = sanitize_windows_name(
            if item.chat_title.is_empty() { chat.name() } else { &item.chat_title },
            &format!("chat_{}", chat.id()),
        );
        target_dir = target_dir.join(folder);
    }
    fs::create_dir_all(&target_dir)
        .map_err(|e| format!("Không tạo được thư mục lưu: {}", e))?;

    let chosen_name = if item.filename.trim().is_empty() || item.filename == "media.bin" {
        detected_name
    } else {
        sanitize_windows_name(&item.filename, &detected_name)
    };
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
        d.total_bytes = total_bytes;
    });

    let downloadable = Downloadable::Media(media);
    let mut iter = client.iter_download(&downloadable);
    let mut file = tokio::fs::File::create(&part_path)
        .await
        .map_err(|e| format!("Không tạo được file tạm: {}", e))?;

    let mut downloaded = 0u64;
    let started = Instant::now();
    let mut last_emit = Instant::now();

    loop {
        if tg.cancelled_ids.lock().unwrap().contains(&item.id) {
            drop(file);
            let _ = fs::remove_file(&part_path);
            return Err("__CANCELLED__".to_string());
        }
        match iter.next().await {
            Ok(Some(chunk)) => {
                file.write_all(&chunk)
                    .await
                    .map_err(|e| format!("Lỗi ghi đĩa: {}", e))?;
                downloaded = downloaded.saturating_add(chunk.len() as u64);
                if last_emit.elapsed().as_millis() >= 250 {
                    last_emit = Instant::now();
                    let elapsed = started.elapsed().as_secs_f64().max(0.05);
                    let speed = ((downloaded as f64 / (1024.0 * 1024.0)) / elapsed * 100.0).round() / 100.0;
                    let pct = if total_bytes > 0 {
                        ((downloaded as f64 / total_bytes as f64) * 100.0).min(99.5)
                    } else {
                        50.0
                    };
                    update_dl_item(&tg.downloads, &tg.events_tx, &item.id, |d| {
                        d.downloaded_bytes = downloaded;
                        d.progress = (pct * 10.0).round() / 10.0;
                        d.speed_mbps = speed;
                    });
                }
            }
            Ok(None) => break,
            Err(e) => {
                drop(file);
                let _ = fs::remove_file(&part_path);
                return Err(format!("Lỗi tải từ Telegram: {}", e));
            }
        }
    }

    let _ = file.flush().await;
    drop(file);
    fs::rename(&part_path, &final_path)
        .map_err(|e| format!("Không lưu được file hoàn tất: {}", e))?;

    // Optional FFmpeg H.264/MP4 remux for non-MP4 video files
    if cfg.ensure_h264_mp4 && kind == "video" {
        let ext = final_path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_lowercase();
        if matches!(ext.as_str(), "mkv" | "mov" | "webm" | "avi" | "ts" | "flv") {
            if let Some(ffmpeg) = find_ffmpeg() {
                update_dl_item(&tg.downloads, &tg.events_tx, &item.id, |d| {
                    d.status = "converting".to_string();
                    d.progress = 99.0;
                });
                let mp4_path = final_path.with_extension("mp4");
                let out = Command::new(ffmpeg)
                    .args([
                        "-y",
                        "-i",
                        &final_path.to_string_lossy(),
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-movflags",
                        "+faststart",
                        &mp4_path.to_string_lossy(),
                    ])
                    .creation_flags(CREATE_NO_WINDOW)
                    .output()
                    .await;
                if let Ok(o) = out {
                    if o.status.success() && mp4_path.is_file() {
                        let _ = fs::remove_file(&final_path);
                        return Ok(mp4_path);
                    }
                }
            }
        }
    }

    Ok(final_path)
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
}
fn def_all() -> String { "all".to_string() }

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
fn def_30() -> usize { 30 }

#[derive(Deserialize)]
struct ResolveLinksPayload {
    text: String,
}

#[derive(Deserialize)]
struct EnqueuePayload {
    #[serde(default)]
    items: Vec<Value>,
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
fn def_2() -> usize { 2 }
fn def_t() -> bool { true }

#[derive(Deserialize)]
struct OpenFolderPayload {
    path: Option<String>,
    #[serde(default)]
    select_file: bool,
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
            Json(json!({ "ok": true, "needs_password": false, "status": st.telegram.get_auth_status().await })).into_response()
        }
        Err(SignInError::PasswordRequired(pw_tok)) => {
            *st.telegram.password_token.lock().await = Some(pw_tok);
            Json(json!({ "ok": true, "needs_password": true })).into_response()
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
            Json(json!({ "ok": true, "status": st.telegram.get_auth_status().await })).into_response()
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
    let mut iter = client.iter_dialogs();
    let mut items = Vec::new();
    let mut cache = st.telegram.dialog_cache.lock().await;
    let search_lc = q.search.trim().to_lowercase();

    while let Ok(Some(dialog)) = iter.next().await {
        let chat = dialog.chat().clone();
        let kind = match &chat {
            Chat::Channel(_) => "channel",
            Chat::Group(_) => "group",
            Chat::User(_) => "user",
        };
        if q.filter != "all" && q.filter != kind {
            continue;
        }
        let title = chat.name().to_string();
        if !search_lc.is_empty() && !title.to_lowercase().contains(&search_lc) {
            continue;
        }
        let id = chat.id();
        cache.insert(id, chat);
        items.push(json!({
            "id": id,
            "title": title,
            "type": kind,
            "restricted": false,
        }));
        if items.len() >= 200 {
            break;
        }
    }
    Json(json!({ "items": items })).into_response()
}

fn serialize_media_msg(chat_id: i64, chat_title: &str, msg: &Message) -> Option<Value> {
    let (kind, fname, mime, sz) = classify_media(msg)?;
    let msg_id = msg.id();
    Some(json!({
        "chat_id": chat_id,
        "chat_title": chat_title,
        "msg_id": msg_id,
        "caption": msg.text(),
        "title": if msg.text().trim().is_empty() { fname.clone() } else { msg.text().chars().take(80).collect() },
        "filename": fname,
        "mime_type": mime,
        "size_bytes": sz,
        "size_mb": ((sz as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
        "date": msg.date().to_rfc3339(),
        "media_type": kind,
        "thumb_url": format!("/api/chats/{}/messages/{}/thumb", chat_id, msg_id),
        "preview_url": format!("/api/chats/{}/messages/{}/preview", chat_id, msg_id),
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
            Json(json!({ "detail": "Không tìm thấy kênh/nhóm. Hãy tải lại danh sách Kênh/Nhóm." })),
        )
            .into_response();
    };
    let chat_title = chat.name().to_string();
    let mut msgs = client.iter_messages(&chat);
    if q.offset_id > 0 {
        msgs = msgs.offset_id(q.offset_id);
    }
    let inc_docs = matches!(q.include_docs.trim().to_lowercase().as_str(), "1" | "true" | "yes");
    let mut items = Vec::new();
    let mut next_offset = 0i32;
    let limit = q.limit.clamp(1, 100);
    let search_lc = q.search.trim().to_lowercase();
    let mut scanned = 0usize;

    while let Ok(Some(msg)) = msgs.next().await {
        scanned += 1;
        next_offset = msg.id();
        if let Some(serialized) = serialize_media_msg(chat_id, &chat_title, &msg) {
            let kind = serialized["media_type"].as_str().unwrap_or("");
            if kind == "document" && !inc_docs {
                continue;
            }
            if q.media_type != "all" && q.media_type != kind {
                continue;
            }
            if !search_lc.is_empty() {
                let hay = format!(
                    "{} {}",
                    serialized["caption"].as_str().unwrap_or(""),
                    serialized["filename"].as_str().unwrap_or("")
                )
                .to_lowercase();
                if !hay.contains(&search_lc) {
                    continue;
                }
            }
            items.push(serialized);
            if items.len() >= limit {
                break;
            }
        }
        if scanned >= 400 {
            break;
        }
    }
    Json(json!({
        "items": items,
        "has_more": items.len() >= limit,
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
    if let Ok(bytes) = fs::read(&cache_path) {
        return (
            [
                (header::CONTENT_TYPE, "image/jpeg"),
                (header::CACHE_CONTROL, "private, max-age=86400"),
            ],
            bytes,
        )
            .into_response();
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
    // Pick smallest non-empty downloadable thumb for instant grid loading
    let chosen = thumbs
        .into_iter()
        .filter(|t| t.size() > 0 && t.size() <= 150_000)
        .min_by_key(|t| t.size());

    let downloadable = if let Some(t) = chosen {
        Downloadable::PhotoSize(t)
    } else if matches!(media, Media::Photo(_)) {
        Downloadable::Media(media)
    } else {
        return StatusCode::NOT_FOUND.into_response();
    };

    let mut iter = client.iter_download(&downloadable);
    let mut buf = Vec::new();
    while let Ok(Some(chunk)) = iter.next().await {
        buf.extend_from_slice(&chunk);
        if buf.len() > 2 * 1024 * 1024 {
            break;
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

async fn get_msg_preview(
    State(st): State<AppState>,
    AxumPath((chat_id, msg_id)): AxumPath<(i64, i32)>,
    req_headers: HeaderMap,
) -> Response {
    let Ok(client) = st.telegram.ensure_connected().await else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let Ok((_chat, msg)) = st.telegram.fetch_message(&client, chat_id, msg_id).await else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some((_kind, _fname, mime, total_size)) = classify_media(&msg) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let Some(media) = msg.media() else {
        return StatusCode::NOT_FOUND.into_response();
    };

    let downloadable = Downloadable::Media(media);
    let range_hdr = req_headers
        .get(header::RANGE)
        .and_then(|v| v.to_str().ok())
        .map(str::to_string);

    if let (Some(rh), true) = (range_hdr, total_size > 0) {
        if let Some((start, end)) = parse_range_header(&rh, total_size) {
            let align = 4096u64;
            let skip_chunks = (start / align) as i32;
            let mut drop_prefix = (start % align) as usize;
            let want_len = (end - start + 1) as usize;
            let mut iter = client
                .iter_download(&downloadable)
                .chunk_size(4096)
                .skip_chunks(skip_chunks)
                .chunk_size(256 * 1024);

            let stream = async_stream::stream! {
                let mut remaining = want_len;
                while remaining > 0 {
                    match iter.next().await {
                        Ok(Some(mut chunk)) => {
                            if drop_prefix > 0 {
                                if chunk.len() <= drop_prefix {
                                    drop_prefix -= chunk.len();
                                    continue;
                                }
                                chunk = chunk.split_off(drop_prefix);
                                drop_prefix = 0;
                            }
                            if chunk.len() > remaining {
                                chunk.truncate(remaining);
                            }
                            remaining -= chunk.len();
                            yield Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from(chunk));
                        }
                        _ => break,
                    }
                }
            };
            return Response::builder()
                .status(StatusCode::PARTIAL_CONTENT)
                .header(header::CONTENT_TYPE, mime)
                .header(header::ACCEPT_RANGES, "bytes")
                .header(header::CONTENT_LENGTH, want_len.to_string())
                .header(
                    header::CONTENT_RANGE,
                    format!("bytes {}-{}/{}", start, end, total_size),
                )
                .body(Body::from_stream(stream))
                .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
        }
    }

    let mut iter = client.iter_download(&downloadable).chunk_size(256 * 1024);
    let stream = async_stream::stream! {
        while let Ok(Some(chunk)) = iter.next().await {
            yield Ok::<bytes::Bytes, std::io::Error>(bytes::Bytes::from(chunk));
        }
    };
    let mut builder = Response::builder()
        .status(StatusCode::OK)
        .header(header::CONTENT_TYPE, mime)
        .header(header::ACCEPT_RANGES, "bytes");
    if total_size > 0 {
        builder = builder.header(header::CONTENT_LENGTH, total_size.to_string());
    }
    builder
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
            })),
        )
            .into_response();
    }

    let client = match st.telegram.ensure_connected().await {
        Ok(c) => c,
        Err(e) => return (StatusCode::UNAUTHORIZED, Json(json!({ "detail": e }))).into_response(),
    };

    let mut items = Vec::new();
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
                    errors.push(format!("Không tìm thấy kênh riêng tư {} (hãy tham gia kênh và tải lại danh sách).", cid));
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
                    for msg in msgs.into_iter().flatten() {
                        if let Some(ser) = serialize_media_msg(chat_id, &chat_title, &msg) {
                            items.push(ser);
                        }
                    }
                }
                Err(e) => errors.push(format!("Lỗi lấy tin nhắn ({}): {}", link.raw, e)),
            }
        }
    }

    Json(json!({ "items": items, "errors": errors, "count": items.len() })).into_response()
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
        "type": "snapshot",
        "items": st.telegram.downloads.lock().unwrap().clone(),
    }))
    .unwrap_or_else(|_| "{}".to_string());

    let stream = async_stream::stream! {
        yield Ok(Event::default().data(initial));
        while let Ok(msg) = rx.recv().await {
            yield Ok(Event::default().data(msg));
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
            let id = uuid::Uuid::new_v4().simple().to_string()[..10].to_string();
            let item = DownloadItem {
                id: id.clone(),
                chat_id: raw.get("chat_id").and_then(|v| v.as_i64()).unwrap_or(0),
                chat_title: raw
                    .get("chat_title")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                msg_id: raw.get("msg_id").and_then(|v| v.as_i64()).unwrap_or(0) as i32,
                title: raw
                    .get("title")
                    .or_else(|| raw.get("caption"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("Telegram Media")
                    .to_string(),
                filename: raw
                    .get("filename")
                    .and_then(|v| v.as_str())
                    .unwrap_or("media.bin")
                    .to_string(),
                media_type: raw
                    .get("media_type")
                    .and_then(|v| v.as_str())
                    .unwrap_or("video")
                    .to_string(),
                status: "queued".to_string(),
                progress: 0.0,
                downloaded_bytes: 0,
                total_bytes: raw.get("size_bytes").and_then(|v| v.as_u64()).unwrap_or(0),
                speed_mbps: 0.0,
                output_path: String::new(),
                error: String::new(),
            };
            list.insert(0, item.clone());
            added.push(item);
            if st.telegram.is_connected() || st.telegram.session_path.is_file() {
                ids_to_run.push(id);
            }
        }
    }
    st.telegram.broadcast_snapshot();
    for id in ids_to_run {
        st.telegram.spawn_download_task(id);
    }
    Json(json!({ "ok": true, "added": added }))
}

async fn cancel_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    st.telegram.cancelled_ids.lock().unwrap().insert(item_id.clone());
    update_dl_item(&st.telegram.downloads, &st.telegram.events_tx, &item_id, |d| {
        d.status = "cancelled".to_string();
        d.speed_mbps = 0.0;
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
            d.error.clear();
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
    let Some(ffmpeg) = find_ffmpeg() else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({ "detail": "Chưa tìm thấy ffmpeg.exe để chuyển đổi MP4." })),
        )
            .into_response();
    };
    let root = PathBuf::from(st.telegram.load_config().download_dir);
    let mut fixed = 0usize;
    let mut stack = vec![root];
    while let Some(dir) = stack.pop() {
        if let Ok(rd) = fs::read_dir(&dir) {
            for ent in rd.flatten() {
                let p = ent.path();
                if p.is_dir() {
                    stack.push(p);
                    continue;
                }
                let ext = p.extension().and_then(|e| e.to_str()).unwrap_or("").to_lowercase();
                if matches!(ext.as_str(), "mkv" | "mov" | "webm" | "avi" | "ts" | "flv") {
                    let mp4 = p.with_extension("mp4");
                    if mp4.exists() {
                        continue;
                    }
                    let out = Command::new(&ffmpeg)
                        .args([
                            "-y", "-i", &p.to_string_lossy(),
                            "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart",
                            &mp4.to_string_lossy(),
                        ])
                        .creation_flags(CREATE_NO_WINDOW)
                        .output()
                        .await;
                    if let Ok(o) = out {
                        if o.status.success() && mp4.is_file() {
                            let _ = fs::remove_file(&p);
                            fixed += 1;
                        }
                    }
                }
            }
        }
    }
    Json(json!({ "ok": true, "fixed": fixed })).into_response()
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
        "download_dir": cfg.download_dir,
        "max_concurrent": cfg.max_concurrent,
        "organize_by_chat": cfg.organize_by_chat,
        "include_album": cfg.include_album,
        "ensure_h264_mp4": cfg.ensure_h264_mp4,
        "presets": presets,
        "ffmpeg_enabled": find_ffmpeg().is_some(),
        "cryptg_enabled": true,
    }))
}

async fn put_settings(State(st): State<AppState>, Json(p): Json<SettingsPayload>) -> Json<Value> {
    let mut cfg = st.telegram.load_config();
    cfg.download_dir = p.download_dir;
    cfg.max_concurrent = p.max_concurrent.clamp(1, 4);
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
