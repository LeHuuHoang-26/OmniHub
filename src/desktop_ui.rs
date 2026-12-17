//! Native Windows Tauri v2 Desktop Shell (`tao` + `wry` Edge WebView2 + `tray-icon` + `global-hotkey` + `rfd`).
//! Zero .NET CLR / zero pythonnet: embeds WebView2 natively inside the single Rust binary and
//! injects a `window.pywebview.api` compatible JS bridge so all existing `web/js/*.js` works unchanged.

use crate::config::load_bot_overlay_config;
use crate::paths::{paths, APP_NAME, RUN_REG_PATH, RUN_VALUE_NAME};
use crate::state::{AppState, UiCommand};
use crate::win_sys::{
    apply_hwnd_icon, capture_screen_region_png, is_autostart_enabled, open_in_explorer,
    parse_hotkey_spec, set_autostart, set_windows_app_id,
};
use global_hotkey::hotkey::{Code, HotKey, Modifiers};
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager};
use serde_json::Value;
use std::path::PathBuf;
use tao::dpi::LogicalSize;
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder};
use tao::platform::windows::{WindowBuilderExtWindows, WindowExtWindows};
use tao::window::{Window, WindowBuilder};
use tokio::sync::mpsc::UnboundedReceiver;
use tray_icon::menu::{CheckMenuItem, Menu, MenuEvent, MenuItem, PredefinedMenuItem};
use tray_icon::{Icon, MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use wry::{WebContext, WebView, WebViewBuilder};

const EMBEDDED_LOGO_PNG: &[u8] = include_bytes!("../assets/omnihub.png");
const APP_USER_MODEL_ID: &str = "OmniHub.Desktop.Rust";

#[derive(Debug, Clone)]
enum UserEvent {
    Ui(UiCommand),
    TrayMenu(String),
    TrayActivate,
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
      pick_files: (arg1, arg2) => {
        if (typeof arg1 === 'boolean') {
          const flt = Array.isArray(arg2) ? arg2.join(' ') : String(arg2 || '');
          const kind = flt.toLowerCase().includes('txt') ? 'cookies' : 'all';
          return callNative('pick_files', { kind, multiple: arg1 });
        }
        return callNative('pick_files', { kind: arg1 || 'all', multiple: Boolean(arg2) });
      },
      save_text_file: (content, suggested, filter) => callNative('save_text_file', { content: String(content || ''), suggested: suggested || 'export.txt', filter: filter || '' }),
      save_binary_base64: (dataUrl, suggested, filter) => callNative('save_binary_base64', { data_url: String(dataUrl || ''), suggested: suggested || 'export.png', filter: filter || '' }),
      capture_screen_region: () => callNative('capture_screen_region', {}),
      open_path: (p, select) => callNative('open_path', { path: p || '', select: Boolean(select) }),
      minimize_to_tray: () => callNative('minimize_to_tray', {}),
      close_chat: () => callNative('hide_chat', {}),
      hide_mini: () => callNative('hide_mini', {}),
    }
  };
  window.dispatchEvent(new Event('pywebviewready'));
})();
"#;

fn load_logo_rgba(size: u32) -> Option<(Vec<u8>, u32, u32)> {
    let assets = &paths().assets_dir;
    let img = image::open(assets.join("omnihub.png"))
        .or_else(|_| image::open(assets.join("omnihub.ico")))
        .or_else(|_| image::load_from_memory(EMBEDDED_LOGO_PNG))
        .ok()?;
    let rgba = img
        .resize_exact(size, size, image::imageops::FilterType::Lanczos3)
        .to_rgba8();
    let (w, h) = rgba.dimensions();
    Some((rgba.into_raw(), w, h))
}

fn load_window_icon(size: u32) -> Option<tao::window::Icon> {
    let (raw, w, h) = load_logo_rgba(size)?;
    tao::window::Icon::from_rgba(raw, w, h).ok()
}

fn load_tray_icon() -> Option<Icon> {
    let ico_path = paths().assets_dir.join("omnihub.ico");
    // 1. Native Windows .ico loader (multi-resolution crisp at all DPIs)
    if ico_path.is_file() {
        if let Ok(icon) = Icon::from_path(&ico_path, Some((32, 32))) {
            return Some(icon);
        }
    }
    // 2. Embedded EXE resource #1 (`1 ICON` from build.rs)
    if let Ok(icon) = Icon::from_resource(1, Some((32, 32))) {
        return Some(icon);
    }
    // 3. Embedded PNG logo compiled directly into the binary
    if let Some((raw, w, h)) = load_logo_rgba(32) {
        if let Ok(icon) = Icon::from_rgba(raw, w, h) {
            return Some(icon);
        }
    }
    None
}

