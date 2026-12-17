//! Native Windows Tauri v2 Desktop Shell (`tao` + `wry` Edge WebView2 + `tray-icon` + `global-hotkey` + `rfd`).
//! Zero .NET CLR / zero pythonnet: embeds WebView2 natively inside the single Rust binary and
//! injects a `window.pywebview.api` compatible JS bridge so all existing `web/js/*.js` works unchanged.

use crate::paths::{paths, APP_NAME, RUN_REG_PATH, RUN_VALUE_NAME};
use crate::state::{AppState, UiCommand};
use crate::win_sys::{is_autostart_enabled, open_in_explorer, set_autostart};
use global_hotkey::hotkey::{Code, HotKey, Modifiers};
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager};
use serde_json::Value;
use std::path::PathBuf;
use tao::dpi::LogicalSize;
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder};
use tao::window::{Window, WindowBuilder};
use tokio::sync::mpsc::UnboundedReceiver;
use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem};
use tray_icon::{Icon, TrayIconBuilder};
use wry::{WebContext, WebView, WebViewBuilder};

#[derive(Debug, Clone)]
enum UserEvent {
    Ui(UiCommand),
    TrayMenu(String),
    GlobalHotkey,
}

const PYWEBVIEW_BRIDGE_JS: &str = r#"
(function() {
  if (window.pywebview && window.pywebview.api) return;
  let seq = 0;
  const pending = new Map();
  window.__omniRustResolve = function(id, ok, payload) {
    const p = pending.get(id);
    if (!p) return;
    pending.delete(id);
    if (ok) p.resolve(payload); else p.reject(new Error(String(payload || 'IPC error')));
  };
  function callNative(method, args) {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      window.ipc.postMessage(JSON.stringify({ id, method, args: args || {} }));
    });
  }
  window.pywebview = {
    api: {
      pick_folder: (initDir) => callNative('pick_folder', { init_dir: initDir || '' }),
      pick_files: (kind) => callNative('pick_files', { kind: kind || 'all' }),
      open_path: (p, select) => callNative('open_path', { path: p || '', select: Boolean(select) }),
      minimize_to_tray: () => callNative('minimize_to_tray', {}),
      close_chat: () => callNative('hide_chat', {}),
      hide_mini: () => callNative('hide_mini', {}),
    }
  };
  window.dispatchEvent(new Event('pywebviewready'));
})();
"#;

fn load_tray_icon() -> Option<Icon> {
    let ico_path = paths().assets_dir.join("omnihub.ico");
    if let Ok(img) = image::open(&ico_path) {
        let rgba = img.resize_exact(32, 32, image::imageops::FilterType::Triangle).to_rgba8();
        let (w, h) = rgba.dimensions();
        if let Ok(icon) = Icon::from_rgba(rgba.into_raw(), w, h) {
            return Some(icon);
        }
    }
    // Fallback solid accent icon if assets/omnihub.ico missing
    let mut pixels = vec![0u8; 32 * 32 * 4];
    for chunk in pixels.chunks_exact_mut(4) {
        chunk[0] = 229;
        chunk[1] = 139;
        chunk[2] = 115;
        chunk[3] = 255;
    }
    Icon::from_rgba(pixels, 32, 32).ok()
}

