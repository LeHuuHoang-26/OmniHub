//! Native Rust Background Bot Manager (/api/bots/*) with Windows Job Objects,
//! [OMNIHUB_BOT_UI] stdout manifest parser, log ring buffer, and HTTP chat proxy.

use crate::config::atomic_write_json;
use crate::paths::{find_deno, paths, which_in_path};
use crate::state::AppState;
use crate::win_sys::{
    create_child_job_for_pid, get_process_tree_ram_mb, kill_pid, open_in_explorer,
    WindowsJobObject, CREATE_NO_WINDOW,
};
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use chrono::Local;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Instant;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::Command;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BotEntry {
    pub id: String,
    pub name: String,
    pub path: String,
    #[serde(default)]
    pub args: String,
    #[serde(default)]
    pub cwd: String,
    #[serde(default)]
    pub auto_start: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BotUiManifest {
    pub view_url: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mini_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chat_url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chat_api: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state_api: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hotkey: Option<String>,
    #[serde(default)]
    pub supports_queue: bool,
}

struct BotRuntime {
    status: String,
    pid: Option<u32>,
    started_at: Option<Instant>,
    exit_code: Option<i32>,
    last_error: String,
    logs: VecDeque<String>,
    job: Option<WindowsJobObject>,
    ui_manifest: Option<BotUiManifest>,
    stopping: bool,
}

impl Default for BotRuntime {
    fn default() -> Self {
        Self {
            status: "stopped".to_string(),
            pid: None,
            started_at: None,
            exit_code: None,
            last_error: String::new(),
            logs: VecDeque::with_capacity(300),
            job: None,
            ui_manifest: None,
            stopping: false,
        }
    }
}

impl BotRuntime {
    fn push_log(&mut self, line: impl Into<String>) {
        let ts = Local::now().format("%H:%M:%S");
        if self.logs.len() >= 300 {
            self.logs.pop_front();
        }
        self.logs.push_back(format!("[{}] {}", ts, line.into()));
    }
}

pub struct BotManager {
    config_path: PathBuf,
    entries: Mutex<Vec<BotEntry>>,
    runtimes: Mutex<HashMap<String, Arc<Mutex<BotRuntime>>>>,
    http: reqwest::Client,
}

impl BotManager {
    pub fn new() -> Self {
        let config_path = paths().data_dir.join("bots_config.json");
        let entries: Vec<BotEntry> = std::fs::read_to_string(&config_path)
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
        let mut runtimes = HashMap::new();
        for e in &entries {
            runtimes.insert(e.id.clone(), Arc::new(Mutex::new(BotRuntime::default())));
        }
        Self {
            config_path,
            entries: Mutex::new(entries),
            runtimes: Mutex::new(runtimes),
            http: reqwest::Client::builder()
                .timeout(std::time::Duration::from_secs(20))
                .build()
                .unwrap_or_default(),
        }
    }

    fn save_locked(&self, entries: &[BotEntry]) {
        let _ = atomic_write_json(&self.config_path, &json!({ "items": entries }));
    }

    fn get_runtime(&self, id: &str) -> Arc<Mutex<BotRuntime>> {
        let mut map = self.runtimes.lock().unwrap();
        map.entry(id.to_string())
            .or_insert_with(|| Arc::new(Mutex::new(BotRuntime::default())))
            .clone()
    }

    fn serialize_entry(&self, entry: &BotEntry) -> Value {
        let rt_arc = self.get_runtime(&entry.id);
        let rt = rt_arc.lock().unwrap();
        let running = rt.status == "running" && rt.pid.is_some();
        let ram_mb = if running {
            rt.pid.map(get_process_tree_ram_mb).unwrap_or(0.0)
        } else {
            0.0
        };
        let uptime_sec = if running {
            rt.started_at.map(|t| t.elapsed().as_secs()).unwrap_or(0)
        } else {
            0
        };
        json!({
            "id": entry.id,
            "name": entry.name,
            "path": entry.path,
            "args": entry.args,
            "cwd": entry.cwd,
            "auto_start": entry.auto_start,
            "running": running,
            "status": rt.status,
            "pid": rt.pid,
            "ram_mb": ram_mb,
            "uptime_sec": uptime_sec,
            "exit_code": rt.exit_code,
            "last_error": rt.last_error,
            "log_count": rt.logs.len(),
            "ui": rt.ui_manifest,
        })
    }

    pub fn list_bots(&self) -> Vec<Value> {
        let entries = self.entries.lock().unwrap().clone();
        entries.iter().map(|e| self.serialize_entry(e)).collect()
    }

    pub fn active_count(&self) -> usize {
        let entries = self.entries.lock().unwrap().clone();
        entries
            .iter()
            .filter(|e| {
                let rt = self.get_runtime(&e.id);
                let g = rt.lock().unwrap();
                g.status == "running" && g.pid.is_some()
            })
            .count()
    }

    pub fn total_count(&self) -> usize {
        self.entries.lock().unwrap().len()
    }

    pub fn get_active_ui_bot(&self, preferred_id: Option<&str>) -> Option<Value> {
        let entries = self.entries.lock().unwrap().clone();
        if let Some(pid) = preferred_id {
            if let Some(e) = entries.iter().find(|x| x.id == pid) {
                let rt = self.get_runtime(&e.id);
                let g = rt.lock().unwrap();
                if g.status == "running" && g.ui_manifest.is_some() {
                    drop(g);
                    return Some(self.serialize_entry(e));
                }
            }
        }
        for e in &entries {
            let rt = self.get_runtime(&e.id);
            let g = rt.lock().unwrap();
            if g.status == "running" && g.ui_manifest.is_some() {
                drop(g);
                return Some(self.serialize_entry(e));
            }
        }
        None
    }

    pub fn add_bot(
        &self,
        path: &str,
        name: &str,
        args: &str,
        cwd: &str,
        auto_start: bool,
    ) -> Result<Value, String> {
        let target = PathBuf::from(path.trim());
        if !target.is_file() {
            return Err(format!("Không tìm thấy tệp bot: {}", path));
        }
        let clean_name = if name.trim().is_empty() {
            target
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("Bot")
                .to_string()
        } else {
            name.trim().to_string()
        };
        let entry = BotEntry {
            id: uuid::Uuid::new_v4().simple().to_string()[..10].to_string(),
            name: clean_name,
            path: target.to_string_lossy().to_string(),
            args: args.trim().to_string(),
            cwd: cwd.trim().to_string(),
            auto_start,
        };
        let mut list = self.entries.lock().unwrap();
        list.push(entry.clone());
        self.save_locked(&list);
        drop(list);
        Ok(self.serialize_entry(&entry))
    }

    pub fn update_bot(
        &self,
        bot_id: &str,
        name: Option<String>,
        path: Option<String>,
        args: Option<String>,
        cwd: Option<String>,
        auto_start: Option<bool>,
    ) -> Result<Value, (StatusCode, String)> {
        let mut list = self.entries.lock().unwrap();
        let Some(entry) = list.iter_mut().find(|e| e.id == bot_id) else {
            return Err((StatusCode::NOT_FOUND, "Không tìm thấy bot.".to_string()));
        };
        if let Some(n) = name {
            if !n.trim().is_empty() {
                entry.name = n.trim().to_string();
            }
        }
        if let Some(p) = path {
            if !p.trim().is_empty() {
                if !Path::new(p.trim()).is_file() {
                    return Err((StatusCode::BAD_REQUEST, format!("Không tìm thấy tệp bot: {}", p)));
                }
                entry.path = p.trim().to_string();
            }
        }
        if let Some(a) = args {
            entry.args = a.trim().to_string();
        }
        if let Some(c) = cwd {
            entry.cwd = c.trim().to_string();
        }
        if let Some(auto) = auto_start {
            entry.auto_start = auto;
        }
        let cloned = entry.clone();
        self.save_locked(&list);
        drop(list);
        Ok(self.serialize_entry(&cloned))
    }

    pub async fn start_bot(&self, bot_id: &str) -> Result<Value, (StatusCode, String)> {
        let entry = {
            let list = self.entries.lock().unwrap();
            list.iter()
                .find(|e| e.id == bot_id)
                .cloned()
                .ok_or_else(|| (StatusCode::NOT_FOUND, "Không tìm thấy bot.".to_string()))?
        };

        let rt_arc = self.get_runtime(bot_id);
        {
            let rt = rt_arc.lock().unwrap();
            if rt.status == "running" && rt.pid.is_some() {
                drop(rt);
                return Ok(self.serialize_entry(&entry));
            }
        }

        let (program, cmd_args, cwd) = build_bot_command(&entry)
            .map_err(|e| (StatusCode::BAD_REQUEST, e))?;

        let mut cmd = Command::new(&program);
        cmd.args(&cmd_args)
            .current_dir(&cwd)
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW);

        if let Some(deno) = find_deno() {
            if let Some(deno_dir) = deno.parent() {
                let cur_path = std::env::var("PATH").unwrap_or_default();
                cmd.env("PATH", format!("{};{}", deno_dir.display(), cur_path));
            }
        }

        let mut child = cmd
            .spawn()
            .map_err(|e| (StatusCode::BAD_REQUEST, format!("Không chạy được bot: {}", e)))?;
        let pid = child.id().unwrap_or(0);
        let job = create_child_job_for_pid(pid);

        {
            let mut rt = rt_arc.lock().unwrap();
            rt.status = "running".to_string();
            rt.pid = Some(pid);
            rt.started_at = Some(Instant::now());
            rt.exit_code = None;
            rt.last_error.clear();
            rt.ui_manifest = None;
            rt.stopping = false;
            rt.job = job;
            rt.push_log(format!("--- Khởi chạy PID {}: {} {} ---", pid, program, cmd_args.join(" ")));
        }

        let stdout = child.stdout.take();
        let stderr = child.stderr.take();
        let rt_out = rt_arc.clone();
        if let Some(out) = stdout {
            tokio::spawn(async move {
                let mut reader = BufReader::new(out).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    let mut g = rt_out.lock().unwrap();
                    if let Some(manifest) = parse_bot_ui_manifest(&line) {
                        let url = manifest.view_url.clone();
                        g.ui_manifest = Some(manifest);
                        g.push_log(format!("--- Đã kết nối giao diện Bot View ({}) ---", url));
                    } else {
                        g.push_log(line);
                    }
                }
            });
        }
        let rt_err = rt_arc.clone();
        if let Some(err) = stderr {
            tokio::spawn(async move {
                let mut reader = BufReader::new(err).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    rt_err.lock().unwrap().push_log(line);
                }
            });
        }

        let rt_wait = rt_arc.clone();
        tokio::spawn(async move {
            let status = child.wait().await;
            let mut g = rt_wait.lock().unwrap();
            let code = status.ok().and_then(|s| s.code());
            g.exit_code = code;
            g.pid = None;
            g.job = None;
            g.ui_manifest = None;
            if g.stopping || code == Some(0) {
                g.status = "stopped".to_string();
                g.push_log("--- Bot đã dừng ---");
            } else {
                g.status = "error".to_string();
                let tail_err = g
                    .logs
                    .iter()
                    .rev()
                    .find(|l| !l.contains("--- Khởi chạy"))
                    .cloned()
                    .unwrap_or_default();
                g.last_error = if tail_err.is_empty() {
                    format!("Bot thoát ngay với mã {:?}", code)
                } else {
                    format!("Bot thoát mã {:?}: {}", code, tail_err.chars().take(180).collect::<String>())
                };
                g.push_log(format!("--- Bot thoát với mã {:?} ---", code));
            }
            g.stopping = false;
        });

        // Wait briefly to catch immediate crashes (e.g. missing DLL / PyInstaller stub / syntax error)
        tokio::time::sleep(std::time::Duration::from_millis(350)).await;
        {
            let g = rt_arc.lock().unwrap();
            if g.status == "error" {
                let err_msg = if g.last_error.is_empty() {
                    "Bot thoát ngay sau khi khởi chạy. Hãy kiểm tra tab Log.".to_string()
                } else {
                    g.last_error.clone()
                };
                return Err((StatusCode::BAD_REQUEST, err_msg));
            }
        }

        Ok(self.serialize_entry(&entry))
    }

    pub async fn stop_bot(&self, bot_id: &str) -> Result<Value, (StatusCode, String)> {
        let entry = {
            let list = self.entries.lock().unwrap();
            list.iter()
                .find(|e| e.id == bot_id)
                .cloned()
                .ok_or_else(|| (StatusCode::NOT_FOUND, "Không tìm thấy bot.".to_string()))?
        };
        let rt_arc = self.get_runtime(bot_id);
        {
            let mut g = rt_arc.lock().unwrap();
            g.stopping = true;
            if let Some(job) = g.job.take() {
                job.terminate_all();
            }
            if let Some(pid) = g.pid.take() {
                kill_pid(pid);
            }
            g.status = "stopped".to_string();
            g.ui_manifest = None;
        }
        tokio::time::sleep(std::time::Duration::from_millis(120)).await;
        Ok(self.serialize_entry(&entry))
    }

    pub async fn stop_all(&self) -> usize {
        let ids: Vec<String> = self
            .entries
            .lock()
            .unwrap()
            .iter()
            .map(|e| e.id.clone())
            .collect();
        let mut count = 0;
        for id in ids {
            let running = {
                let rt = self.get_runtime(&id);
                let g = rt.lock().unwrap();
                g.status == "running"
            };
            if running {
                let _ = self.stop_bot(&id).await;
                count += 1;
            }
        }
        count
    }

    pub async fn start_autostart_bots(&self) {
        let ids: Vec<String> = self
            .entries
            .lock()
            .unwrap()
            .iter()
            .filter(|e| e.auto_start)
            .map(|e| e.id.clone())
            .collect();
        for id in ids {
            let _ = self.start_bot(&id).await;
        }
    }

    pub async fn delete_bot(&self, bot_id: &str) -> bool {
        let _ = self.stop_bot(bot_id).await;
        let mut list = self.entries.lock().unwrap();
        let before = list.len();
        list.retain(|e| e.id != bot_id);
        let removed = list.len() < before;
        if removed {
            self.save_locked(&list);
        }
        drop(list);
        self.runtimes.lock().unwrap().remove(bot_id);
        removed
    }

    pub fn get_logs(&self, bot_id: &str, lines: usize) -> Result<Value, StatusCode> {
        let exists = self.entries.lock().unwrap().iter().any(|e| e.id == bot_id);
        if !exists {
            return Err(StatusCode::NOT_FOUND);
        }
        let rt_arc = self.get_runtime(bot_id);
        let g = rt_arc.lock().unwrap();
        let total = g.logs.len();
        let skip = total.saturating_sub(lines);
        let tail: Vec<String> = g.logs.iter().skip(skip).cloned().collect();
        let text = tail.join("\n");
        Ok(json!({ "lines": tail, "text": text, "count": tail.len() }))
    }

    pub fn clear_logs(&self, bot_id: &str) -> bool {
        let exists = self.entries.lock().unwrap().iter().any(|e| e.id == bot_id);
        if !exists {
            return false;
        }
        self.get_runtime(bot_id).lock().unwrap().logs.clear();
        true
    }

    pub async fn send_chat(&self, bot_id: &str, message: &str) -> Result<Value, (StatusCode, String)> {
        let rt_arc = self.get_runtime(bot_id);
        let chat_api = {
            let g = rt_arc.lock().unwrap();
            g.ui_manifest
                .as_ref()
                .and_then(|u| u.chat_api.clone())
                .ok_or_else(|| {
                    (
                        StatusCode::BAD_REQUEST,
                        "Bot này không hỗ trợ Chat API hoặc chưa chạy.".to_string(),
                    )
                })?
        };
        rt_arc.lock().unwrap().push_log(format!("[Chat] Bạn: {}", message));
        let resp = self
            .http
            .post(&chat_api)
            .json(&json!({ "message": message }))
            .send()
            .await
            .map_err(|e| (StatusCode::BAD_REQUEST, format!("Lỗi kết nối bot: {}", e)))?;
        let data: Value = resp
            .json()
            .await
            .map_err(|e| (StatusCode::BAD_REQUEST, format!("Phản hồi bot không hợp lệ: {}", e)))?;
        if let Some(reply) = data.get("reply").and_then(|v| v.as_str()) {
            rt_arc.lock().unwrap().push_log(format!("[Chat] Bot: {}", reply));
        }
        Ok(data)
    }
}

