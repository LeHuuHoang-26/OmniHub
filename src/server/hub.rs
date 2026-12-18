//! Hub Shell, Telemetry, Resource Governance (/api/hub/*), and Local AI (/api/ai/*) routes.

use crate::config::{
    get_dir_size_bytes, load_bot_overlay_config, prune_directory_lru, save_bot_overlay_config,
    save_hub_config,
};
use crate::paths::{find_deno, find_ffmpeg, find_llama_server, paths};
use crate::state::{AppState, UiCommand};
use crate::win_sys::{get_process_ram_mb, global_job, query_gpu_vram, trim_working_set};
use axum::extract::{Query, State};
use axum::http::StatusCode;
use axum::response::{Html, IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/", get(serve_hub_shell))
        .route("/api/hub/status", get(hub_status))
        .route("/api/hub/config", get(hub_get_config).put(hub_update_config))
        .route("/api/hub/release-ram", post(hub_release_ram))
        .route("/api/hub/prune-cache", post(hub_prune_cache))
        .route("/api/hub/ocr/unload", post(hub_unload_ocr))
        .route("/api/hub/window/show", post(hub_show_window))
        .route("/api/hub/ui/pending-tab", get(hub_pending_tab))
        .route("/api/hub/bot-overlay/config", get(hub_bot_overlay_config))
        .route("/api/hub/bot-overlay", post(hub_bot_overlay))
        .route("/api/hub/logs", get(hub_logs))
        .route("/api/ai/status", get(ai_status))
        .route("/api/ai/unload", post(ai_unload))
        .route("/api/ai/lumiscan/fix", post(ai_lumiscan_fix))
        .route("/api/ai/lumiscan/ask", post(ai_lumiscan_ask))
        .route("/api/ai/diagnose-logs", post(ai_diagnose_logs))
}

async fn serve_hub_shell(State(st): State<AppState>) -> Html<String> {
    let theme = st.lumiscan.get_theme();
    let idx = paths().web_dir.join("index.html");
    let raw = std::fs::read_to_string(&idx)
        .unwrap_or_else(|_| "<h1>OmniHub web/index.html not found</h1>".to_string());
    let patched = raw.replacen(
        "data-theme=\"light\"",
        &format!("data-theme=\"{}\" data-theme-server=\"1\"", theme),
        1,
    );
    Html(patched)
}

#[derive(Deserialize)]
struct StatusQuery {
    #[serde(default)]
    gpu: String,
}