pub fn run_desktop_shell(
    state: AppState,
    mut ui_rx: UnboundedReceiver<UiCommand>,
    start_minimized: bool,
    initial_tab: Option<String>,
) {
    // Must be called BEFORE creating any windows so Taskbar & pinned Taskbar resolve our logo
    set_windows_app_id(APP_USER_MODEL_ID);
    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    // Forward async UiCommands into the tao UI event loop
    let proxy_ui = proxy.clone();
    std::thread::spawn(move || {
        while let Some(cmd) = ui_rx.blocking_recv() {
            let _ = proxy_ui.send_event(UserEvent::Ui(cmd));
        }
    });

    // Forward tray menu clicks & tray icon left-click/double-click restore
    let proxy_tray = proxy.clone();
    MenuEvent::set_event_handler(Some(move |ev: MenuEvent| {
        let _ = proxy_tray.send_event(UserEvent::TrayMenu(ev.id.0));
    }));
    let proxy_tray_click = proxy.clone();
    TrayIconEvent::set_event_handler(Some(move |ev: TrayIconEvent| match ev {
        TrayIconEvent::Click {
            button: MouseButton::Left,
            button_state: MouseButtonState::Up,
            ..
        }
        | TrayIconEvent::DoubleClick {
            button: MouseButton::Left,
            ..
        } => {
            let _ = proxy_tray_click.send_event(UserEvent::TrayActivate);
        }
        _ => {}
    }));

    // Global hotkey (defaults to saved bot_overlay.json hotkey, e.g. Alt+M)
    let hotkey_mgr = GlobalHotKeyManager::new().ok();
    let mut current_hotkey: Option<HotKey> = None;
    if let Some(ref mgr) = hotkey_mgr {
        let initial_spec = load_bot_overlay_config().hotkey;
        let hk = build_hotkey_from_spec(&initial_spec)
            .unwrap_or_else(|| HotKey::new(Some(Modifiers::ALT), Code::KeyM));
        if mgr.register(hk).is_ok() {
            current_hotkey = Some(hk);
        }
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

    let ico_path = p.assets_dir.join("omnihub.ico");
    let main_win = WindowBuilder::new()
        .with_title(APP_NAME)
        .with_window_icon(load_window_icon(32))
        .with_taskbar_icon(load_window_icon(64))
        .with_inner_size(LogicalSize::new(1280.0, 820.0))
        .with_maximized(true)
        .with_visible(!start_minimized)
        .build(&event_loop)
        .expect("Failed to create main OmniHub window");
    apply_hwnd_icon(main_win.hwnd(), &ico_path);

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
                    let kind = args.get("kind").and_then(|x| x.as_str()).unwrap_or("all");
                    let multi = args.get("multiple").and_then(|x| x.as_bool()).unwrap_or(false);
                    let mut dlg = rfd::FileDialog::new();
                    dlg = match kind {
                        "images" => dlg.add_filter("Hình ảnh", &["png", "jpg", "jpeg", "webp", "bmp"]),
                        "excel" => dlg.add_filter("Excel / CSV", &["xlsx", "xlsm", "xls", "csv"]),
                        "cookies" => dlg.add_filter("Cookies", &["txt"]),
                        "bot" => dlg.add_filter("Bot / Script", &["exe", "py", "pyw", "bat", "cmd", "ps1", "js"]),
                        _ => dlg,
                    };
                    let picked = if multi {
                        dlg.pick_files().unwrap_or_default()
                    } else {
                        dlg.pick_file().into_iter().collect()
                    };
                    let list: Vec<Value> = picked
                        .into_iter()
                        .map(|p| Value::String(p.to_string_lossy().to_string()))
                        .collect();
                    Ok(Value::Array(list))
                }
                "save_text_file" => {
                    let content = args.get("content").and_then(|x| x.as_str()).unwrap_or("");
                    let suggested = args.get("suggested").and_then(|x| x.as_str()).unwrap_or("export.txt");
                    if let Some(path) = rfd::FileDialog::new().set_file_name(suggested).save_file() {
                        match std::fs::write(&path, content.as_bytes()) {
                            Ok(()) => Ok(serde_json::json!({ "ok": true, "path": path.to_string_lossy() })),
                            Err(e) => Err(format!("Không lưu được file: {}", e)),
                        }
                    } else {
                        Ok(serde_json::json!({ "ok": false, "cancelled": true }))
                    }
                }
                "save_binary_base64" => {
                    let data_url = args.get("data_url").and_then(|x| x.as_str()).unwrap_or("");
                    let suggested = args.get("suggested").and_then(|x| x.as_str()).unwrap_or("export.png");
                    let b64 = data_url.split_once(',').map(|(_, b)| b).unwrap_or(data_url);
                    use base64::Engine;
                    match base64::engine::general_purpose::STANDARD.decode(b64.trim()) {
                        Ok(bytes) => {
                            if let Some(path) = rfd::FileDialog::new().set_file_name(suggested).save_file() {
                                match std::fs::write(&path, &bytes) {
                                    Ok(()) => Ok(serde_json::json!({ "ok": true, "path": path.to_string_lossy() })),
                                    Err(e) => Err(format!("Không lưu được file: {}", e)),
                                }
                            } else {
                                Ok(serde_json::json!({ "ok": false, "cancelled": true }))
                            }
                        }
                        Err(e) => Err(format!("Dữ liệu base64 không hợp lệ: {}", e)),
                    }
                }
                "capture_screen_region" => match capture_screen_region_png() {
                    Ok(Some(p)) => Ok(serde_json::json!({ "ok": true, "path": p.to_string_lossy() })),
                    Ok(None) => Ok(serde_json::json!({ "ok": false, "cancelled": true })),
                    Err(e) => Ok(serde_json::json!({ "ok": false, "error": e })),
                },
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
            Event::UserEvent(UserEvent::TrayActivate) => {
                main_win.set_visible(true);
                main_win.set_minimized(false);
                main_win.set_focus();
                *state.ui_visible.lock().unwrap() = true;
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
                        .with_window_icon(load_window_icon(32))
                        .with_taskbar_icon(load_window_icon(64))
                        .with_inner_size(LogicalSize::new(360.0, 230.0))
                        .with_always_on_top(true)
                        .with_decorations(false)
                        .build(target)
                    {
                        apply_hwnd_icon(w.hwnd(), &ico_path);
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
                        .with_window_icon(load_window_icon(32))
                        .with_taskbar_icon(load_window_icon(64))
                        .with_inner_size(LogicalSize::new(620.0, 140.0))
                        .with_always_on_top(true)
                        .with_decorations(false)
                        .build(target)
                    {
                        apply_hwnd_icon(w.hwnd(), &ico_path);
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
                UiCommand::UpdateHotkey(spec) => {
                    if let (Some(ref mgr), Some(new_hk)) = (&hotkey_mgr, build_hotkey_from_spec(&spec)) {
                        if let Some(old_hk) = current_hotkey.take() {
                            let _ = mgr.unregister(old_hk);
                        }
                        if mgr.register(new_hk).is_ok() {
                            current_hotkey = Some(new_hk);
                        }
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

fn build_hotkey_from_spec(spec: &str) -> Option<HotKey> {
    let (mods_list, key) = parse_hotkey_spec(spec)?;
    let mut mods = Modifiers::empty();
    for m in mods_list {
        match m.as_str() {
            "alt" => mods |= Modifiers::ALT,
            "ctrl" | "control" => mods |= Modifiers::CONTROL,
            "shift" => mods |= Modifiers::SHIFT,
            "win" | "super" => mods |= Modifiers::SUPER,
            _ => {}
        }
    }
    let code = match key.as_str() {
        "a" => Code::KeyA, "b" => Code::KeyB, "c" => Code::KeyC, "d" => Code::KeyD,
        "e" => Code::KeyE, "f" => Code::KeyF, "g" => Code::KeyG, "h" => Code::KeyH,
        "i" => Code::KeyI, "j" => Code::KeyJ, "k" => Code::KeyK, "l" => Code::KeyL,
        "m" => Code::KeyM, "n" => Code::KeyN, "o" => Code::KeyO, "p" => Code::KeyP,
        "q" => Code::KeyQ, "r" => Code::KeyR, "s" => Code::KeyS, "t" => Code::KeyT,
        "u" => Code::KeyU, "v" => Code::KeyV, "w" => Code::KeyW, "x" => Code::KeyX,
        "y" => Code::KeyY, "z" => Code::KeyZ,
        "0" => Code::Digit0, "1" => Code::Digit1, "2" => Code::Digit2, "3" => Code::Digit3,
        "4" => Code::Digit4, "5" => Code::Digit5, "6" => Code::Digit6, "7" => Code::Digit7,
        "8" => Code::Digit8, "9" => Code::Digit9,
        "f1" => Code::F1, "f2" => Code::F2, "f3" => Code::F3, "f4" => Code::F4,
        "f5" => Code::F5, "f6" => Code::F6, "f7" => Code::F7, "f8" => Code::F8,
        "f9" => Code::F9, "f10" => Code::F10, "f11" => Code::F11, "f12" => Code::F12,
        "space" => Code::Space, "tab" => Code::Tab, "enter" => Code::Enter,
        "escape" | "esc" => Code::Escape,
        _ => return None,
    };
    Some(HotKey::new(if mods.is_empty() { None } else { Some(mods) }, code))
}
