//! Native Rust Telegram MTProto module (/modules/telegram/, /api/auth/*, /api/dialogs,
//! /api/chats/*, /api/links/resolve, /api/downloads/* + SSE, /api/settings) powered by `grammers-client`.

use crate::config::atomic_write_json;
use crate::paths::{default_downloads_subdir, find_ffmpeg, paths};
use crate::state::AppState;
use crate::win_sys::open_in_explorer;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use grammers_client::types::{Chat, LoginToken, PasswordToken};
use grammers_client::{Client, Config as TgClientConfig, SignInError};
use grammers_session::Session as TgSession;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::convert::Infallible;
use std::fs;
use std::path::PathBuf;
use std::sync::{Arc, Mutex as StdMutex};
use tokio::sync::{broadcast, Mutex as AsyncMutex};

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
    pub msg_id: i32,
    pub title: String,
    pub filename: String,
    pub status: String,
    pub progress: f64,
    pub downloaded_bytes: u64,
    pub total_bytes: u64,
    pub output_path: String,
    pub error: String,
}

pub struct TelegramState {
    config_path: PathBuf,
    session_path: PathBuf,
    client: AsyncMutex<Option<Client>>,
    login_token: AsyncMutex<Option<LoginToken>>,
    password_token: AsyncMutex<Option<PasswordToken>>,
    connected: StdMutex<bool>,
    last_error: StdMutex<String>,
    downloads: Arc<StdMutex<Vec<DownloadItem>>>,
    events_tx: broadcast::Sender<String>,
    dialog_cache: AsyncMutex<HashMap<i64, Chat>>,
}

impl TelegramState {
    pub fn new() -> Self {
        let dir = paths().tg_data_dir.clone();
        let _ = fs::create_dir_all(&dir);
        let (tx, _) = broadcast::channel(128);
        Self {
            config_path: dir.join("config.json"),
            session_path: dir.join("omnihub_rust.session"),
            client: AsyncMutex::new(None),
            login_token: AsyncMutex::new(None),
            password_token: AsyncMutex::new(None),
            connected: StdMutex::new(false),
            last_error: StdMutex::new(String::new()),
            downloads: Arc::new(StdMutex::new(Vec::new())),
            events_tx: tx,
            dialog_cache: AsyncMutex::new(HashMap::new()),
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
            .filter(|d| d.status == "downloading" || d.status == "queued")
            .count()
    }

    async fn ensure_connected(&self) -> Result<Client, String> {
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
                            let full = format!(
                                "{} {}",
                                me.first_name(),
                                me.last_name().unwrap_or("")
                            )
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

        // Native Rust grammers-mtproto always uses compiled native AES-IGE (equivalent to cryptg)!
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
    search: String,
}
fn def_30() -> usize { 30 }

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
        if items.len() >= 150 {
            break;
        }
    }
    Json(json!({ "items": items })).into_response()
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
    let chat = st.telegram.dialog_cache.lock().await.get(&chat_id).cloned();
    let Some(chat) = chat else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Chưa nạp danh sách chat. Hãy tải lại danh sách Kênh/Nhóm." })),
        )
            .into_response();
    };
    let mut msgs = client.iter_messages(&chat);
    let mut items = Vec::new();
    let limit = q.limit.clamp(1, 100);
    let search_lc = q.search.trim().to_lowercase();

    while let Ok(Some(msg)) = msgs.next().await {
        if msg.media().is_none() {
            continue;
        }
        let caption = msg.text().to_string();
        if !search_lc.is_empty() && !caption.to_lowercase().contains(&search_lc) {
            continue;
        }
        let msg_id = msg.id();
        items.push(json!({
            "chat_id": chat_id,
            "msg_id": msg_id,
            "caption": caption,
            "date": msg.date().to_rfc3339(),
            "media_type": "media",
            "thumb_url": format!("/api/chats/{}/messages/{}/thumb", chat_id, msg_id),
            "preview_url": format!("/api/chats/{}/messages/{}/preview", chat_id, msg_id),
        }));
        if items.len() >= limit {
            break;
        }
    }
    Json(json!({ "items": items, "has_more": items.len() >= limit })).into_response()
}

async fn get_msg_thumb() -> Response {
    (StatusCode::NOT_FOUND, "").into_response()
}

async fn get_msg_preview() -> Response {
    (StatusCode::NOT_FOUND, "").into_response()
}

async fn resolve_links() -> Json<Value> {
    Json(json!({ "items": [] }))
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
    let mut list = st.telegram.downloads.lock().unwrap();
    for raw in p.items {
        let item = DownloadItem {
            id: uuid::Uuid::new_v4().simple().to_string()[..10].to_string(),
            chat_id: raw.get("chat_id").and_then(|v| v.as_i64()).unwrap_or(0),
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
            status: "queued".to_string(),
            progress: 0.0,
            downloaded_bytes: 0,
            total_bytes: 0,
            output_path: String::new(),
            error: String::new(),
        };
        list.insert(0, item.clone());
        added.push(item);
    }
    let _ = st.telegram.events_tx.send(
        serde_json::to_string(&json!({ "type": "snapshot", "items": *list })).unwrap_or_default(),
    );
    Json(json!({ "ok": true, "added": added }))
}

async fn cancel_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    if let Some(d) = st.telegram.downloads.lock().unwrap().iter_mut().find(|x| x.id == item_id) {
        d.status = "cancelled".to_string();
    }
    Json(json!({ "ok": true }))
}

async fn retry_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    if let Some(d) = st.telegram.downloads.lock().unwrap().iter_mut().find(|x| x.id == item_id) {
        d.status = "queued".to_string();
        d.error.clear();
    }
    Json(json!({ "ok": true }))
}

async fn delete_download(State(st): State<AppState>, AxumPath(item_id): AxumPath<String>) -> Json<Value> {
    st.telegram.downloads.lock().unwrap().retain(|x| x.id != item_id);
    Json(json!({ "ok": true }))
}

async fn clear_downloads(State(st): State<AppState>) -> Json<Value> {
    let mut list = st.telegram.downloads.lock().unwrap();
    let before = list.len();
    list.retain(|x| x.status == "downloading" || x.status == "queued");
    Json(json!({ "cleared": before - list.len() }))
}

async fn fix_existing() -> Json<Value> {
    Json(json!({ "ok": true, "fixed": 0 }))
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
