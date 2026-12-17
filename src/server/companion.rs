//! Native Rust OmniMedia Companion server (:17892) + Multi-Extension Manager (/api/companion/*).

use crate::config::{atomic_write_json, save_hub_config};
use crate::paths::{default_downloads_subdir, paths};
use crate::server::bots::{build_bot_command, BotEntry};
use crate::state::AppState;
use crate::win_sys::{create_child_job_for_pid, kill_pid, open_in_explorer, WindowsJobObject, CREATE_NO_WINDOW};
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::fs;
use std::io::Write;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::Command;
use tokio::sync::oneshot;
use tower_http::cors::{Any, CorsLayer};

struct CustomProcRuntime {
    pid: Option<u32>,
    status: String,
    job: Option<WindowsJobObject>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CompanionJob {
    pub id: String,
    pub url: String,
    pub title: String,
    pub status: String,
    pub progress: f64,
    pub output_path: String,
    pub error: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ExtensionEntry {
    pub id: String,
    pub name: String,
    pub path: String,
    pub builtin: bool,
    pub managed_copy: bool,
    pub note: String,
    pub companion_mode: String,
    pub companion_script: String,
    pub companion_args: String,
    pub companion_auto_start: bool,
}

impl Default for ExtensionEntry {
    fn default() -> Self {
        Self {
            id: uuid::Uuid::new_v4().simple().to_string()[..10].to_string(),
            name: String::new(),
            path: String::new(),
            builtin: false,
            managed_copy: false,
            note: String::new(),
            companion_mode: "none".to_string(),
            companion_script: String::new(),
            companion_args: String::new(),
            companion_auto_start: false,
        }
    }
}

struct CompanionInner {
    running: bool,
    port: u16,
    output_dir: PathBuf,
    last_error: String,
    shutdown_tx: Option<oneshot::Sender<()>>,
    jobs: Vec<CompanionJob>,
    extensions: Vec<ExtensionEntry>,
    custom_logs: HashMap<String, VecDeque<String>>,
    custom_procs: HashMap<String, CustomProcRuntime>,
}

pub struct CompanionManager {
    inner: Arc<Mutex<CompanionInner>>,
    ext_config_path: PathBuf,
    vault_dir: PathBuf,
    exports_dir: PathBuf,
}

impl CompanionManager {
    pub fn new() -> Self {
        let p = paths();
        let ext_config_path = p.data_dir.join("extensions_registry.json");
        let vault_dir = p.data_dir.join("extensions");
        let exports_dir = p.data_dir.join("extension_exports");
        let _ = fs::create_dir_all(&vault_dir);
        let _ = fs::create_dir_all(&exports_dir);

        let extensions: Vec<ExtensionEntry> = fs::read_to_string(&ext_config_path)
            .ok()
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .and_then(|v| {
                if let Some(arr) = v.get("items") {
                    serde_json::from_value(arr.clone()).ok()
                } else {
                    serde_json::from_value(v).ok()
                }
            })
            .unwrap_or_default();

        let output_dir = default_downloads_subdir("OmniMediaSaver");
        Self {
            inner: Arc::new(Mutex::new(CompanionInner {
                running: false,
                port: p.companion_port,
                output_dir,
                last_error: String::new(),
                shutdown_tx: None,
                jobs: Vec::new(),
                extensions,
                custom_logs: HashMap::new(),
                custom_procs: HashMap::new(),
            })),
            ext_config_path,
            vault_dir,
            exports_dir,
        }
    }

    pub fn is_running(&self) -> bool {
        self.inner.lock().unwrap().running
    }

    pub fn get_status(&self) -> Value {
        let g = self.inner.lock().unwrap();
        let active_jobs = g
            .jobs
            .iter()
            .filter(|j| j.status == "running" || j.status == "queued")
            .count();
        json!({
            "running": g.running,
            "port": g.port,
            "url": format!("http://127.0.0.1:{}", g.port),
            "output_dir": g.output_dir.to_string_lossy(),
            "active_jobs": active_jobs,
            "total_jobs": g.jobs.len(),
            "error": g.last_error,
        })
    }

    pub async fn start(&self) -> bool {
        let port = {
            let g = self.inner.lock().unwrap();
            if g.running {
                return true;
            }
            g.port
        };

        let addr = format!("127.0.0.1:{}", port);
        let listener = match tokio::net::TcpListener::bind(&addr).await {
            Ok(l) => l,
            Err(e) => {
                let mut g = self.inner.lock().unwrap();
                g.last_error = format!("Không mở được cổng {}: {}", port, e);
                g.running = false;
                return false;
            }
        };

        let (tx, rx) = oneshot::channel::<()>();
        let shared = self.inner.clone();
        let comp_app = Router::new()
            .route(
                "/health",
                get({
                    let s = shared.clone();
                    move || {
                        let s = s.clone();
                        async move {
                            let out = s.lock().unwrap().output_dir.to_string_lossy().to_string();
                            Json(json!({ "ok": true, "app": "OmniMedia Companion (Rust)", "output_dir": out }))
                        }
                    }
                }),
            )
            .route(
                "/status",
                get({
                    let s = shared.clone();
                    move || {
                        let s = s.clone();
                        async move {
                            let g = s.lock().unwrap();
                            Json(json!({ "ok": true, "running": g.running, "jobs": g.jobs }))
                        }
                    }
                }),
            )
            .layer(CorsLayer::new().allow_origin(Any).allow_methods(Any).allow_headers(Any));

        {
            let mut g = self.inner.lock().unwrap();
            g.running = true;
            g.last_error.clear();
            g.shutdown_tx = Some(tx);
        }

        let shared_done = self.inner.clone();
        tokio::spawn(async move {
            let _ = axum::serve(listener, comp_app)
                .with_graceful_shutdown(async move {
                    let _ = rx.await;
                })
                .await;
            shared_done.lock().unwrap().running = false;
        });

        tracing::info!("OmniMedia Companion (Rust) running on http://127.0.0.1:{}", port);
        true
    }

    pub async fn stop(&self) {
        let tx = {
            let mut g = self.inner.lock().unwrap();
            g.running = false;
            g.shutdown_tx.take()
        };
        if let Some(t) = tx {
            let _ = t.send(());
        }
    }

    fn save_extensions(&self, exts: &[ExtensionEntry]) {
        let _ = atomic_write_json(&self.ext_config_path, &json!({ "items": exts }));
    }

    pub fn stop_all_custom(&self) {
        let mut g = self.inner.lock().unwrap();
        for rt in g.custom_procs.values_mut() {
            if let Some(job) = rt.job.take() {
                job.terminate_all();
            }
            if let Some(pid) = rt.pid.take() {
                kill_pid(pid);
            }
            rt.status = "stopped".to_string();
        }
    }

    pub fn active_custom_count(&self) -> usize {
        self.inner
            .lock()
            .unwrap()
            .custom_procs
            .values()
            .filter(|r| r.status == "running" && r.pid.is_some())
            .count()
    }

    pub fn start_custom(&self, ext_id: &str) -> Result<Value, (StatusCode, String)> {
        let entry = self
            .inner
            .lock()
            .unwrap()
            .extensions
            .iter()
            .find(|e| e.id == ext_id)
            .cloned()
            .ok_or_else(|| (StatusCode::NOT_FOUND, "Không tìm thấy extension.".to_string()))?;
        if entry.companion_script.trim().is_empty() {
            return Err((StatusCode::BAD_REQUEST, "Chưa cấu hình file script companion cho extension này.".to_string()));
        }
        let bot_like = BotEntry {
            id: entry.id.clone(),
            name: entry.name.clone(),
            path: entry.companion_script.clone(),
            args: entry.companion_args.clone(),
            cwd: entry.path.clone(),
            auto_start: entry.companion_auto_start,
        };
        let (prog, args, cwd) = build_bot_command(&bot_like).map_err(|e| (StatusCode::BAD_REQUEST, e))?;
        let mut child = Command::new(&prog)
            .args(&args)
            .current_dir(&cwd)
            .env("PYTHONUTF8", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| (StatusCode::BAD_REQUEST, format!("Không chạy được companion: {}", e)))?;
        let pid = child.id().unwrap_or(0);
        let job = create_child_job_for_pid(pid);
        {
            let mut g = self.inner.lock().unwrap();
            g.custom_procs.insert(
                ext_id.to_string(),
                CustomProcRuntime { pid: Some(pid), status: "running".to_string(), job },
            );
            let logs = g.custom_logs.entry(ext_id.to_string()).or_insert_with(|| VecDeque::with_capacity(200));
            logs.push_back(format!("--- Khởi chạy custom companion PID {} ---", pid));
        }
        let inner_out = self.inner.clone();
        let id_out = ext_id.to_string();
        if let Some(out) = child.stdout.take() {
            tokio::spawn(async move {
                let mut lines = BufReader::new(out).lines();
                while let Ok(Some(l)) = lines.next_line().await {
                    let mut g = inner_out.lock().unwrap();
                    let d = g.custom_logs.entry(id_out.clone()).or_insert_with(|| VecDeque::with_capacity(200));
                    if d.len() >= 200 { d.pop_front(); }
                    d.push_back(l);
                }
            });
        }
        let inner_w = self.inner.clone();
        let id_w = ext_id.to_string();
        tokio::spawn(async move {
            let _ = child.wait().await;
            let mut g = inner_w.lock().unwrap();
            if let Some(rt) = g.custom_procs.get_mut(&id_w) {
                rt.pid = None;
                rt.job = None;
                rt.status = "stopped".to_string();
            }
        });
        Ok(self.enrich_ext(&entry))
    }

    pub fn stop_custom(&self, ext_id: &str) -> Result<Value, (StatusCode, String)> {
        let entry = {
            let mut g = self.inner.lock().unwrap();
            let e = g
                .extensions
                .iter()
                .find(|x| x.id == ext_id)
                .cloned()
                .ok_or_else(|| (StatusCode::NOT_FOUND, "Không tìm thấy extension.".to_string()))?;
            if let Some(rt) = g.custom_procs.get_mut(ext_id) {
                if let Some(job) = rt.job.take() { job.terminate_all(); }
                if let Some(pid) = rt.pid.take() { kill_pid(pid); }
                rt.status = "stopped".to_string();
            }
            e
        };
        Ok(self.enrich_ext(&entry))
    }

    fn enrich_ext(&self, e: &ExtensionEntry) -> Value {
        let dir = PathBuf::from(&e.path);
        let valid = dir.is_dir();
        let manifest_path = dir.join("manifest.json");
        let manifest: Value = fs::read_to_string(&manifest_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_else(|| json!({}));
        let version = manifest.get("version").and_then(|v| v.as_str()).unwrap_or("");
        let description = manifest.get("description").and_then(|v| v.as_str()).unwrap_or("");
        let manifest_version = manifest.get("manifest_version").and_then(|v| v.as_u64()).unwrap_or(3);
        let (cc_run, cc_status, cc_pid) = {
            let g = self.inner.lock().unwrap();
            if let Some(rt) = g.custom_procs.get(&e.id) {
                (rt.status == "running" && rt.pid.is_some(), rt.status.clone(), rt.pid)
            } else {
                (false, "stopped".to_string(), None)
            }
        };
        json!({
            "id": e.id,
            "name": e.name,
            "path": e.path,
            "builtin": e.builtin,
            "managed_copy": e.managed_copy,
            "note": e.note,
            "valid": valid,
            "version": version,
            "description": description,
            "manifest_version": manifest_version,
            "companion_mode": e.companion_mode,
            "companion_script": e.companion_script,
            "companion_args": e.companion_args,
            "companion_auto_start": e.companion_auto_start,
            "custom_companion": { "running": cc_run, "status": cc_status, "pid": cc_pid },
        })
    }

    pub fn list_extensions(&self) -> Vec<Value> {
        let exts = self.inner.lock().unwrap().extensions.clone();
        exts.iter().map(|e| self.enrich_ext(e)).collect()
    }

    pub fn add_extension(&self, raw_path: &str, name: &str, note: &str) -> Result<Value, String> {
        let mut p = PathBuf::from(raw_path.trim());
        if p.is_file() && p.file_name().and_then(|n| n.to_str()) == Some("manifest.json") {
            if let Some(parent) = p.parent() {
                p = parent.to_path_buf();
            }
        }
        if !p.is_dir() {
            return Err(format!("Không tìm thấy thư mục extension: {}", raw_path));
        }
        let manifest_name = fs::read_to_string(p.join("manifest.json"))
            .ok()
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .and_then(|v| v.get("name").and_then(|n| n.as_str()).map(str::to_string));
        let clean_name = if !name.trim().is_empty() {
            name.trim().to_string()
        } else {
            manifest_name.unwrap_or_else(|| {
                p.file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("Extension")
                    .to_string()
            })
        };
        let entry = ExtensionEntry {
            name: clean_name,
            path: p.to_string_lossy().to_string(),
            note: note.trim().to_string(),
            ..ExtensionEntry::default()
        };
        let mut g = self.inner.lock().unwrap();
        g.extensions.push(entry.clone());
        let snapshot = g.extensions.clone();
        drop(g);
        self.save_extensions(&snapshot);
        Ok(self.enrich_ext(&entry))
    }

    pub fn export_zip(&self, ext_id: &str) -> Result<PathBuf, (StatusCode, String)> {
        let entry = self
            .inner
            .lock()
            .unwrap()
            .extensions
            .iter()
            .find(|e| e.id == ext_id)
            .cloned()
            .ok_or_else(|| (StatusCode::NOT_FOUND, "Không tìm thấy extension.".to_string()))?;
        let src_dir = PathBuf::from(&entry.path);
        if !src_dir.is_dir() {
            return Err((StatusCode::BAD_REQUEST, "Thư mục extension không tồn tại.".to_string()));
        }
        let _ = fs::create_dir_all(&self.exports_dir);
        let safe_name: String = entry
            .name
            .chars()
            .map(|c| if c.is_alphanumeric() || c == '-' || c == '_' { c } else { '_' })
            .collect();
        let zip_path = self.exports_dir.join(format!("{}_{}.zip", safe_name, ext_id));
        let file = fs::File::create(&zip_path)
            .map_err(|e| (StatusCode::BAD_REQUEST, format!("Không tạo được file ZIP: {}", e)))?;
        let mut writer = zip::ZipWriter::new(file);
        let opts = zip::write::SimpleFileOptions::default()
            .compression_method(zip::CompressionMethod::Deflated);

        let mut stack = vec![src_dir.clone()];
        while let Some(dir) = stack.pop() {
            if let Ok(rd) = fs::read_dir(&dir) {
                for ent in rd.flatten() {
                    let p = ent.path();
                    let name = ent.file_name().to_string_lossy().to_lowercase();
                    if matches!(name.as_str(), ".git" | "__pycache__" | "node_modules") {
                        continue;
                    }
                    if p.is_dir() {
                        stack.push(p);
                    } else if let Ok(rel) = p.strip_prefix(&src_dir) {
                        let rel_s = rel.to_string_lossy().replace('\\', "/");
                        if let Ok(bytes) = fs::read(&p) {
                            let _ = writer.start_file(rel_s, opts);
                            let _ = writer.write_all(&bytes);
                        }
                    }
                }
            }
        }
        let _ = writer.finish();
        Ok(zip_path)
    }
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/api/companion/status", get(comp_status))
        .route("/api/companion/toggle", post(comp_toggle))
        .route("/api/companion/jobs", get(comp_jobs))
        .route("/api/companion/jobs/{job_id}/cancel", post(comp_cancel_job))
        .route("/api/companion/output-dir", put(comp_output_dir))
        .route("/api/companion/open-output-dir", post(comp_open_output_dir))
        .route("/api/companion/open-extension-dir", post(comp_open_ext_dir))
        .route("/api/companion/extensions", get(list_exts).post(add_ext))
        .route("/api/companion/extensions/{ext_id}", put(update_ext).delete(delete_ext))
        .route("/api/companion/extensions/{ext_id}/icon", get(ext_icon))
        .route("/api/companion/extensions/{ext_id}/open-folder", post(ext_open_folder))
        .route("/api/companion/extensions/{ext_id}/export-zip", post(ext_export_zip))
        .route("/api/companion/extensions/{ext_id}/companion", put(ext_update_comp))
        .route("/api/companion/extensions/{ext_id}/companion/start", post(ext_comp_start))
        .route("/api/companion/extensions/{ext_id}/companion/stop", post(ext_comp_stop))
        .route("/api/companion/extensions/{ext_id}/companion/restart", post(ext_comp_restart))
        .route("/api/companion/extensions/{ext_id}/companion/logs", get(ext_comp_logs))
        .route("/api/companion/extensions/{ext_id}/companion/logs/clear", post(ext_comp_logs_clear))
}

#[derive(Deserialize)]
struct TogglePayload {
    enabled: Option<bool>,
}
#[derive(Deserialize)]
struct OutputDirPayload {
    output_dir: String,
}
#[derive(Deserialize)]
struct ExtCreatePayload {
    path: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    note: String,
}
#[derive(Deserialize)]
struct ExtUpdatePayload {
    name: Option<String>,
    note: Option<String>,
}
#[derive(Deserialize)]
struct ExtCompPayload {
    companion_mode: String,
    #[serde(default)]
    companion_script: String,
    #[serde(default)]
    companion_args: String,
    #[serde(default)]
    companion_auto_start: bool,
}
#[derive(Deserialize)]
struct LogsQuery {
    #[serde(default = "def_150")]
    lines: usize,
}
fn def_150() -> usize {
    150
}

async fn comp_status(State(st): State<AppState>) -> Json<Value> {
    Json(st.companion.get_status())
}

async fn comp_toggle(
    State(st): State<AppState>,
    payload: Option<Json<TogglePayload>>,
) -> Response {
    let currently = st.companion.is_running();
    let target = payload
        .and_then(|p| p.enabled)
        .unwrap_or(!currently);
    if target && !currently {
        let ok = st.companion.start().await;
        let mut cfg = st.config.lock().unwrap();
        cfg.companion_enabled = ok;
        let _ = save_hub_config(&cfg);
        if !ok {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({ "detail": st.companion.get_status()["error"] })),
            )
                .into_response();
        }
    } else if !target && currently {
        st.companion.stop().await;
        let mut cfg = st.config.lock().unwrap();
        cfg.companion_enabled = false;
        let _ = save_hub_config(&cfg);
    }
    Json(st.companion.get_status()).into_response()
}

async fn comp_jobs(State(st): State<AppState>) -> Json<Value> {
    let jobs = st.companion.inner.lock().unwrap().jobs.clone();
    Json(json!({ "items": jobs }))
}

async fn comp_cancel_job(State(st): State<AppState>, AxumPath(job_id): AxumPath<String>) -> Response {
    let mut g = st.companion.inner.lock().unwrap();
    if let Some(j) = g.jobs.iter_mut().find(|x| x.id == job_id) {
        j.status = "cancelled".to_string();
        return Json(json!({ "job": j.clone() })).into_response();
    }
    (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy tác vụ Companion." }))).into_response()
}

async fn comp_output_dir(State(st): State<AppState>, Json(p): Json<OutputDirPayload>) -> Response {
    let dir = p.output_dir.trim();
    if dir.is_empty() {
        return (StatusCode::BAD_REQUEST, Json(json!({ "detail": "Thư mục lưu không hợp lệ." }))).into_response();
    }
    let path = PathBuf::from(dir);
    let _ = fs::create_dir_all(&path);
    st.companion.inner.lock().unwrap().output_dir = path.clone();
    Json(json!({ "ok": true, "output_dir": path.to_string_lossy() })).into_response()
}

async fn comp_open_output_dir(State(st): State<AppState>) -> Json<Value> {
    let p = st.companion.inner.lock().unwrap().output_dir.clone();
    let _ = fs::create_dir_all(&p);
    let _ = open_in_explorer(&p, false);
    Json(json!({ "ok": true, "output_dir": p.to_string_lossy() }))
}

async fn comp_open_ext_dir() -> Response {
    let ext_dir = paths().app_root.join("extension");
    if !ext_dir.is_dir() {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Không tìm thấy thư mục extension trong OmniHub." })),
        )
            .into_response();
    }
    let _ = open_in_explorer(&ext_dir, false);
    Json(json!({ "ok": true, "extension_dir": ext_dir.to_string_lossy() })).into_response()
}

async fn list_exts(State(st): State<AppState>) -> Json<Value> {
    Json(json!({
        "items": st.companion.list_extensions(),
        "vault_dir": st.companion.vault_dir.to_string_lossy(),
        "custom_running_count": st.companion.active_custom_count(),
    }))
}

async fn add_ext(State(st): State<AppState>, Json(p): Json<ExtCreatePayload>) -> Response {
    match st.companion.add_extension(&p.path, &p.name, &p.note) {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn update_ext(
    State(st): State<AppState>,
    AxumPath(ext_id): AxumPath<String>,
    Json(p): Json<ExtUpdatePayload>,
) -> Response {
    let mut g = st.companion.inner.lock().unwrap();
    let Some(e) = g.extensions.iter_mut().find(|x| x.id == ext_id) else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy extension." }))).into_response();
    };
    if let Some(n) = p.name {
        if !n.trim().is_empty() {
            e.name = n.trim().to_string();
        }
    }
    if let Some(nt) = p.note {
        e.note = nt.trim().to_string();
    }
    let cloned = e.clone();
    let snap = g.extensions.clone();
    drop(g);
    st.companion.save_extensions(&snap);
    Json(json!({ "item": st.companion.enrich_ext(&cloned) })).into_response()
}

async fn delete_ext(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    let mut g = st.companion.inner.lock().unwrap();
    let before = g.extensions.len();
    g.extensions.retain(|x| x.id != ext_id);
    if g.extensions.len() == before {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy extension." }))).into_response();
    }
    let snap = g.extensions.clone();
    drop(g);
    st.companion.save_extensions(&snap);
    Json(json!({ "ok": true })).into_response()
}

async fn ext_icon(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    let entry = st
        .companion
        .inner
        .lock()
        .unwrap()
        .extensions
        .iter()
        .find(|x| x.id == ext_id)
        .cloned();
    if let Some(e) = entry {
        let dir = PathBuf::from(&e.path);
        for cand in ["icon.png", "icons/icon128.png", "icons/icon48.png", "icon128.png"] {
            let p = dir.join(cand);
            if let Ok(bytes) = fs::read(&p) {
                return ([(header::CONTENT_TYPE, "image/png")], bytes).into_response();
            }
        }
    }
    (StatusCode::NOT_FOUND, Json(json!({ "detail": "Extension không có biểu tượng." }))).into_response()
}

async fn ext_open_folder(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    let entry = st
        .companion
        .inner
        .lock()
        .unwrap()
        .extensions
        .iter()
        .find(|x| x.id == ext_id)
        .cloned();
    let Some(e) = entry else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy extension." }))).into_response();
    };
    let p = PathBuf::from(&e.path);
    let _ = open_in_explorer(&p, false);
    Json(json!({ "ok": true, "path": e.path })).into_response()
}

async fn ext_export_zip(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    match st.companion.export_zip(&ext_id) {
        Ok(zip_path) => {
            let _ = open_in_explorer(&zip_path, true);
            Json(json!({ "ok": true, "zip_path": zip_path.to_string_lossy() })).into_response()
        }
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn ext_update_comp(
    State(st): State<AppState>,
    AxumPath(ext_id): AxumPath<String>,
    Json(p): Json<ExtCompPayload>,
) -> Response {
    let mut g = st.companion.inner.lock().unwrap();
    let Some(e) = g.extensions.iter_mut().find(|x| x.id == ext_id) else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy extension." }))).into_response();
    };
    e.companion_mode = p.companion_mode;
    e.companion_script = p.companion_script;
    e.companion_args = p.companion_args;
    e.companion_auto_start = p.companion_auto_start;
    let cloned = e.clone();
    let snap = g.extensions.clone();
    drop(g);
    st.companion.save_extensions(&snap);
    Json(json!({ "item": st.companion.enrich_ext(&cloned) })).into_response()
}

async fn ext_comp_start(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    match st.companion.start_custom(&ext_id) {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn ext_comp_stop(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    match st.companion.stop_custom(&ext_id) {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn ext_comp_restart(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Response {
    let _ = st.companion.stop_custom(&ext_id);
    match st.companion.start_custom(&ext_id) {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn ext_comp_logs(
    State(st): State<AppState>,
    AxumPath(ext_id): AxumPath<String>,
    Query(q): Query<LogsQuery>,
) -> Json<Value> {
    let g = st.companion.inner.lock().unwrap();
    let lines: Vec<String> = g
        .custom_logs
        .get(&ext_id)
        .map(|d| d.iter().rev().take(q.lines).rev().cloned().collect())
        .unwrap_or_default();
    Json(json!({ "lines": lines, "text": lines.join("\n") }))
}

async fn ext_comp_logs_clear(State(st): State<AppState>, AxumPath(ext_id): AxumPath<String>) -> Json<Value> {
    st.companion.inner.lock().unwrap().custom_logs.remove(&ext_id);
    Json(json!({ "ok": true }))
}
