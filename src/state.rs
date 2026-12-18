//! Shared Application State coordinating all Rust domain services, UI IPC channel, and log ring buffer.

use crate::ai_worker::AiWorkerManager;
use crate::config::{load_hub_config, HubConfig};
use crate::paths::paths;
use crate::server::bots::BotManager;
use crate::server::companion::CompanionManager;
use crate::server::lnkscan::LnkScanState;
use crate::server::lumiscan::ocr::NativeOcrManager;
use crate::server::lumiscan::LumiScanState;
use crate::server::telegram::TelegramState;
use chrono::Local;
use std::collections::VecDeque;
use std::fs::OpenOptions;
use std::io::Write;
use std::sync::{Arc, Mutex};
use tokio::sync::mpsc::UnboundedSender;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverlayWindowKind {
    Main,
    Mini,
    Chat,
}

#[derive(Debug, Clone)]
#[allow(dead_code)]
pub enum UiCommand {
    ShowMain(Option<String>),
    MinimizeToTray,
    ToggleMini { url: String, show_only: bool },
    HideMini,
    SyncMiniIfHidden { url: String },
    ToggleChat { url: String, show_only: bool },
    HideChat,
    ResizeChat(u32),
    DragWindow(OverlayWindowKind),
    UpdateHotkey(String),
    Quit,
}

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<Mutex<HubConfig>>,
    pub lumiscan: Arc<LumiScanState>,
    pub ocr: Arc<NativeOcrManager>,
    pub ai: Arc<AiWorkerManager>,
    pub bots: Arc<BotManager>,
    pub companion: Arc<CompanionManager>,
    pub lnkscan: Arc<LnkScanState>,
    pub telegram: Arc<TelegramState>,
    pub pending_tab: Arc<Mutex<Option<String>>>,
    pub ui_visible: Arc<Mutex<bool>>,
    ui_tx: Arc<Mutex<Option<UnboundedSender<UiCommand>>>>,
    logs: Arc<Mutex<VecDeque<String>>>,
}

impl AppState {
    pub fn new() -> Self {
        let _ = paths().ensure_base_dirs();
        Self {
            config: Arc::new(Mutex::new(load_hub_config())),
            lumiscan: Arc::new(LumiScanState::new()),
            ocr: Arc::new(NativeOcrManager::new()),
            ai: Arc::new(AiWorkerManager::new()),
            bots: Arc::new(BotManager::new()),
            companion: Arc::new(CompanionManager::new()),
            lnkscan: Arc::new(LnkScanState::new()),
            telegram: Arc::new(TelegramState::new()),
            pending_tab: Arc::new(Mutex::new(None)),
            ui_visible: Arc::new(Mutex::new(false)),
            ui_tx: Arc::new(Mutex::new(None)),
            logs: Arc::new(Mutex::new(VecDeque::with_capacity(500))),
        }
    }

    pub fn bind_ui_tx(&self, tx: UnboundedSender<UiCommand>) {
        *self.ui_tx.lock().unwrap() = Some(tx);
    }

    pub fn send_ui_cmd(&self, cmd: UiCommand) -> bool {
        if let Some(ref tx) = *self.ui_tx.lock().unwrap() {
            tx.send(cmd).is_ok()
        } else {
            false
        }
    }

    pub fn log_info(&self, tag: &str, msg: &str) {
        let line = format!(
            "{} [INFO] {}: {}",
            Local::now().format("%Y-%m-%d %H:%M:%S,%3f"),
            tag,
            msg
        );
        self.push_log_line(line);
    }

    pub fn push_log_line(&self, line: String) {
        {
            let mut ring = self.logs.lock().unwrap();
            if ring.len() >= 500 {
                ring.pop_front();
            }
            ring.push_back(line.clone());
        }
        // Append to rotating 2 MB log file (keeps at most 3 rotated backups)
        let lp = &paths().log_path;
        if let Ok(meta) = std::fs::metadata(lp) {
            if meta.len() >= 2 * 1024 * 1024 {
                let b3 = lp.with_extension("log.3");
                let b2 = lp.with_extension("log.2");
                let b1 = lp.with_extension("log.1");
                let _ = std::fs::remove_file(&b3);
                let _ = std::fs::rename(&b2, &b3);
                let _ = std::fs::rename(&b1, &b2);
                let _ = std::fs::rename(lp, &b1);
            }
        }
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(lp) {
            let _ = writeln!(f, "{}", line);
        }
    }

    pub fn get_recent_logs(&self, limit: usize) -> Vec<String> {
        let ring = self.logs.lock().unwrap();
        let skip = ring.len().saturating_sub(limit);
        ring.iter().skip(skip).cloned().collect()
    }

    pub async fn shutdown_all(&self) {
        self.log_info("omnihub.core", "Shutting down OmniHub Rust services...");
        self.bots.stop_all().await;
        self.companion.stop_all_custom();
        self.companion.stop().await;
        self.ocr.unload();
        self.ai.unload();
        self.telegram.disconnect().await;
    }
}
