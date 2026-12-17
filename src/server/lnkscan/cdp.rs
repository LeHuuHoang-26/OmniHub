//! Lightweight Chromium DevTools Protocol (CDP) deep-scan helper for LnkScan.
//! Launches the user's installed Chrome/Edge/Brave/CocCoc in `--headless=new` mode on a free port,
//! forces `deviceScaleFactor: 1` for exact 1:1 block-to-screenshot pixel alignment,
//! auto-scrolls SPA/lazy-load pages, filters junk UI icons, and harvests granular content blocks.

use crate::paths::paths;
use crate::win_sys::{create_child_job_for_pid, kill_pid, CREATE_NO_WINDOW};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::{Duration, Instant};
use tokio::process::Command;
use tokio_tungstenite::tungstenite::Message as WsMsg;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VisualBlock {
    pub id: usize,
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
    pub tag: String,
    pub selector: String,
    pub text: String,
    #[serde(default)]
    pub full_text: String,
    #[serde(default)]
    pub word_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CdpImageItem {
    pub url: String,
    #[serde(default)]
    pub width: u32,
    #[serde(default)]
    pub height: u32,
    #[serde(default)]
    pub alt: String,
}

pub struct DeepScanResult {
    pub html: String,
    pub extra_images: Vec<CdpImageItem>,
    pub title: String,
    pub screenshot_png: Option<Vec<u8>>,
    pub page_width: u32,
    pub page_height: u32,
    pub blocks: Vec<VisualBlock>,
}

fn pick_free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .ok()
        .and_then(|l| l.local_addr().ok())
        .map(|a| a.port())
        .unwrap_or(19222)
}

pub fn list_chromium_browsers() -> Vec<(&'static str, &'static str, PathBuf)> {
    let local = std::env::var("LOCALAPPDATA").unwrap_or_default();
    let pf = std::env::var("ProgramFiles").unwrap_or_else(|_| r"C:\Program Files".to_string());
    let pf86 =
        std::env::var("ProgramFiles(x86)").unwrap_or_else(|_| r"C:\Program Files (x86)".to_string());

    let defs = [
        (
            "chrome",
            "Google Chrome",
            vec![
                format!(r"{}\Google\Chrome\Application\chrome.exe", pf),
                format!(r"{}\Google\Chrome\Application\chrome.exe", pf86),
                format!(r"{}\Google\Chrome\Application\chrome.exe", local),
            ],
        ),
        (
            "edge",
            "Microsoft Edge",
            vec![
                format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf86),
                format!(r"{}\Microsoft\Edge\Application\msedge.exe", pf),
            ],
        ),
        (
            "brave",
            "Brave",
            vec![
                format!(r"{}\BraveSoftware\Brave-Browser\Application\brave.exe", pf),
                format!(
                    r"{}\BraveSoftware\Brave-Browser\Application\brave.exe",
                    local
                ),
            ],
        ),
        (
            "coccoc",
            "Cốc Cốc",
            vec![
                format!(r"{}\CocCoc\Browser\Application\browser.exe", local),
                format!(r"{}\CocCoc\Browser\Application\browser.exe", pf),
            ],
        ),
    ];

    let mut found = Vec::new();
    for (id, label, cands) in defs {
        for c in cands {
            let p = PathBuf::from(c);
            if p.is_file() {
                found.push((id, label, p));
                break;
            }
        }
    }
    found
}

pub fn find_chromium_exe(preferred: Option<&str>) -> Option<(&'static str, &'static str, PathBuf)> {
    let found = list_chromium_browsers();
    if let Some(pref) = preferred.filter(|s| !s.is_empty() && *s != "auto") {
        if let Some(hit) = found.iter().find(|b| b.0 == pref) {
            return Some(hit.clone());
        }
    }
    found.into_iter().next()
}