pub fn run_desktop_shell(
    state: AppState,
    mut ui_rx: UnboundedReceiver<UiCommand>,
    start_minimized: bool,
    initial_tab: Option<String>,
) {
    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    // Forward async UiCommands into the tao UI event loop
    let proxy_ui = proxy.clone();
    std::thread::spawn(move || {
        while let Some(cmd) = ui_rx.blocking_recv() {
            let _ = proxy_ui.send_event(UserEvent::Ui(cmd));
        }
    });

    // Forward tray menu clicks
    let proxy_tray = proxy.clone();
    MenuEvent::set_event_handler(Some(move |ev: MenuEvent| {
        let _ = proxy_tray.send_event(UserEvent::TrayMenu(ev.id.0));
    }));

    // Global hotkey (Alt+M)
    let _hotkey_mgr = GlobalHotKeyManager::new().ok();
    if let Some(ref mgr) = _hotkey_mgr {
        let hk = HotKey::new(Some(Modifiers::ALT), Code::KeyM);
        let _ = mgr.register(hk);
        let proxy_hk = proxy.clone();
        GlobalHotKeyEvent::set_event_handler(Some(move |ev: GlobalHotKeyEvent| {
            if ev.state == global_hotkey::HotKeyState::Pressed {
                let _ = proxy_hk.send_event(UserEvent::GlobalHotkey);
            }
        }));
    }

    // Native Windows System Tray Menu
    let item_show = MenuItem::with_id("show", "Mở OmniHub", true, None);
    let item_lumi = MenuItem::with_id("tab_lumiscan", "📅 LumiScan (Lịch học)", true, None);
    let item_tg = MenuItem::with_id("tab_telegram", "✈️ Telegram Media", true, None);
    let item_lnk = MenuItem::with_id("tab_lnkscan", "🔗 LnkScan", true, None);
    let item_bot = MenuItem::with_id("tab_bot", "🤖 Bot chạy ngầm", true, None);
    let autostart_init = is_autostart_enabled(RUN_REG_PATH, RUN_VALUE_NAME);
    let item_autostart = CheckMenuItem::with_id("autostart", "Khởi động cùng Windows", true, autostart_init, None);
    let item_quit = MenuItem::with_id("quit", "Thoát hẳn OmniHub", true, None);

    let tray_menu = Menu::new();
    let _ = tray_menu.append_items(&[
        &item_show,
        &PredefinedMenuItem::separator(),
        &item_lumi,
        &item_tg,
        &item_lnk,
        &item_bot,
        &PredefinedMenuItem::separator(),
        &item_autostart,
        &PredefinedMenuItem::separator(),
        &item_quit,
    ]);

    let _tray = load_tray_icon().and_then(|icon| {
        TrayIconBuilder::new()
            .with_menu(Box::new(tray_menu))
            .with_tooltip("OmniHub Desktop (Rust)")
            .with_icon(icon)
            .build()
            .ok()
    });

    // Main WebView2 window (uses isolated %DATA_DIR%/webview profile)
    let p = paths();
    let _ = std::fs::create_dir_all(&p.webview_storage_dir);
    let mut web_ctx = WebContext::new(Some(p.webview_storage_dir.clone()));

    let main_url = if let Some(ref t) = initial_tab {
        format!("{}/?tab={}", p.hub_url(), t)
    } else {
        p.hub_url()
    };

    let main_win = WindowBuilder::new()
        .with_title(APP_NAME)
        .with_inner_size(LogicalSize::new(1280.0, 820.0))
        .with_maximized(true)
        .with_visible(!start_minimized)
        .build(&event_loop)
        .expect("Failed to create main OmniHub window");

    *state.ui_visible.lock().unwrap() = !start_minimized;

    let ipc_proxy = proxy.clone();
    let main_webview_cell: std::rc::Rc<std::cell::RefCell<Option<WebView>>> =
        std::rc::Rc::new(std::cell::RefCell::new(None));
    let wv_for_ipc = main_webview_cell.clone();

    let main_wv = WebViewBuilder::with_web_context(&mut web_ctx)
        .with_url(&main_url)
        .with_initialization_script(PYWEBVIEW_BRIDGE_JS)
        .with_ipc_handler(move |req| {
            let body = req.body().to_string();
            let Ok(v) = serde_json::from_str::<Value>(&body) else { return; };
            let id = v.get("id").and_then(|x| x.as_u64()).unwrap_or(0);
            let method = v.get("method").and_then(|x| x.as_str()).unwrap_or("");
            let args = v.get("args").cloned().unwrap_or(Value::Null);

            let reply: Result<Value, String> = match method {
                "pick_folder" => {
                    let mut dlg = rfd::FileDialog::new();
                    if let Some(init) = args.get("init_dir").and_then(|x| x.as_str()) {
                        if !init.is_empty() && std::path::Path::new(init).is_dir() {
                            dlg = dlg.set_directory(init);
                        }
                    }
                    Ok(dlg
                        .pick_folder()
                        .map(|p| Value::String(p.to_string_lossy().to_string()))
                        .unwrap_or(Value::Null))
                }
                "pick_files" => {
                    let picked = rfd::FileDialog::new().pick_files().unwrap_or_default();
                    let list: Vec<Value> = picked
                        .into_iter()
                        .map(|p| Value::String(p.to_string_lossy().to_string()))
                        .collect();
                    Ok(Value::Array(list))
                }
                "open_path" => {
                    let path = args.get("path").and_then(|x| x.as_str()).unwrap_or("");
                    let sel = args.get("select").and_then(|x| x.as_bool()).unwrap_or(false);
                    if !path.is_empty() {
                        let _ = open_in_explorer(&PathBuf::from(path), sel);
                    }
                    Ok(Value::Bool(true))
                }
                "hide_chat" => {
                    let _ = ipc_proxy.send_event(UserEvent::Ui(UiCommand::HideChat));
                    Ok(Value::Bool(true))
                }
                "hide_mini" => {
                    let _ = ipc_proxy.send_event(UserEvent::Ui(UiCommand::HideMini));
                    Ok(Value::Bool(true))
                }
                _ => Ok(Value::Null),
            };

            if let Some(ref wv) = *wv_for_ipc.borrow() {
                let js = match reply {
                    Ok(val) => format!(
                        "window.__omniRustResolve({}, true, {});",
                        id,
                        serde_json::to_string(&val).unwrap_or_else(|_| "null".to_string())
                    ),
                    Err(e) => format!(
                        "window.__omniRustResolve({}, false, {});",
                        id,
                        serde_json::to_string(&e).unwrap_or_else(|_| "\"error\"".to_string())
                    ),
                };
                let _ = wv.evaluate_script(&js);
            }
        })
        .build(&main_win)
        .expect("Failed to initialize Edge WebView2 (ensure WebView2 Runtime is installed)");

    *main_webview_cell.borrow_mut() = Some(main_wv);

    let mut mini_win: Option<(Window, WebView)> = None;
    let mut chat_win: Option<(Window, WebView)> = None;
    let main_id = main_win.id();

    event_loop.run(move |event, target, control_flow| {
        *control_flow = ControlFlow::Wait;

        match event {
            Event::WindowEvent {
                window_id,
                event: WindowEvent::CloseRequested,
                ..
            } => {
                if window_id == main_id {
                    // Hide to System Tray cleanly instead of exiting
                    main_win.set_visible(false);
                    *state.ui_visible.lock().unwrap() = false;
                } else if mini_win.as_ref().map(|(w, _)| w.id()) == Some(window_id) {
                    if let Some((w, _)) = mini_win.as_ref() {
                        w.set_visible(false);
                    }
                } else if chat_win.as_ref().map(|(w, _)| w.id()) == Some(window_id) {
                    if let Some((w, _)) = chat_win.as_ref() {
                        w.set_visible(false);
                    }
                }
            }
            Event::UserEvent(UserEvent::TrayMenu(id)) => match id.as_str() {
                "show" => {
                    main_win.set_visible(true);
                    main_win.set_focus();
                    *state.ui_visible.lock().unwrap() = true;
                }
                "tab_lumiscan" | "tab_telegram" | "tab_lnkscan" | "tab_bot" => {
                    let tab = id.strip_prefix("tab_").unwrap_or("lumiscan");
                    *state.pending_tab.lock().unwrap() = Some(tab.to_string());
                    main_win.set_visible(true);
                    main_win.set_focus();
                    *state.ui_visible.lock().unwrap() = true;
                    if let Some(ref wv) = *main_webview_cell.borrow() {
                        let _ = wv.evaluate_script(&format!(
                            "window.dispatchEvent(new CustomEvent('omnihub-switch-tab', {{detail: '{}'}}));",
                            tab
                        ));
                    }
                }
                "autostart" => {
                    let cur = is_autostart_enabled(RUN_REG_PATH, RUN_VALUE_NAME);
                    let next = !cur;
                    set_autostart(RUN_REG_PATH, RUN_VALUE_NAME, next);
                    item_autostart.set_checked(next);
                }
                "quit" => {
                    *control_flow = ControlFlow::Exit;
                }
                _ => {}
            },
            Event::UserEvent(UserEvent::GlobalHotkey) => {
                if let Some(bot) = state.bots.get_active_ui_bot(None) {
                    if let Some(chat_url) = bot["ui"]["chat_url"].as_str() {
                        let _ = proxy.send_event(UserEvent::Ui(UiCommand::ToggleChat {
                            url: chat_url.to_string(),
                            show_only: false,
                        }));
                    }
                }
            }
            Event::UserEvent(UserEvent::Ui(cmd)) => match cmd {
                UiCommand::ShowMain(tab) => {
                    if let Some(t) = tab {
                        *state.pending_tab.lock().unwrap() = Some(t);
                    }
                    main_win.set_visible(true);
                    main_win.set_focus();
                    *state.ui_visible.lock().unwrap() = true;
                }
                UiCommand::ToggleMini { url, show_only } => {
                    if let Some((ref w, ref wv)) = mini_win {
                        if w.is_visible() && !show_only {
                            w.set_visible(false);
                        } else {
                            let _ = wv.load_url(&url);
                            w.set_visible(true);
                            w.set_focus();
                        }
                    } else if let Ok(w) = WindowBuilder::new()
                        .with_title("OmniHub Mini Player")
                        .with_inner_size(LogicalSize::new(360.0, 230.0))
                        .with_always_on_top(true)
                        .with_decorations(false)
                        .build(target)
                    {
                        if let Ok(wv) = WebViewBuilder::with_web_context(&mut web_ctx)
                            .with_url(&url)
                            .with_initialization_script(PYWEBVIEW_BRIDGE_JS)
                            .build(&w)
                        {
                            mini_win = Some((w, wv));
                        }
                    }
                }
                UiCommand::HideMini => {
                    if let Some((ref w, _)) = mini_win {
                        w.set_visible(false);
                    }
                }
                UiCommand::ToggleChat { url, show_only } => {
                    if let Some((ref w, ref wv)) = chat_win {
                        if w.is_visible() && !show_only {
                            w.set_visible(false);
                        } else {
                            let _ = wv.load_url(&url);
                            w.set_visible(true);
                            w.set_focus();
                        }
                    } else if let Ok(w) = WindowBuilder::new()
                        .with_title("OmniHub Quick Chat")
                        .with_inner_size(LogicalSize::new(620.0, 140.0))
                        .with_always_on_top(true)
                        .with_decorations(false)
                        .build(target)
                    {
                        if let Ok(wv) = WebViewBuilder::with_web_context(&mut web_ctx)
                            .with_url(&url)
                            .with_initialization_script(PYWEBVIEW_BRIDGE_JS)
                            .build(&w)
                        {
                            chat_win = Some((w, wv));
                        }
                    }
                }
                UiCommand::HideChat => {
                    if let Some((ref w, _)) = chat_win {
                        w.set_visible(false);
                    }
                }
                UiCommand::Quit => {
                    *control_flow = ControlFlow::Exit;
                }
            },
            _ => {}
        }
    });
}
