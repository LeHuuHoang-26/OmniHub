//! OmniHub Desktop Suite (Native Rust + Tauri/Wry WebView2).
//! Supports both full native Desktop mode (default) and headless `--no-ui` daemon mode.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod ai_worker;
mod config;
mod desktop_ui;
mod paths;
mod server;
mod state;
#[cfg(test)]
mod tests;
mod win_sys;

use crate::paths::{paths, HUB_HOST, MUTEX_NAME};
use crate::state::{AppState, UiCommand};
use crate::win_sys::{acquire_single_instance, global_job};
use std::env;
use std::time::Duration;
use tokio::sync::mpsc;

struct CliArgs {
    minimized: bool,
    no_ui: bool,
    tab: Option<String>,
    port: Option<u16>,
    no_mutex: bool,
}

fn parse_cli() -> CliArgs {
    let mut args = env::args().skip(1);
    let mut out = CliArgs {
        minimized: false,
        no_ui: false,
        tab: None,
        port: None,
        no_mutex: false,
    };
    while let Some(a) = args.next() {
        match a.as_str() {
            "--minimized" => out.minimized = true,
            "--no-ui" => out.no_ui = true,
            "--no-mutex" => out.no_mutex = true,
            "--tab" => out.tab = args.next(),
            "--port" => {
                if let Some(p) = args.next() {
                    out.port = p.parse().ok();
                }
            }
            _ => {}
        }
    }
    out
}

fn wake_existing_instance(port: u16, tab: Option<&str>) {
    use std::io::Write;
    use std::net::TcpStream;
    let body = serde_json::json!({ "tab": tab }).to_string();
    let req = format!(
        "POST /api/hub/window/show HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        port,
        body.len(),
        body
    );
    if let Ok(mut stream) = TcpStream::connect_timeout(
        &format!("127.0.0.1:{}", port).parse().unwrap(),
        Duration::from_secs(2),
    ) {
        let _ = stream.write_all(req.as_bytes());
    }
}

fn main() {
    let cli = parse_cli();
    if let Some(port) = cli.port {
        env::set_var("OMNIHUB_PORT", port.to_string());
    }

    let p = paths();
    let _ = p.ensure_base_dirs();

    // Enforce Single Instance unless explicitly running an isolated test instance (`--no-mutex` / custom port)
    let _mutex_guard = if !cli.no_mutex && p.hub_port == 8765 {
        match acquire_single_instance(MUTEX_NAME) {
            Some(g) => Some(g),
            None => {
                wake_existing_instance(p.hub_port, cli.tab.as_deref());
                return;
            }
        }
    } else {
        None
    };

    // Initialize Windows Job Object upfront
    let _ = global_job().is_active();

    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let state = AppState::new();
    let (ui_tx, ui_rx) = mpsc::unbounded_channel::<UiCommand>();
    if !cli.no_ui {
        state.bind_ui_tx(ui_tx);
    }

    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .expect("Failed to start Tokio runtime");

    let state_srv = state.clone();
    let port = p.hub_port;
    let addr = format!("{}:{}", HUB_HOST, port);

    // Boot Axum server + Companion + Watchdog on Tokio runtime
    let server_handle = rt.spawn(async move {
        state_srv.log_info(
            "omnihub.core",
            &format!(
                "Starting OmniHub Rust Core Daemon on http://{} (no_ui={}, data_dir={})",
                addr,
                cli.no_ui,
                paths().data_dir.display()
            ),
        );

        let comp_enabled = state_srv.config.lock().unwrap().companion_enabled;
        if comp_enabled {
            state_srv.companion.start().await;
        }

        // Background auto-start bots
        let bots_bg = state_srv.bots.clone();
        tokio::spawn(async move {
            bots_bg.start_autostart_bots().await;
        });

        // Pre-warm MTProto session + dialogs cache shortly after startup
        let tg_prewarm = state_srv.clone();
        tokio::spawn(async move {
            tokio::time::sleep(std::time::Duration::from_millis(1500)).await;
            tg_prewarm.telegram.prewarm().await;
        });

        // Background resource watchdog (auto-unload OCR & AI after TTL, and check due class notifications)
        let wd_state = state_srv.clone();
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(Duration::from_secs(30));
            loop {
                interval.tick().await;
                let (ocr_ttl, ai_ttl) = {
                    let c = wd_state.config.lock().unwrap();
                    (c.ocr_ttl_sec, c.ai_ttl_sec)
                };
                if wd_state.ocr.unload_if_idle(ocr_ttl) {
                    wd_state.log_info("omnihub.watchdog", "Unloaded idle native Rust OCR session");
                }
                if wd_state.ai.unload_if_idle(ai_ttl) {
                    wd_state.log_info("omnihub.watchdog", "Unloaded idle Local AI llama-server");
                }
                for (title, msg) in wd_state.lumiscan.check_due_notifications() {
                    let t_c = title.clone();
                    let m_c = msg.clone();
                    tokio::task::spawn_blocking(move || {
                        crate::win_sys::send_windows_toast(&t_c, &m_c);
                    });
                    wd_state.log_info("omnihub.lumiscan.notifier", &msg);
                }
            }
        });

        let app = server::build_router(state_srv.clone());
        let listener = tokio::net::TcpListener::bind(&addr)
            .await
            .unwrap_or_else(|e| panic!("Cannot bind {}: {}", addr, e));

        // Also bind `127.0.0.2` (dedicated Telegram origin/Renderer) and IPv6 `[::1]` (eliminates Windows 2s `*.localhost` fallback stalls)
        for extra_addr in [format!("127.0.0.2:{}", port), format!("[::1]:{}", port)] {
            if let Ok(extra_listener) = tokio::net::TcpListener::bind(&extra_addr).await {
                let app_extra = app.clone();
                let srv_log = state_srv.clone();
                let label = extra_addr.clone();
                tokio::spawn(async move {
                    if let Err(e) = axum::serve(extra_listener, app_extra).await {
                        srv_log.log_info(
                            "omnihub.server",
                            &format!("Loopback listener {} error: {}", label, e),
                        );
                    }
                });
            }
        }

        state_srv.log_info("omnihub.server", &format!("OmniHub Rust listening on http://{}", addr));
        if let Err(e) = axum::serve(listener, app).await {
            state_srv.log_info("omnihub.server", &format!("Server error: {}", e));
        }
    });

    if cli.no_ui {
        // Headless daemon mode (ideal for automated tests or pure web usage)
        rt.block_on(async {
            let _ = tokio::signal::ctrl_c().await;
            state.shutdown_all().await;
        });
        server_handle.abort();
    } else {
        // Run native Windows tao + wry WebView2 + System Tray event loop on main thread
        desktop_ui::run_desktop_shell(state.clone(), ui_rx, cli.minimized, cli.tab);
        rt.block_on(async {
            state.shutdown_all().await;
        });
        server_handle.abort();
    }
}