pub fn parse_bot_ui_manifest(line: &str) -> Option<BotUiManifest> {
    let clean = line.trim();
    let rest = clean.strip_prefix("[OMNIHUB_BOT_UI]")?.trim();
    let obj: Value = serde_json::from_str(rest).ok()?;
    let is_local = |u: &str| u.starts_with("http://127.0.0.1:") || u.starts_with("http://localhost:");
    let get_local = |k: &str| -> Option<String> {
        let s = obj.get(k)?.as_str()?.trim();
        if s.is_empty() {
            return None;
        }
        if is_local(s) {
            Some(s.to_string())
        } else {
            None
        }
    };
    let view_url = get_local("view_url")?;
    for k in ["mini_url", "chat_url", "chat_api", "state_api"] {
        if let Some(raw) = obj.get(k).and_then(|v| v.as_str()) {
            if !raw.trim().is_empty() && !is_local(raw.trim()) {
                return None;
            }
        }
    }
    Some(BotUiManifest {
        view_url,
        mini_url: get_local("mini_url"),
        chat_url: get_local("chat_url"),
        chat_api: get_local("chat_api"),
        state_api: get_local("state_api"),
        name: obj.get("name").and_then(|v| v.as_str()).map(|s| s.trim().chars().take(60).collect()),
        hotkey: obj.get("hotkey").and_then(|v| v.as_str()).map(|s| s.trim().chars().take(32).collect()),
        supports_queue: obj.get("supports_queue").and_then(|v| v.as_bool()).unwrap_or(false),
    })
}

