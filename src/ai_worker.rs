//! On-demand Local AI worker (`llama-server.exe`) with GPU VRAM guard, CPU fallback,
//! OpenAI-compatible `/v1/chat/completions`, Windows Job Object isolation, and TTL auto-unload.

use crate::config::HubConfig;
use crate::paths::{find_llama_server, list_gguf_models, paths};
use crate::win_sys::{
    create_child_job_for_pid, get_process_tree_ram_mb, kill_pid, query_gpu_vram, WindowsJobObject,
    CREATE_NO_WINDOW,
};
use serde_json::{json, Value};
use std::net::TcpListener;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::process::Command;

struct AiInner {
    running: bool,
    status: String, // stopped | starting | ready | busy
    pid: Option<u32>,
    port: u16,
    model_path: String,
    last_used: Option<Instant>,
    last_error: String,
    job: Option<WindowsJobObject>,
}

pub struct AiWorkerManager {
    inner: Arc<Mutex<AiInner>>,
    op_lock: tokio::sync::Mutex<()>,
    http: reqwest::Client,
}

impl AiWorkerManager {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(AiInner {
                running: false,
                status: "stopped".to_string(),
                pid: None,
                port: 0,
                model_path: String::new(),
                last_used: None,
                last_error: String::new(),
                job: None,
            })),
            op_lock: tokio::sync::Mutex::new(()),
            http: reqwest::Client::builder()
                .timeout(Duration::from_secs(120))
                .build()
                .unwrap_or_default(),
        }
    }

    pub fn is_running(&self) -> bool {
        let g = self.inner.lock().unwrap();
        g.running && g.pid.is_some()
    }

    pub fn get_status(&self) -> Value {
        let p = paths();
        let g = self.inner.lock().unwrap();
        let ram_mb = g.pid.map(get_process_tree_ram_mb).unwrap_or(0.0);
        let idle_sec = g
            .last_used
            .map(|t| (t.elapsed().as_secs_f64() * 10.0).round() / 10.0)
            .unwrap_or(0.0);
        json!({
            "running": g.running,
            "status": g.status,
            "pid": g.pid,
            "port": if g.running { json!(g.port) } else { Value::Null },
            "ram_mb": ram_mb,
            "idle_sec": if g.running { idle_sec } else { 0.0 },
            "model_path": g.model_path,
            "last_error": g.last_error,
            "llama_available": find_llama_server().is_some(),
            "models": list_gguf_models(),
            "expected_bin_dir": p.bin_dir.to_string_lossy(),
            "expected_models_dir": p.models_dir.to_string_lossy(),
        })
    }

    pub fn unload(&self) {
        let mut g = self.inner.lock().unwrap();
        if let Some(job) = g.job.take() {
            job.terminate_all();
        }
        if let Some(pid) = g.pid.take() {
            kill_pid(pid);
        }
        g.running = false;
        g.status = "stopped".to_string();
        g.port = 0;
        g.last_used = None;
    }

    pub fn unload_if_idle(&self, ttl_sec: u64) -> bool {
        let should = {
            let g = self.inner.lock().unwrap();
            g.running
                && g.status != "busy"
                && g.last_used
                    .map(|t| t.elapsed().as_secs() >= ttl_sec)
                    .unwrap_or(false)
        };
        if should {
            self.unload();
            true
        } else {
            false
        }
    }

    async fn ensure_started(&self, cfg: &HubConfig) -> Result<u16, String> {
        {
            let g = self.inner.lock().unwrap();
            if g.running && g.port > 0 {
                return Ok(g.port);
            }
        }

        let Some(llama_exe) = find_llama_server() else {
            return Err(format!(
                "Chưa có llama-server.exe trong {}.",
                paths().bin_dir.display()
            ));
        };

        let model_path: PathBuf = if !cfg.ai_model_path.trim().is_empty()
            && PathBuf::from(&cfg.ai_model_path).is_file()
        {
            PathBuf::from(&cfg.ai_model_path)
        } else {
            let models = list_gguf_models();
            let Some(first) = models.first() else {
                return Err(format!(
                    "Chưa có model .gguf trong {}.",
                    paths().models_dir.display()
                ));
            };
            PathBuf::from(&first.path)
        };

        let port = TcpListener::bind("127.0.0.1:0")
            .ok()
            .and_then(|l| l.local_addr().ok())
            .map(|a| a.port())
            .ok_or_else(|| "Không mở được cổng localhost cho llama-server.".to_string())?;

        let gpu = tokio::task::spawn_blocking(query_gpu_vram)
            .await
            .ok()
            .filter(|g| g.available && g.free_mb >= cfg.ai_vram_guard_mb);
        let ngl = if gpu.is_some() { "99" } else { "0" };

        {
            let mut g = self.inner.lock().unwrap();
            g.status = "starting".to_string();
            g.last_error.clear();
        }

        let mut child = Command::new(&llama_exe)
            .args([
                "-m",
                &model_path.to_string_lossy(),
                "--host",
                "127.0.0.1",
                "--port",
                &port.to_string(),
                "-t",
                &cfg.ai_cpu_threads.clamp(1, 16).to_string(),
                "-ngl",
                ngl,
                "-c",
                "4096",
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| {
                self.inner.lock().unwrap().status = "stopped".to_string();
                format!("Không khởi chạy được llama-server: {}", e)
            })?;

        let pid = child.id().unwrap_or(0);
        let job = create_child_job_for_pid(pid);

        {
            let mut g = self.inner.lock().unwrap();
            g.running = true;
            g.pid = Some(pid);
            g.port = port;
            g.model_path = model_path.to_string_lossy().to_string();
            g.job = job;
            g.last_used = Some(Instant::now());
        }

        // Wait for llama-server /health
        let health_url = format!("http://127.0.0.1:{}/health", port);
        let deadline = Instant::now() + Duration::from_secs(45);
        let mut ready = false;
        while Instant::now() < deadline {
            if let Ok(Some(_)) = child.try_wait() {
                break;
            }
            if let Ok(resp) = self.http.get(&health_url).timeout(Duration::from_secs(2)).send().await {
                if resp.status().is_success() {
                    ready = true;
                    break;
                }
            }
            tokio::time::sleep(Duration::from_millis(400)).await;
        }

        if !ready {
            self.unload();
            let msg = "llama-server khởi động quá thời gian hoặc thoát sớm.".to_string();
            self.inner.lock().unwrap().last_error = msg.clone();
            return Err(msg);
        }

        self.inner.lock().unwrap().status = "ready".to_string();
        let inner_wait = self.inner.clone();
        tokio::spawn(async move {
            let _ = child.wait().await;
            let mut g = inner_wait.lock().unwrap();
            if g.pid == Some(pid) {
                g.running = false;
                g.status = "stopped".to_string();
                g.pid = None;
                g.port = 0;
                g.job = None;
            }
        });

        Ok(port)
    }

    pub async fn chat_completion(
        &self,
        system_prompt: &str,
        user_prompt: &str,
        max_tokens: u32,
        temperature: f32,
        cfg: &HubConfig,
    ) -> Result<String, String> {
        let _guard = self.op_lock.lock().await;
        let port = self.ensure_started(cfg).await?;
        {
            let mut g = self.inner.lock().unwrap();
            g.status = "busy".to_string();
            g.last_used = Some(Instant::now());
        }

        let url = format!("http://127.0.0.1:{}/v1/chat/completions", port);
        let body = json!({
            "messages": [
                { "role": "system", "content": system_prompt },
                { "role": "user", "content": user_prompt }
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": false
        });

        let res = self.http.post(&url).json(&body).send().await;
        {
            let mut g = self.inner.lock().unwrap();
            g.status = if g.running { "ready" } else { "stopped" }.to_string();
            g.last_used = Some(Instant::now());
        }

        let resp = res.map_err(|e| format!("Lỗi gọi llama-server: {}", e))?;
        if !resp.status().is_success() {
            return Err(format!("llama-server trả về lỗi HTTP {}.", resp.status()));
        }
        let data: Value = resp
            .json()
            .await
            .map_err(|e| format!("Phản hồi llama-server không hợp lệ: {}", e))?;
        let content = data["choices"][0]["message"]["content"]
            .as_str()
            .unwrap_or("")
            .trim()
            .to_string();
        if content.is_empty() {
            return Err("AI Local không trả về nội dung.".to_string());
        }
        Ok(content)
    }
}