/// Deep-scan a JS-rendered URL via headless Chromium CDP.
pub async fn deep_scan_url(
    url: &str,
    use_auth_profile: bool,
    preferred_browser: Option<&str>,
    max_images: usize,
    capture_screenshot: bool,
) -> Result<DeepScanResult, String> {
    let Some((browser_id, _name, exe)) = find_chromium_exe(preferred_browser) else {
        return Err("Không tìm thấy Chrome, Edge, Brave hoặc Cốc Cốc để quét sâu JS.".to_string());
    };

    let port = pick_free_port();
    let mut temp_profile: Option<PathBuf> = None;
    let user_data_dir = if use_auth_profile {
        let saved = paths().data_dir.join(format!("lnkscan_profile_{}", browser_id));
        if saved.is_dir() {
            saved
        } else {
            let tmp = std::env::temp_dir()
                .join(format!("omnihub_cdp_{}", uuid::Uuid::new_v4().simple()));
            let _ = fs::create_dir_all(&tmp);
            temp_profile = Some(tmp.clone());
            tmp
        }
    } else {
        let tmp =
            std::env::temp_dir().join(format!("omnihub_cdp_{}", uuid::Uuid::new_v4().simple()));
        let _ = fs::create_dir_all(&tmp);
        temp_profile = Some(tmp.clone());
        tmp
    };

    let mut child = Command::new(&exe)
        .args([
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--mute-audio",
            "--force-device-scale-factor=1",
            "--window-size=1280,1800",
            &format!("--remote-debugging-port={}", port),
            &format!("--user-data-dir={}", user_data_dir.display()),
            "about:blank",
        ])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .spawn()
        .map_err(|e| format!("Không khởi chạy được trình duyệt headless: {}", e))?;

    let pid = child.id().unwrap_or(0);
    let _job = create_child_job_for_pid(pid);

    let res = run_cdp_session(port, url, max_images, capture_screenshot).await;

    if pid != 0 {
        kill_pid(pid);
    }
    let _ = child.kill().await;
    if let Some(tmp) = temp_profile {
        let _ = remove_dir_quiet(&tmp);
    }
    res
}

fn remove_dir_quiet(p: &Path) -> std::io::Result<()> {
    fs::remove_dir_all(p)
}