fn find_python_for_bot(target: &Path) -> Option<String> {
    for base in [target.parent(), target.parent().and_then(|p| p.parent())]
        .into_iter()
        .flatten()
    {
        for venv in [".venv", "venv"] {
            let cand = base.join(venv).join("Scripts").join("python.exe");
            if cand.is_file() {
                return Some(cand.to_string_lossy().to_string());
            }
        }
    }
    let omni_venv = PathBuf::from(r"C:\Users\hoang\.gemini\antigravity\scratch\OmniHub\.venv\Scripts\python.exe");
    if omni_venv.is_file() {
        return Some(omni_venv.to_string_lossy().to_string());
    }
    which_in_path("python").map(|p| p.to_string_lossy().to_string())
}

fn split_args(raw: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    let mut quote_ch = '"';
    for ch in raw.trim().chars() {
        if in_quotes {
            if ch == quote_ch {
                in_quotes = false;
            } else {
                cur.push(ch);
            }
        } else if ch == '"' || ch == '\'' {
            in_quotes = true;
            quote_ch = ch;
        } else if ch.is_whitespace() {
            if !cur.is_empty() {
                out.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(ch);
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

pub fn build_bot_command(entry: &BotEntry) -> Result<(String, Vec<String>, String), String> {
    let target = PathBuf::from(&entry.path);
    if !target.is_file() {
        return Err(format!("Không tìm thấy tệp bot: {}", entry.path));
    }
    let path_lc = entry.path.to_lowercase().replace('/', "\\");
    if path_lc.contains("\\build\\pyinstaller\\") && path_lc.ends_with(".exe") {
        // Check if sibling dist\<Name>\<Name>.exe exists to give an exact actionable hint
        let fname = target.file_name().and_then(|n| n.to_str()).unwrap_or("bot.exe");
        let stem = target.file_stem().and_then(|n| n.to_str()).unwrap_or("bot");
        let mut hint = format!(
            "Bạn đang chọn file trung gian trong `build\\pyinstaller` (thiếu thư mục `_internal` nên không chạy được). "
        );
        if let Some(root) = entry.path.to_lowercase().find("\\build\\pyinstaller\\") {
            let base = &entry.path[..root];
            let dist_cand = PathBuf::from(base).join("dist").join(stem).join(fname);
            if dist_cand.is_file() {
                hint.push_str(&format!("Hãy chọn đúng bản hoàn chỉnh tại: {}", dist_cand.display()));
            } else {
                hint.push_str("Hãy chọn file `.exe` trong thư mục `dist\\...` hoặc file `bot.py`.");
            }
        }
        return Err(hint);
    }
    let cwd = if !entry.cwd.is_empty() && Path::new(&entry.cwd).is_dir() {
        entry.cwd.clone()
    } else {
        target
            .parent()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_else(|| ".".to_string())
    };
    let extra = split_args(&entry.args);
    let ext = target
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    let target_s = target.to_string_lossy().to_string();

    match ext.as_str() {
        "py" | "pyw" => {
            let py = find_python_for_bot(&target)
                .ok_or_else(|| "Không tìm thấy Python để chạy bot .py (hãy dùng bản .exe của bot).".to_string())?;
            let mut a = vec![target_s];
            a.extend(extra);
            Ok((py, a, cwd))
        }
        "bat" | "cmd" => {
            let mut a = vec!["/c".to_string(), target_s];
            a.extend(extra);
            Ok(("cmd.exe".to_string(), a, cwd))
        }
        "ps1" => {
            let mut a = vec![
                "-NoProfile".to_string(),
                "-ExecutionPolicy".to_string(),
                "Bypass".to_string(),
                "-File".to_string(),
                target_s,
            ];
            a.extend(extra);
            Ok(("powershell.exe".to_string(), a, cwd))
        }
        "js" | "mjs" => {
            if let Some(node) = which_in_path("node") {
                let mut a = vec![target_s];
                a.extend(extra);
                Ok((node.to_string_lossy().to_string(), a, cwd))
            } else if let Some(deno) = find_deno() {
                let mut a = vec!["run".to_string(), "-A".to_string(), target_s];
                a.extend(extra);
                Ok((deno.to_string_lossy().to_string(), a, cwd))
            } else {
                Err("Không tìm thấy Node.js hoặc Deno để chạy tệp .js.".to_string())
            }
        }
        _ => Ok((target_s, extra, cwd)),
    }
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/api/bots", get(list_bots).post(create_bot))
        .route("/api/bots/stop-all", post(stop_all_bots))
        .route("/api/bots/{bot_id}", put(update_bot).delete(delete_bot))
        .route("/api/bots/{bot_id}/start", post(start_bot))
        .route("/api/bots/{bot_id}/stop", post(stop_bot))
        .route("/api/bots/{bot_id}/restart", post(restart_bot))
        .route("/api/bots/{bot_id}/logs", get(get_bot_logs))
        .route("/api/bots/{bot_id}/logs/clear", post(clear_bot_logs))
        .route("/api/bots/{bot_id}/chat", post(chat_bot))
        .route("/api/bots/{bot_id}/open-folder", post(open_bot_folder))
}

#[derive(Deserialize)]
struct BotCreatePayload {
    path: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    args: String,
    #[serde(default)]
    cwd: String,
    #[serde(default)]
    auto_start: bool,
    #[serde(default = "default_true")]
    start_now: bool,
}
fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
struct BotUpdatePayload {
    name: Option<String>,
    path: Option<String>,
    args: Option<String>,
    cwd: Option<String>,
    auto_start: Option<bool>,
}

#[derive(Deserialize)]
struct BotChatPayload {
    message: String,
}

#[derive(Deserialize)]
struct LogsQuery {
    #[serde(default = "default_log_lines")]
    lines: usize,
}
fn default_log_lines() -> usize {
    200
}

async fn list_bots(State(st): State<AppState>) -> Json<Value> {
    Json(json!({
        "items": st.bots.list_bots(),
        "running_count": st.bots.active_count(),
    }))
}

async fn create_bot(State(st): State<AppState>, Json(p): Json<BotCreatePayload>) -> Response {
    match st.bots.add_bot(&p.path, &p.name, &p.args, &p.cwd, p.auto_start) {
        Ok(mut item) => {
            if p.start_now {
                if let Some(id) = item["id"].as_str() {
                    match st.bots.start_bot(id).await {
                        Ok(started) => item = started,
                        Err((_code, err_msg)) => {
                            // Keep the saved bot entry so user can edit path, but return clear warning + error
                            let fresh = st
                                .bots
                                .list_bots()
                                .into_iter()
                                .find(|b| b["id"].as_str() == Some(id))
                                .unwrap_or(item);
                            return (
                                StatusCode::BAD_REQUEST,
                                Json(json!({ "detail": err_msg, "item": fresh })),
                            )
                                .into_response();
                        }
                    }
                }
            }
            Json(json!({ "item": item })).into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, Json(json!({ "detail": e }))).into_response(),
    }
}

async fn update_bot(
    State(st): State<AppState>,
    AxumPath(bot_id): AxumPath<String>,
    Json(p): Json<BotUpdatePayload>,
) -> Response {
    match st.bots.update_bot(&bot_id, p.name, p.path, p.args, p.cwd, p.auto_start) {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn delete_bot(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    if st.bots.delete_bot(&bot_id).await {
        Json(json!({ "ok": true })).into_response()
    } else {
        (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy bot." }))).into_response()
    }
}

async fn start_bot(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    match st.bots.start_bot(&bot_id).await {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn stop_bot(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    match st.bots.stop_bot(&bot_id).await {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn restart_bot(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    let _ = st.bots.stop_bot(&bot_id).await;
    match st.bots.start_bot(&bot_id).await {
        Ok(item) => Json(json!({ "item": item })).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn stop_all_bots(State(st): State<AppState>) -> Json<Value> {
    let stopped = st.bots.stop_all().await;
    Json(json!({ "ok": true, "stopped": stopped }))
}

async fn get_bot_logs(
    State(st): State<AppState>,
    AxumPath(bot_id): AxumPath<String>,
    Query(q): Query<LogsQuery>,
) -> Response {
    match st.bots.get_logs(&bot_id, q.lines.clamp(10, 500)) {
        Ok(v) => Json(v).into_response(),
        Err(code) => (code, Json(json!({ "detail": "Không tìm thấy bot." }))).into_response(),
    }
}

async fn clear_bot_logs(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    if st.bots.clear_logs(&bot_id) {
        Json(json!({ "ok": true })).into_response()
    } else {
        (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy bot." }))).into_response()
    }
}

async fn chat_bot(
    State(st): State<AppState>,
    AxumPath(bot_id): AxumPath<String>,
    Json(p): Json<BotChatPayload>,
) -> Response {
    match st.bots.send_chat(&bot_id, &p.message).await {
        Ok(v) => Json(v).into_response(),
        Err((code, msg)) => (code, Json(json!({ "detail": msg }))).into_response(),
    }
}

async fn open_bot_folder(State(st): State<AppState>, AxumPath(bot_id): AxumPath<String>) -> Response {
    let entry = st
        .bots
        .entries
        .lock()
        .unwrap()
        .iter()
        .find(|e| e.id == bot_id)
        .cloned();
    let Some(e) = entry else {
        return (StatusCode::NOT_FOUND, Json(json!({ "detail": "Không tìm thấy bot." }))).into_response();
    };
    let target = PathBuf::from(&e.path);
    let _ = open_in_explorer(&target, true);
    Json(json!({ "ok": true })).into_response()
}