fn query_truthy(val: &str) -> bool {
    matches!(val.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

async fn hub_status(State(st): State<AppState>, Query(q): Query<StatusQuery>) -> Json<Value> {
    let p = paths();
    let pid = std::process::id();
    let daemon_ram = get_process_ram_mb(pid);
    let cfg = st.config.lock().unwrap().clone();
    let ocr_st = st.ocr.get_status();
    let comp_st = st.companion.get_status();
    let tg_connected = st.telegram.is_connected();
    let tg_jobs = st.telegram.active_job_count();
    let lnk_jobs = st.lnkscan.active_job_count();

    let tg_bytes = get_dir_size_bytes(&p.tg_data_dir.join("thumbs"))
        + get_dir_size_bytes(&p.tg_data_dir.join("previews"))
        + get_dir_size_bytes(&p.data_dir.join("lnkscan_cache"));
    let lumi_bytes = get_dir_size_bytes(&p.lumi_data_dir);

    let mut payload = json!({
        "daemon": {
            "pid": pid,
            "ram_mb": daemon_ram,
            "engine": "rust-native",
            "job_object_active": global_job().is_active(),
            "ffmpeg": find_ffmpeg().is_some(),
            "deno": find_deno().is_some(),
            "llama_server": find_llama_server().is_some(),
        },
        "ui": {
            "running": *st.ui_visible.lock().unwrap(),
            "pid": pid,
            "ram_mb": 0.0,
        },
        "ocr": ocr_st,
        "ai": st.ai.get_status(),
        "companion": comp_st,
        "telegram": {
            "connected": tg_connected,
            "active_jobs": tg_jobs,
        },
        "facebook": {
            "active_jobs": lnk_jobs,
        },
        "bots": {
            "running": st.bots.active_count(),
            "total": st.bots.total_count(),
        },
        "storage": {
            "tg_cache_mb": ((tg_bytes as f64 / (1024.0 * 1024.0)) * 100.0).round() / 100.0,
            "tg_cache_max_mb": cfg.thumb_cache_max_mb,
            "lumiscan_data_kb": ((lumi_bytes as f64 / 1024.0) * 10.0).round() / 10.0,
            "data_dir": p.data_dir.to_string_lossy(),
        },
        "config": cfg,
    });

    if query_truthy(&q.gpu) {
        let gpu = tokio::task::spawn_blocking(query_gpu_vram)
            .await
            .unwrap_or_else(|_| crate::win_sys::GpuVramInfo {
                available: false,
                name: String::new(),
                total_mb: 0,
                used_mb: 0,
                free_mb: 0,
            });
        payload.as_object_mut().unwrap().insert("gpu".to_string(), json!(gpu));
    }

    Json(payload)
}

async fn hub_get_config(State(st): State<AppState>) -> Json<Value> {
    let cfg = st.config.lock().unwrap().clone();
    Json(json!({ "config": cfg }))
}

#[derive(Deserialize)]
struct HubConfigPatch {
    max_downloads: Option<usize>,
    max_ffmpeg: Option<usize>,
    ocr_ttl_sec: Option<u64>,
    ai_ttl_sec: Option<u64>,
    tg_idle_sec: Option<u64>,
    thumb_cache_max_mb: Option<u64>,
    companion_enabled: Option<bool>,
    ai_model_path: Option<String>,
    ai_vram_guard_mb: Option<i64>,
    ai_cpu_threads: Option<usize>,
}

async fn hub_update_config(
    State(st): State<AppState>,
    Json(patch): Json<HubConfigPatch>,
) -> Json<Value> {
    let comp_toggle = patch.companion_enabled;
    let updated = {
        let mut cfg = st.config.lock().unwrap();
        if let Some(v) = patch.max_downloads { cfg.max_downloads = v; }
        if let Some(v) = patch.max_ffmpeg { cfg.max_ffmpeg = v; }
        if let Some(v) = patch.ocr_ttl_sec { cfg.ocr_ttl_sec = v; }
        if let Some(v) = patch.ai_ttl_sec { cfg.ai_ttl_sec = v; }
        if let Some(v) = patch.tg_idle_sec { cfg.tg_idle_sec = v; }
        if let Some(v) = patch.thumb_cache_max_mb { cfg.thumb_cache_max_mb = v; }
        if let Some(v) = patch.companion_enabled { cfg.companion_enabled = v; }
        if let Some(v) = patch.ai_model_path { cfg.ai_model_path = v; }
        if let Some(v) = patch.ai_vram_guard_mb { cfg.ai_vram_guard_mb = v; }
        if let Some(v) = patch.ai_cpu_threads { cfg.ai_cpu_threads = v; }
        cfg.normalize();
        let _ = save_hub_config(&cfg);
        cfg.clone()
    };

    if let Some(want) = comp_toggle {
        if want && !st.companion.is_running() {
            st.companion.start().await;
        } else if !want && st.companion.is_running() {
            st.companion.stop().await;
        }
    }
    Json(json!({ "config": updated }))
}

async fn hub_release_ram(State(st): State<AppState>) -> Json<Value> {
    let pid = std::process::id();
    let before = get_process_ram_mb(pid);
    let mut actions = Vec::new();
    if st.ocr.is_loaded() {
        st.ocr.unload();
        actions.push("ocr_unloaded");
    }
    if st.ai.is_running() {
        st.ai.unload();
        actions.push("ai_unloaded");
    }
    st.lnkscan.clear_media_cache();
    actions.push("lnkscan_cache_cleared");
    trim_working_set();
    let after = get_process_ram_mb(pid);
    Json(json!({
        "ok": true,
        "before_daemon_mb": before,
        "after_daemon_mb": after,
        "actions": actions,
    }))
}

async fn hub_prune_cache(State(st): State<AppState>) -> Json<Value> {
    let max_mb = st.config.lock().unwrap().thumb_cache_max_mb;
    let p = paths();
    let dirs = vec![
        p.tg_data_dir.join("thumbs"),
        p.tg_data_dir.join("previews"),
        p.data_dir.join("lnkscan_cache"),
    ];
    let res = tokio::task::spawn_blocking(move || prune_directory_lru(&dirs, max_mb * 1024 * 1024))
        .await
        .unwrap_or(crate::config::PruneResult {
            deleted: 0,
            freed_mb: 0.0,
            total_mb: 0.0,
        });
    Json(json!(res))
}

async fn hub_unload_ocr(State(st): State<AppState>) -> Json<Value> {
    st.ocr.unload();
    Json(json!({ "ok": true, "ocr": st.ocr.get_status() }))
}

#[derive(Deserialize)]
struct WindowShowPayload {
    tab: Option<String>,
}

async fn hub_show_window(
    State(st): State<AppState>,
    payload: Option<Json<WindowShowPayload>>,
) -> Json<Value> {
    let tab = payload.and_then(|p| p.tab.clone());
    if let Some(ref t) = tab {
        *st.pending_tab.lock().unwrap() = Some(t.clone());
    }
    let ok = st.send_ui_cmd(UiCommand::ShowMain(tab));
    Json(json!({ "ok": ok, "mode": if ok { "desktop" } else { "web" } }))
}

async fn hub_pending_tab(State(st): State<AppState>) -> Json<Value> {
    let tab = st.pending_tab.lock().unwrap().take();
    Json(json!({ "tab": tab }))
}

async fn hub_bot_overlay_config(State(st): State<AppState>) -> Json<Value> {
    let cfg = load_bot_overlay_config();
    Json(json!({
        "bg_mode": cfg.bg_mode,
        "hotkey": cfg.hotkey,
        "active_ui_bot": st.bots.get_active_ui_bot(None),
    }))
}

#[derive(Deserialize)]
struct BotOverlayPayload {
    #[serde(default = "def_set_cfg")]
    action: String,
    bot_id: Option<String>,
    bg_mode: Option<String>,
    hotkey: Option<String>,
}
fn def_set_cfg() -> String {
    "set_config".to_string()
}

async fn hub_bot_overlay(
    State(st): State<AppState>,
    Json(p): Json<BotOverlayPayload>,
) -> Response {
    let prev_hk = load_bot_overlay_config().hotkey;
    let cfg = match save_bot_overlay_config(p.bg_mode.as_deref(), p.hotkey.as_deref()) {
        Ok(c) => c,
        Err(e) => return (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    };
    if cfg.hotkey != prev_hk {
        let _ = st.send_ui_cmd(UiCommand::UpdateHotkey(cfg.hotkey.clone()));
    }
    let active_bot = st.bots.get_active_ui_bot(p.bot_id.as_deref());
    let ui = active_bot.as_ref().and_then(|b| b.get("ui"));
    let act = p.action.trim().to_lowercase();
    let dispatched = match act.as_str() {
        "show_mini" | "toggle_mini" => {
            let Some(url) = ui.and_then(|u| u.get("mini_url")).and_then(|v| v.as_str()) else {
                return (
                    StatusCode::BAD_REQUEST,
                    Json(json!({ "detail": "Không có bot nào đang chạy hỗ trợ Mini-Player." })),
                )
                    .into_response();
            };
            st.send_ui_cmd(UiCommand::ToggleMini {
                url: url.to_string(),
                show_only: act == "show_mini",
            })
        }
        "hide_mini" => st.send_ui_cmd(UiCommand::HideMini),
        "show_chat" | "toggle_chat" => {
            let Some(url) = ui.and_then(|u| u.get("chat_url")).and_then(|v| v.as_str()) else {
                return (
                    StatusCode::BAD_REQUEST,
                    Json(json!({ "detail": "Không có bot nào đang chạy hỗ trợ Quick Chat." })),
                )
                    .into_response();
            };
            st.send_ui_cmd(UiCommand::ToggleChat {
                url: url.to_string(),
                show_only: act == "show_chat",
            })
        }
        "hide_chat" => st.send_ui_cmd(UiCommand::HideChat),
        "show_main" => st.send_ui_cmd(UiCommand::ShowMain(Some("bot".to_string()))),
        _ => true,
    };

    Json(json!({
        "ok": true,
        "bg_mode": cfg.bg_mode,
        "hotkey": cfg.hotkey,
        "dispatched": dispatched,
        "active_ui_bot": active_bot,
    }))
    .into_response()
}

#[derive(Deserialize)]
struct LogQuery {
    #[serde(default = "def_100")]
    lines: usize,
}
fn def_100() -> usize {
    100
}

async fn hub_logs(State(st): State<AppState>, Query(q): Query<LogQuery>) -> Json<Value> {
    let limit = q.lines.clamp(10, 500);
    let mem_logs = st.get_recent_logs(limit);
    if !mem_logs.is_empty() {
        let text = mem_logs.join("\n");
        return Json(json!({ "lines": mem_logs, "text": text }));
    }
    let lp = &paths().log_path;
    if let Ok(raw) = std::fs::read_to_string(lp) {
        let all: Vec<String> = raw.lines().map(str::to_string).collect();
        let skip = all.len().saturating_sub(limit);
        let tail = all[skip..].to_vec();
        return Json(json!({ "lines": tail, "text": tail.join("\n") }));
    }
    Json(json!({ "lines": [], "text": "" }))
}

#[derive(Deserialize)]
struct AiFixPayload {
    #[serde(default)]
    courses: Vec<Value>,
}

#[derive(Deserialize)]
struct AiAskPayload {
    question: String,
}

async fn ai_status(State(st): State<AppState>) -> Json<Value> {
    Json(st.ai.get_status())
}

async fn ai_unload(State(st): State<AppState>) -> Json<Value> {
    st.ai.unload();
    Json(json!({ "ok": true, "ai": st.ai.get_status() }))
}

async fn ai_lumiscan_fix(State(st): State<AppState>, Json(p): Json<AiFixPayload>) -> Response {
    if p.courses.is_empty() {
        return (StatusCode::BAD_REQUEST, Json(json!({ "detail": "Không có môn học nào để chuẩn hóa." }))).into_response();
    }
    let cfg = st.config.lock().unwrap().clone();
    let sample = serde_json::to_string(&p.courses).unwrap_or_default();
    let prompt = format!(
        "Chuẩn hóa chính tả tiếng Việt cho tên môn học/giảng viên trong danh sách JSON sau. Chỉ trả về mảng JSON hợp lệ:\n{}",
        sample
    );
    match st
        .ai
        .chat_completion("Bạn là trợ lý chuẩn hóa dữ liệu thời khóa biểu đại học.", &prompt, 1200, 0.1, &cfg)
        .await
    {
        Ok(reply) => {
            let parsed: Value = serde_json::from_str(&reply).unwrap_or_else(|_| json!(p.courses));
            Json(json!({ "ok": true, "courses": parsed, "raw": reply })).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn ai_lumiscan_ask(State(st): State<AppState>, Json(p): Json<AiAskPayload>) -> Response {
    let q = p.question.trim();
    if q.is_empty() {
        return (StatusCode::BAD_REQUEST, Json(json!({ "detail": "Câu hỏi không được trống." }))).into_response();
    }
    let cfg = st.config.lock().unwrap().clone();
    let app_state = st.lumiscan.get_app_state();
    let prof_json = serde_json::to_string(&app_state["active_profile"]).unwrap_or_default();
    let prompt = format!(
        "Thời khóa biểu hiện tại (JSON):\n{}\n\nCâu hỏi của sinh viên: {}",
        prof_json.chars().take(6000).collect::<String>(),
        q
    );
    match st
        .ai
        .chat_completion("Bạn là trợ lý lịch học LumiScan trả lời ngắn gọn, chính xác bằng tiếng Việt.", &prompt, 600, 0.2, &cfg)
        .await
    {
        Ok(answer) => Json(json!({ "ok": true, "answer": answer })).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn ai_diagnose_logs(State(st): State<AppState>) -> Response {
    let cfg = st.config.lock().unwrap().clone();
    let logs = st.get_recent_logs(60).join("\n");
    let prompt = format!(
        "Hãy phân tích nhanh đoạn log hệ thống OmniHub sau và tóm tắt lỗi (nếu có) cùng cách xử lý ngắn gọn bằng tiếng Việt:\n\n{}",
        logs
    );
    match st
        .ai
        .chat_completion("Bạn là kỹ sư hệ thống Windows/Rust chẩn đoán log.", &prompt, 600, 0.2, &cfg)
        .await
    {
        Ok(diagnosis) => Json(json!({ "ok": true, "diagnosis": diagnosis })).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}