async fn run_cdp_session(
    port: u16,
    target_url: &str,
    max_images: usize,
    capture_screenshot: bool,
) -> Result<DeepScanResult, String> {
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(3))
        .build()
        .map_err(|e| e.to_string())?;
    let list_url = format!("http://127.0.0.1:{}/json", port);

    let mut ws_url = String::new();
    let deadline = Instant::now() + Duration::from_secs(12);
    while Instant::now() < deadline {
        if let Ok(resp) = http.get(&list_url).send().await {
            if let Ok(arr) = resp.json::<Vec<Value>>().await {
                if let Some(page) = arr.iter().find(|v| v["type"] == "page") {
                    if let Some(u) = page["webSocketDebuggerUrl"].as_str() {
                        ws_url = u.to_string();
                        break;
                    }
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    if ws_url.is_empty() {
        return Err("Trình duyệt headless không phản hồi cổng CDP (hãy đóng cửa sổ đăng nhập cùng trình duyệt nếu đang mở).".to_string());
    }

    let (mut ws, _) = tokio_tungstenite::connect_async(&ws_url)
        .await
        .map_err(|e| format!("Lỗi kết nối WebSocket CDP: {}", e))?;

    let mut seq = 0u64;
    let mut call_cdp = |method: &str, params: Value| {
        seq += 1;
        let id = seq;
        let msg = json!({ "id": id, "method": method, "params": params }).to_string();
        (id, msg)
    };

    async fn send_and_wait<S>(
        ws: &mut S,
        id: u64,
        msg: String,
        timeout_sec: u64,
    ) -> Result<Value, String>
    where
        S: futures_util::Sink<WsMsg, Error = tokio_tungstenite::tungstenite::Error>
            + futures_util::Stream<Item = Result<WsMsg, tokio_tungstenite::tungstenite::Error>>
            + Unpin,
    {
        ws.send(WsMsg::Text(msg.into()))
            .await
            .map_err(|e| format!("CDP send error: {}", e))?;
        let end = Instant::now() + Duration::from_secs(timeout_sec);
        while Instant::now() < end {
            match tokio::time::timeout(Duration::from_secs(timeout_sec), ws.next()).await {
                Ok(Some(Ok(WsMsg::Text(txt)))) => {
                    if let Ok(v) = serde_json::from_str::<Value>(txt.as_str()) {
                        if v.get("id").and_then(|x| x.as_u64()) == Some(id) {
                            return Ok(v);
                        }
                    }
                }
                Ok(Some(Ok(_))) => continue,
                _ => break,
            }
        }
        Err("CDP timeout".to_string())
    }

    let (id, m) = call_cdp("Page.enable", json!({}));
    let _ = send_and_wait(&mut ws, id, m, 5).await;
    let (id, m) = call_cdp("Runtime.enable", json!({}));
    let _ = send_and_wait(&mut ws, id, m, 5).await;
    // Lock viewport to exact 1280px width with 1:1 DPI scale so screenshot & DOM coords match perfectly
    let (id, m) = call_cdp(
        "Emulation.setDeviceMetricsOverride",
        json!({
            "width": 1280,
            "height": 1800,
            "deviceScaleFactor": 1,
            "mobile": false
        }),
    );
    let _ = send_and_wait(&mut ws, id, m, 5).await;

    let (id, m) = call_cdp("Page.navigate", json!({ "url": target_url }));
    send_and_wait(&mut ws, id, m, 20).await?;
    tokio::time::sleep(Duration::from_millis(2200)).await;

    // Auto-scroll loop to trigger SPA lazy-loading (PikPak, Facebook, webtoons, news)
    let mut last_height = 0i64;
    let mut stable_ticks = 0u8;
    for _ in 0..10 {
        let (id, m) = call_cdp(
            "Runtime.evaluate",
            json!({
                "expression": "(() => { window.scrollBy(0, window.innerHeight * 1.4); return document.body ? document.body.scrollHeight : 0; })()",
                "returnByValue": true
            }),
        );
        let h = send_and_wait(&mut ws, id, m, 8)
            .await
            .ok()
            .and_then(|v| v["result"]["result"]["value"].as_i64())
            .unwrap_or(0);
        tokio::time::sleep(Duration::from_millis(450)).await;
        if h > 0 && h == last_height {
            stable_ticks += 1;
            if stable_ticks >= 2 {
                break;
            }
        } else {
            last_height = h;
            stable_ticks = 0;
        }
    }

    if capture_screenshot {
        let (id, m) = call_cdp(
            "Runtime.evaluate",
            json!({ "expression": "window.scrollTo(0, 0);", "returnByValue": true }),
        );
        let _ = send_and_wait(&mut ws, id, m, 5).await;
        tokio::time::sleep(Duration::from_millis(250)).await;
    }

    // Harvest rendered DOM + clean high-res images + granular semantic/div blocks for Visual Picker
    let harvest_js = format!(
        r#"(() => {{
            const isJunkImg = (u) => {{
                const lc = String(u || '').toLowerCase();
                return !lc.startsWith('http')
                    || lc.includes('rsrc.php')
                    || lc.includes('fb_icon')
                    || lc.includes('favicon')
                    || lc.includes('emoji')
                    || lc.includes('sprite')
                    || lc.includes('spacer')
                    || lc.includes('blank.gif')
                    || lc.includes('/icons/')
                    || lc.endsWith('.svg')
                    || lc.endsWith('.ico');
            }};
            const imgMap = new Map();
            const addImg = (u, w, h, alt) => {{
                if (!u || typeof u !== 'string') return;
                const s = u.trim();
                if (isJunkImg(s)) return;
                const pw = Number(w || 0), ph = Number(h || 0);
                if ((pw > 0 && pw < 160) && (ph > 0 && ph < 160)) return;
                const prev = imgMap.get(s);
                if (!prev || (pw * ph) > (prev.width * prev.height)) {{
                    imgMap.set(s, {{ url: s, width: pw, height: ph, alt: String(alt || '').trim().slice(0, 120) }});
                }}
            }};
            for (const img of document.querySelectorAll('img')) {{
                const nw = img.naturalWidth || img.width || 0;
                const nh = img.naturalHeight || img.height || 0;
                const alt = img.getAttribute('alt') || '';
                let bestUrl = img.getAttribute('data-original')
                    || img.getAttribute('data-full-src')
                    || img.getAttribute('data-lazy-src')
                    || img.getAttribute('data-src');
                const ss = img.getAttribute('srcset');
                if (!bestUrl && ss) {{
                    const parts = ss.split(',').map(x => x.trim().split(/\s+/)).filter(p => p[0]);
                    if (parts.length) bestUrl = parts[parts.length - 1][0];
                }}
                if (!bestUrl) bestUrl = img.currentSrc || img.src;
                if (bestUrl) {{
                    try {{ bestUrl = new URL(bestUrl, location.href).href; }} catch {{}}
                    addImg(bestUrl, nw, nh, alt);
                }}
            }}
            for (const el of document.querySelectorAll('[style*="background-image"]')) {{
                const r = el.getBoundingClientRect();
                if (r.width < 180 && r.height < 180) continue;
                const bg = el.style.backgroundImage || '';
                const m = bg.match(/url\(["']?(https?:\/\/[^"')]+)["']?\)/i);
                if (m) addImg(m[1], Math.round(r.width), Math.round(r.height), '');
            }}

            const maxShotH = 6000;
            const pageW = 1280;
            const pageH = Math.min(maxShotH, Math.max(document.body ? document.body.scrollHeight : 1800, 900));

            const blocks = [];
            if ({want_blocks}) {{
                const cssPath = (el) => {{
                    if (el.id && /^[A-Za-z_][\w-]*$/.test(el.id)) return '#' + el.id;
                    const parts = [];
                    let cur = el;
                    for (let d = 0; d < 5 && cur && cur.nodeType === 1 && cur.tagName !== 'HTML'; d++) {{
                        let s = cur.tagName.toLowerCase();
                        if (cur.id && /^[A-Za-z_][\w-]*$/.test(cur.id)) {{ parts.unshift('#' + cur.id); break; }}
                        const parent = cur.parentElement;
                        if (parent) {{
                            const sibs = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
                            if (sibs.length > 1) s += ':nth-of-type(' + (sibs.indexOf(cur) + 1) + ')';
                        }}
                        parts.unshift(s);
                        cur = parent;
                    }}
                    return parts.join(' > ');
                }};
                const sy = window.scrollY || 0;
                const seenKeys = new Set();
                const candidates = document.querySelectorAll('h1,h2,h3,h4,p,blockquote,pre,li,figure,div,section,article');
                let bid = 0;
                for (const el of candidates) {{
                    const tag = el.tagName.toLowerCase();
                    if (el.closest('script,style,noscript,svg')) continue;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    const top = r.top + sy;
                    if (r.width < 60 || r.height < 14 || top >= pageH || top + r.height <= 0) continue;
                    // For generic containers (div/section/article), only pick if they hold direct text or no granular text-child blocks
                    if (tag === 'div' || tag === 'section' || tag === 'article') {{
                        const hasBlockChildren = el.querySelector('p,h1,h2,h3,h4,blockquote,pre,li');
                        const directTxt = Array.from(el.childNodes)
                            .filter(n => n.nodeType === 3)
                            .map(n => n.textContent || '')
                            .join(' ')
                            .replace(/\s+/g, ' ')
                            .trim();
                        if (hasBlockChildren && directTxt.length < 24) continue;
                        if (!hasBlockChildren && r.height > 1800 && directTxt.length < 24) continue;
                    }}
                    const fullTxt = (el.innerText || '').trim().replace(/\n{{3,}}/g, '\n\n');
                    const oneLine = fullTxt.replace(/\s+/g, ' ');
                    if (oneLine.length < 8) continue;
                    const key = Math.round(r.left/8) + ':' + Math.round(top/8) + ':' + Math.round(r.width/8) + ':' + Math.round(r.height/8);
                    if (seenKeys.has(key)) continue;
                    seenKeys.add(key);
                    const wc = oneLine.split(/\s+/).filter(Boolean).length;
                    blocks.push({{
                        id: ++bid,
                        x: Math.max(0, Math.min(pageW - 4, r.left)),
                        y: Math.max(0, Math.min(pageH - 4, top)),
                        w: Math.max(12, Math.min(pageW - Math.max(0, r.left), r.width)),
                        h: Math.max(12, Math.min(pageH - Math.max(0, top), r.height)),
                        tag,
                        selector: cssPath(el),
                        text: oneLine.slice(0, 120),
                        full_text: fullTxt.slice(0, 12000),
                        word_count: wc
                    }});
                    if (blocks.length >= 280) break;
                }}
                blocks.sort((a, b) => (a.y - b.y) || (a.x - b.x));
            }}
            return {{
                title: document.title || '',
                html: document.documentElement ? document.documentElement.outerHTML : '',
                images: Array.from(imgMap.values()).slice(0, {max_img}),
                pageWidth: pageW,
                pageHeight: pageH,
                blocks
            }};
        }})()"#,
        want_blocks = if capture_screenshot { "true" } else { "false" },
        max_img = max_images
    );

    let (id, m) = call_cdp(
        "Runtime.evaluate",
        json!({ "expression": harvest_js, "returnByValue": true }),
    );
    let eval_resp = send_and_wait(&mut ws, id, m, 15).await?;
    let val = &eval_resp["result"]["result"]["value"];
    let title = val["title"].as_str().unwrap_or("").to_string();
    let html = val["html"].as_str().unwrap_or("").to_string();
    let page_width = val["pageWidth"].as_u64().unwrap_or(1280) as u32;
    let page_height = val["pageHeight"].as_u64().unwrap_or(1800) as u32;
    let extra_images: Vec<CdpImageItem> = val["images"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|x| serde_json::from_value::<CdpImageItem>(x.clone()).ok())
                .collect()
        })
        .unwrap_or_default();
    let blocks: Vec<VisualBlock> = val["blocks"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|b| serde_json::from_value::<VisualBlock>(b.clone()).ok())
                .collect()
        })
        .unwrap_or_default();

    let mut screenshot_png = None;
    if capture_screenshot {
        let (id, m) = call_cdp(
            "Page.captureScreenshot",
            json!({
                "format": "png",
                "fromSurface": true,
                "captureBeyondViewport": true,
                "clip": {
                    "x": 0,
                    "y": 0,
                    "width": page_width,
                    "height": page_height,
                    "scale": 1
                }
            }),
        );
        if let Ok(sc) = send_and_wait(&mut ws, id, m, 18).await {
            if let Some(b64) = sc["result"]["data"].as_str() {
                use base64::Engine;
                if let Ok(bytes) = base64::engine::general_purpose::STANDARD.decode(b64) {
                    screenshot_png = Some(bytes);
                }
            }
        }
    }

    Ok(DeepScanResult {
        html,
        extra_images,
        title,
        screenshot_png,
        page_width,
        page_height,
        blocks,
    })
}
