"""Headless Chromium CDP full-page screenshotter and Pillow smart-whitespace page slicer."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, AsyncIterator
from urllib.parse import urlparse

from core.win_job import SUBPROCESS_FLAGS, assign_pid_to_job
from .media_utils import (
    find_chromium_binary,
    load_mozilla_cookies_list,
    upgrade_highres_image_url,
)
from .profile_manager import lnkscan_profile_manager

_WS_URL_RE = re.compile(r"(ws://127\.0\.0\.1:\d+/\S+)")


def _kill_proc_tree(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    pid = proc.pid
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            pass
    if proc.poll() is None and os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                creationflags=SUBPROCESS_FLAGS,
            )
        except Exception:
            pass


def _read_devtools_ws_from_profile(user_data_dir: Path) -> str:
    port_file = user_data_dir / "DevToolsActivePort"
    if not port_file.is_file():
        return ""
    try:
        lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
        if len(lines) >= 2 and lines[0].isdigit():
            path = lines[1] if lines[1].startswith("/") else f"/{lines[1]}"
            return f"ws://127.0.0.1:{lines[0]}{path}"
    except Exception:
        pass
    return ""


async def _cdp_call(
    ws: Any,
    msg_id_box: list[int],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 25.0,
    event_sink: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    msg_id_box[0] += 1
    req_id = msg_id_box[0]
    payload: dict[str, Any] = {"id": req_id, "method": method}
    if params:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    deadline = time.monotonic() + timeout
    while True:
        rem = max(0.1, deadline - time.monotonic())
        raw = await asyncio.wait_for(ws.recv(), timeout=rem)
        data = json.loads(raw)
        if "id" not in data:
            if event_sink is not None:
                event_sink.append(data)
            continue
        if data.get("id") == req_id:
            if data.get("error"):
                raise RuntimeError(f"CDP {method} error: {data['error']}")
            return data.get("result") or {}


async def _drain_cdp_events(ws: Any, event_sink: list[dict[str, Any]], wait_sec: float = 0.35) -> None:
    deadline = time.monotonic() + max(0.05, wait_sec)
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            data = json.loads(raw)
            if "id" not in data:
                event_sink.append(data)
        except asyncio.TimeoutError:
            break
        except Exception:
            break


def _crop_png_by_ratio(png_bytes: bytes, crop_box: dict[str, float]) -> bytes:
    """Crop a captured PNG using normalized 0..1 box coordinates."""
    from PIL import Image

    with Image.open(BytesIO(png_bytes)) as im:
        w, h = im.size
        left = max(0, min(w - 2, int(round(w * float(crop_box.get("left", 0.0))))))
        top = max(0, min(h - 2, int(round(h * float(crop_box.get("top", 0.0))))))
        right = max(left + 2, min(w, int(round(w * float(crop_box.get("right", 1.0))))))
        bottom = max(top + 2, min(h, int(round(h * float(crop_box.get("bottom", 1.0))))))
        cropped = im.crop((left, top, right, bottom))
        out = BytesIO()
        cropped.save(out, format="PNG", optimize=True)
        return out.getvalue()


_PREP_SCROLL_JS = """
(async (capHeight) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const maxH = Math.min(document.body?.scrollHeight || 0, capHeight);
  for (let y = 0; y < maxH; y += 900) {
    window.scrollTo(0, y);
    await sleep(85);
  }
  window.scrollTo(0, 0);
  const imgs = Array.from(document.images || []).slice(0, 40);
  await Promise.race([
    Promise.all(imgs.map((img) => img.complete ? Promise.resolve() : new Promise((r) => { img.onload = r; img.onerror = r; }))),
    sleep(3200)
  ]);
  return { h: Math.max(document.documentElement?.scrollHeight || 900, document.body?.scrollHeight || 900) };
})
"""

_HIDE_STICKY_JS = """
(() => {
  for (const el of document.querySelectorAll('*')) {
    const st = getComputedStyle(el);
    if ((st.position === 'fixed' || st.position === 'sticky') && el.getBoundingClientRect().height < 360) {
      el.style.setProperty('display', 'none', 'important');
    }
  }
})()
"""

_DOM_MAP_JS = """
(() => {
  const escIdent = (v) => (window.CSS && CSS.escape) ? CSS.escape(v) : String(v).replace(/[^a-zA-Z0-9_-]/g, '\\\\$&');
  const buildSelector = (el) => {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      const idSel = '#' + escIdent(el.id);
      try { if (document.querySelectorAll(idSel).length === 1) return idSel; } catch {}
    }
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
      if (cur.id) {
        const anchor = '#' + escIdent(cur.id);
        try {
          if (document.querySelectorAll(anchor).length === 1) {
            parts.unshift(anchor);
            return parts.join(' > ');
          }
        } catch {}
      }
      const tag = cur.tagName.toLowerCase();
      if (tag === 'body') {
        parts.unshift('body');
        break;
      }
      const clsList = Array.from(cur.classList || []).filter((c) => c && c.length < 36 && !/[:\\[\\]\\d]{4,}/.test(c)).slice(0, 2);
      if (clsList.length) {
        const cand = tag + '.' + clsList.map(escIdent).join('.');
        try {
          if (document.querySelectorAll(cand).length === 1 && parts.length === 0) return cand;
        } catch {}
      }
      const parent = cur.parentElement;
      if (!parent) { parts.unshift(tag); break; }
      const sibs = Array.from(parent.children).filter((ch) => ch.tagName === cur.tagName);
      const nth = sibs.length > 1 ? `:nth-of-type(${sibs.indexOf(cur) + 1})` : '';
      parts.unshift(tag + nth);
      cur = parent;
      if (parts.length >= 6) break;
    }
    return parts.join(' > ');
  };

  const skipTags = new Set(['HTML','BODY','HEAD','SCRIPT','STYLE','NOSCRIPT','SVG','PATH','NAV','FOOTER','ASIDE']);
  const cands = document.querySelectorAll('h1,h2,h3,h4,p,blockquote,pre,table,ul,ol,article,section,main,div');
  const out = [];
  const docH = Math.max(document.documentElement?.scrollHeight || 900, document.body?.scrollHeight || 900);
  for (const el of cands) {
    if (out.length >= 260) break;
    if (skipTags.has(el.tagName)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 120 || rect.height < 16) continue;
    if (el.tagName === 'DIV' && rect.height > Math.min(docH * 0.72, 2200) && el.children.length > 4) continue;
    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (txt.length < 8 && !el.querySelector('img,table,pre')) continue;
    const sel = buildSelector(el);
    if (!sel) continue;
    out.push({
      id: out.length,
      selector: sel,
      tag: el.tagName.toLowerCase(),
      x: Math.max(0, Math.round(rect.left + window.scrollX)),
      y: Math.max(0, Math.round(rect.top + window.scrollY)),
      w: Math.round(rect.width),
      h: Math.round(rect.height),
      text: txt.slice(0, 110),
    });
  }
  return {
    html: document.documentElement.outerHTML || '',
    blocks: out,
    height: docH,
  };
})()
"""


@contextlib.asynccontextmanager
async def _acquire_browser_profile_dir(
    use_auth_profile: bool,
    prefix: str,
    preferred_browser: str = "auto",
) -> AsyncIterator[tuple[Path, Path, str]]:
    """Yield (user_data_dir, scratch_dir, browser_exe) matching browser binary strictly to its profile."""
    if use_auth_profile and lnkscan_profile_manager.has_profile(preferred_browser):
        scratch_dir = Path(tempfile.mkdtemp(prefix=prefix))
        try:
            async with lnkscan_profile_manager.acquire_for_headless(preferred_browser) as (pdir, browser_exe):
                yield pdir, scratch_dir, browser_exe
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)
    else:
        browser_exe = find_chromium_binary(preferred_browser)
        if not browser_exe:
            raise RuntimeError("Không tìm thấy Google Chrome hoặc Microsoft Edge trên máy.")
        tmp_dir = Path(tempfile.mkdtemp(prefix=prefix))
        user_data_dir = tmp_dir / "profile"
        user_data_dir.mkdir(parents=True, exist_ok=True)
        try:
            yield user_data_dir, tmp_dir, browser_exe
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def _run_cdp_browser(
    target: str,
    *,
    is_html: bool,
    viewport_width: int,
    device_scale: int,
    max_height: int,
    hide_sticky: bool,
    collect_dom_map: bool,
    use_auth_profile: bool = False,
    auth_browser: str = "auto",
) -> dict[str, Any]:
    import urllib.request
    import websockets

    async with _acquire_browser_profile_dir(use_auth_profile and not is_html, "omnihub_cdp_", auth_browser) as (user_data_dir, scratch_dir, browser_exe):
        proc: subprocess.Popen[bytes] | None = None
        try:
            nav_url = target
            if is_html:
                html_file = scratch_dir / "reader.html"
                html_file.write_text(target, encoding="utf-8")
                nav_url = html_file.as_uri()

            cmd = [
                browser_exe,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--hide-scrollbars",
                "--mute-audio",
                "--remote-debugging-port=0",
                f"--user-data-dir={user_data_dir}",
                f"--window-size={viewport_width},900",
                "about:blank",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=SUBPROCESS_FLAGS,
            )
            assign_pid_to_job(proc.pid)

            browser_ws = ""
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline and not browser_ws:
                if proc.poll() is not None:
                    raise RuntimeError(f"Headless browser thoát sớm với mã {proc.returncode}.")
                browser_ws = _read_devtools_ws_from_profile(user_data_dir)
                if browser_ws:
                    break
                await asyncio.sleep(0.12)
            if not browser_ws:
                raise RuntimeError("Không kết nối được cổng DevTools của Edge/Chrome headless.")

            port_m = re.search(r"127\.0\.0\.1:(\d+)", browser_ws)
            assert port_m is not None
            debug_port = port_m.group(1)

            def _get_page_ws() -> str:
                with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=3.0) as resp:
                    items = json.loads(resp.read().decode("utf-8"))
                    for it in items:
                        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
                            return str(it["webSocketDebuggerUrl"])
                return ""

            page_ws_url = await asyncio.to_thread(_get_page_ws)
            if not page_ws_url:
                raise RuntimeError("Không tìm thấy page target trên headless browser.")

            async with websockets.connect(page_ws_url, max_size=64 * 1024 * 1024) as ws:
                mid = [0]
                await _cdp_call(ws, mid, "Page.enable")
                await _cdp_call(ws, mid, "Runtime.enable")
                await _cdp_call(
                    ws,
                    mid,
                    "Emulation.setDeviceMetricsOverride",
                    {"width": viewport_width, "height": 900, "deviceScaleFactor": device_scale, "mobile": False},
                )
                await _cdp_call(ws, mid, "Page.navigate", {"url": nav_url}, timeout=30.0)
                await asyncio.sleep(0.5 if is_html else 1.2)

                await _cdp_call(
                    ws,
                    mid,
                    "Runtime.evaluate",
                    {"expression": f"({_PREP_SCROLL_JS})({int(max_height)})", "awaitPromise": True, "returnByValue": True},
                    timeout=22.0,
                )
                if hide_sticky and not is_html:
                    await _cdp_call(ws, mid, "Runtime.evaluate", {"expression": _HIDE_STICKY_JS})

                metrics = await _cdp_call(ws, mid, "Page.getLayoutMetrics")
                content_size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
                total_h = max(900, min(max_height, int(round(float(content_size.get("height") or 1200)))))
                await _cdp_call(
                    ws,
                    mid,
                    "Emulation.setDeviceMetricsOverride",
                    {"width": viewport_width, "height": total_h, "deviceScaleFactor": device_scale, "mobile": False},
                )
                await asyncio.sleep(0.15)

                dom_res: dict[str, Any] = {}
                if collect_dom_map:
                    eval_res = await _cdp_call(
                        ws,
                        mid,
                        "Runtime.evaluate",
                        {"expression": _DOM_MAP_JS, "returnByValue": True},
                        timeout=15.0,
                    )
                    dom_res = dict((eval_res.get("result") or {}).get("value") or {})

                shot = await _cdp_call(
                    ws,
                    mid,
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": True, "fromSurface": True},
                    timeout=35.0,
                )
                b64 = str(shot.get("data") or "")
                if not b64:
                    raise RuntimeError("Trình duyệt không trả về dữ liệu ảnh chụp.")

                return {
                    "png_bytes": base64.b64decode(b64),
                    "width": viewport_width,
                    "height": total_h,
                    "blocks": dom_res.get("blocks") or [],
                    "html": str(dom_res.get("html") or ""),
                }
        finally:
            await asyncio.to_thread(_kill_proc_tree, proc)


async def capture_fullpage_png(
    target: str,
    *,
    is_html: bool = False,
    viewport_width: int = 1080,
    hide_sticky: bool = True,
    crop_box: dict[str, float] | None = None,
    use_auth_profile: bool = False,
    auth_browser: str = "auto",
) -> bytes:
    """Capture a crisp Full-Page PNG via ephemeral Headless Chrome/Edge CDP (0 MB idle RAM)."""
    res = await _run_cdp_browser(
        target,
        is_html=is_html,
        viewport_width=viewport_width,
        device_scale=2,
        max_height=24000,
        hide_sticky=hide_sticky,
        collect_dom_map=False,
        use_auth_profile=use_auth_profile,
        auth_browser=auth_browser,
    )
    png_bytes = bytes(res["png_bytes"])
    if crop_box:
        png_bytes = await asyncio.to_thread(_crop_png_by_ratio, png_bytes, crop_box)
    return png_bytes


async def capture_page_with_dom_map(
    url: str,
    *,
    viewport_width: int = 1080,
    max_height: int = 12000,
    use_auth_profile: bool = False,
    auth_browser: str = "auto",
) -> dict[str, Any]:
    """Capture live webpage screenshot (1:1 CSS pixels) alongside candidate DOM block boxes for Visual Picker."""
    return await _run_cdp_browser(
        url,
        is_html=False,
        viewport_width=viewport_width,
        device_scale=1,
        max_height=max_height,
        hide_sticky=True,
        collect_dom_map=True,
        use_auth_profile=use_auth_profile,
        auth_browser=auth_browser,
    )


_HIGHRES_JSON_KEYS = (
    "web_content_link",
    "original_url",
    "orig_url",
    "full_url",
    "large_url",
    "raw_url",
    "download_url",
)
_PREVIEW_JSON_KEYS = ("thumbnail_link", "preview_url", "thumb_url", "poster_url")
_MEDIA_EXT_IMG_RE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif|bmp)(?:$|[?#])", re.IGNORECASE)
_MEDIA_EXT_VID_RE = re.compile(r"\.(?:mp4|webm|m3u8|mov|m4v|mkv)(?:$|[?#])", re.IGNORECASE)
_IGNORE_JSON_URL_RE = re.compile(r"(?:sentry\.io|/_i18n/|messages\.json|manifest\.json|/activity/invite|/stat/rt/|analytics|gtag)", re.IGNORECASE)


def _sniff_media_from_json_obj(
    obj: Any,
    photo_map: dict[str, dict[str, Any]],
    videos: list[str],
    seen_videos: set[str],
) -> None:
    """Recursively inspect JSON API responses for high-res image & video links (PikPak, galleries, SPAs)."""
    if isinstance(obj, list):
        for item in obj:
            _sniff_media_from_json_obj(item, photo_map, videos, seen_videos)
        return
    if not isinstance(obj, dict):
        return

    mime = str(obj.get("mime_type") or obj.get("mimeType") or "").lower()
    raw_id = str(obj.get("id") or obj.get("file_id") or obj.get("hash") or "").strip()

    # Check direct video link
    for k in ("web_content_link", "video_url", "stream_url", "download_url", "url", "src"):
        val = obj.get(k)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            if (mime.startswith("video/") or _MEDIA_EXT_VID_RE.search(val)) and val not in seen_videos:
                seen_videos.add(val)
                videos.append(val)

    # PikPak / drive `medias` array inside file item: prefer highest non-icon media URL
    medias = obj.get("medias")
    media_link = ""
    if isinstance(medias, list):
        for med in medias:
            if not isinstance(med, dict):
                continue
            lnk = med.get("link")
            cand = str((lnk.get("url") if isinstance(lnk, dict) else med.get("url")) or "").strip()
            if cand.startswith(("http://", "https://")):
                if mime.startswith("video/") or _MEDIA_EXT_VID_RE.search(cand):
                    if cand not in seen_videos:
                        seen_videos.add(cand)
                        videos.append(cand)
                elif not media_link:
                    media_link = cand

    high_u = ""
    for k in _HIGHRES_JSON_KEYS:
        val = obj.get(k)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            if not mime.startswith("video/") and not _MEDIA_EXT_VID_RE.search(val):
                high_u = val
                break

    prev_u = ""
    for k in _PREVIEW_JSON_KEYS:
        val = obj.get(k)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            prev_u = val
            break

    # Also inspect `url` / `src` on explicit image items
    if not high_u and (mime.startswith("image/") or any(isinstance(obj.get(k), str) and _MEDIA_EXT_IMG_RE.search(obj.get(k) or "") for k in ("url", "src", "image_url"))):
        for k in ("image_url", "url", "src"):
            val = obj.get(k)
            if isinstance(val, str) and val.startswith(("http://", "https://")) and not _MEDIA_EXT_VID_RE.search(val):
                high_u = val
                break

    best_u = high_u or media_link or prev_u
    if best_u and (mime.startswith("image/") or _MEDIA_EXT_IMG_RE.search(best_u) or high_u or prev_u or media_link):
        if not mime.startswith("video/") and not _MEDIA_EXT_VID_RE.search(best_u):
            upgraded = upgrade_highres_image_url(best_u)
            fallback = prev_u or best_u
            key = f"id:{raw_id}" if raw_id else f"name:{Path(urlparse(upgraded).path).name.lower() or upgraded}"
            prio = 3 if high_u else (2 if media_link else 1)
            prev_rec = photo_map.get(key)
            if prev_rec is None or prio > prev_rec["prio"]:
                photo_map[key] = {"url": upgraded, "fallback": fallback, "prio": prio}

    for k, v in obj.items():
        if k in ("medias",):
            continue
        if isinstance(v, (dict, list)):
            _sniff_media_from_json_obj(v, photo_map, videos, seen_videos)


_DEEP_HARVEST_STEP_JS = """
((stepIndex) => {
  const findScroller = () => {
    const winSc = document.scrollingElement || document.documentElement || document.body;
    let best = null;
    let bestScore = (winSc ? (winSc.scrollHeight - winSc.clientHeight) : 0);
    for (const el of document.querySelectorAll('div,section,main,ul')) {
      const st = getComputedStyle(el);
      const ov = (st.overflowY || '').toLowerCase();
      if (ov !== 'auto' && ov !== 'scroll' && ov !== 'overlay') continue;
      const diff = el.scrollHeight - el.clientHeight;
      if (diff <= 80) continue;
      const r = el.getBoundingClientRect();
      if (r.height < 220 || r.width < 260) continue;
      if (diff > bestScore * 0.65 && (best === null || el.scrollHeight > best.scrollHeight)) {
        best = el;
        bestScore = diff;
      }
    }
    return best || winSc;
  };

  const pickBestSrcset = (ss) => {
    let best = '';
    let bestSc = -1;
    for (const part of String(ss || '').split(',')) {
      const tok = part.trim().split(/\\s+/);
      if (!tok[0]) continue;
      let sc = 1;
      if (tok[1]) {
        const m = tok[1].match(/^(\\d+(?:\\.\\d+)?)(w|x)$/i);
        if (m) sc = parseFloat(m[1]) * (m[2].toLowerCase() === 'x' ? 1000 : 1);
      }
      if (sc > bestSc) { bestSc = sc; best = tok[0]; }
    }
    return best;
  };

  const photos = [];
  const videos = [];
  const skipRe = /(?:spacer|pixel|blank|1x1|favicon|emoji|smiley|avatar|logo-small|icon|lh3\\.googleusercontent\\.com\\/a\\/)/i;
  const imgExtRe = /\\.(?:jpe?g|png|webp|gif|avif|bmp)(?:$|[?#])/i;

  for (const img of document.querySelectorAll('img')) {
    const rect = img.getBoundingClientRect();
    const aParent = img.closest('a[href]');
    const aHref = aParent ? String(aParent.href || '').trim() : '';
    const isTiny = (rect.width > 0 && rect.width < 88 && rect.height > 0 && rect.height < 88);
    const isHidden = (rect.width === 0 && rect.height === 0) || img.offsetParent === null;
    const clsMix = String(img.className || '') + ' ' + String(img.parentElement?.className || '');
    const isAvatar = /(?:avatar|profile-pic|user-icon)/i.test(clsMix);
    if (isAvatar || ((isTiny || isHidden) && !(aHref && imgExtRe.test(aHref)))) continue;

    let raw = '';
    for (const attr of ['data-full-url','data-full-src','data-orig-file','data-large-file','data-original','data-hires']) {
      const v = img.getAttribute(attr);
      if (v && !v.startsWith('data:')) { raw = v; break; }
    }
    if (!raw && aHref && imgExtRe.test(aHref)) raw = aHref;
    if (!raw && img.parentElement && img.parentElement.tagName === 'PICTURE') {
      for (const sTag of img.parentElement.querySelectorAll('source')) {
        const cand = pickBestSrcset(sTag.getAttribute('data-srcset') || sTag.getAttribute('srcset'));
        if (cand && !cand.startsWith('data:')) { raw = cand; break; }
      }
    }
    if (!raw) {
      const ss = img.getAttribute('data-srcset') || img.getAttribute('srcset');
      if (ss) raw = pickBestSrcset(ss);
    }
    if (!raw) {
      for (const attr of ['data-lazy-src','data-src','data-actualsrc']) {
        const v = img.getAttribute(attr);
        if (v && !v.startsWith('data:')) { raw = v; break; }
      }
    }
    const fallbackSrc = String(img.currentSrc || img.src || '').trim();
    const finalUrl = raw ? new URL(raw, location.href).href : fallbackSrc;
    if (!finalUrl || !finalUrl.startsWith('http') || skipRe.test(finalUrl)) continue;
    const detailHref = (aHref && aHref.startsWith('http') && !imgExtRe.test(aHref) && !aHref.startsWith('javascript:')) ? aHref : '';
    photos.push({ url: finalUrl, fallback: fallbackSrc || finalUrl, detail_url: detailHref });
  }

  for (const vid of document.querySelectorAll('video')) {
    const s = vid.currentSrc || vid.src || (vid.querySelector('source') ? vid.querySelector('source').src : '');
    if (s && s.startsWith('http')) videos.push(s);
  }

  const sc = findScroller();
  const isWin = (sc === document.scrollingElement || sc === document.documentElement || sc === document.body);
  const beforeTop = isWin ? window.scrollY : sc.scrollTop;
  const maxTop = Math.max(0, sc.scrollHeight - sc.clientHeight);
  const viewH = Math.max(350, sc.clientHeight || window.innerHeight || 800);
  const nextTop = Math.min(maxTop, beforeTop + Math.round(viewH * 0.85));

  if (stepIndex > 0) {
    if (isWin) window.scrollTo(0, nextTop);
    else sc.scrollTop = nextTop;
    if (beforeTop >= maxTop - 16) {
      for (const btn of document.querySelectorAll('button,a')) {
        const t = (btn.innerText || '').trim().toLowerCase();
        if (/^(?:xem thêm|tải thêm|load more|show more|more)$/i.test(t) && btn.offsetParent !== null) {
          try { btn.click(); } catch {}
          break;
        }
      }
    }
  }
  const afterTop = isWin ? window.scrollY : sc.scrollTop;
  return {
    photos,
    videos,
    beforeTop: Math.round(beforeTop),
    afterTop: Math.round(afterTop),
    maxTop: Math.round(maxTop),
    atBottom: afterTop >= maxTop - 8,
  };
})
"""


_PIKPAK_EXTRACT_JS = """
(async (maxImages) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  for (let w = 0; w < 3; w++) {
    if (document.getElementById('__NUXT_DATA__')) break;
    await sleep(200);
  }
  const photos = [];
  const videos = [];
  const seenIds = new Set();
  let parentId = '';
  let nextPage = '';
  let passCodeToken = '';

  const pushFile = (f) => {
    if (!f || typeof f !== 'object') return;
    const fid = String(f.id || '').trim();
    if (!fid || seenIds.has(fid)) return;
    const mime = String(f.mime_type || '').toLowerCase();
    const thumb = String(f.thumbnail_link || '').trim();
    if (mime.startsWith('image/')) {
      seenIds.add(fid);
      photos.push({
        id: fid,
        name: String(f.name || '').trim(),
        size: String(f.size || '').trim(),
        mime_type: mime,
        thumb,
      });
    } else if (mime.startsWith('video/')) {
      seenIds.add(fid);
      videos.push({
        id: fid,
        name: String(f.name || '').trim(),
        size: String(f.size || '').trim(),
        mime_type: mime,
        thumb,
      });
    }
  };

  const nuxtEl = document.getElementById('__NUXT_DATA__');
  if (nuxtEl) {
    try {
      const arr = JSON.parse(nuxtEl.textContent || '[]');
      const memo = new Map();
      const rev = (idx, depth = 0) => {
        if (depth > 12 || typeof idx !== 'number' || idx < 0 || idx >= arr.length) return idx;
        if (memo.has(idx)) return memo.get(idx);
        const v = arr[idx];
        if (Array.isArray(v)) {
          if (v.length === 2 && typeof v[0] === 'string' && ['Reactive', 'ShallowReactive', 'Ref', 'ShallowRef', 'Set', 'Map'].includes(v[0])) {
            return rev(v[1], depth + 1);
          }
          const out = [];
          memo.set(idx, out);
          for (const x of v) out.push(rev(x, depth + 1));
          return out;
        }
        if (v && typeof v === 'object') {
          const out = {};
          memo.set(idx, out);
          for (const [k, x] of Object.entries(v)) out[k] = rev(x, depth + 1);
          return out;
        }
        return v;
      };

      for (let i = 0; i < arr.length; i++) {
        const it = arr[i];
        if (it && typeof it === 'object' && !Array.isArray(it) && 'files' in it && ('share_status' in it || 'next_page_token' in it)) {
          const obj = rev(i, 0);
          if (Array.isArray(obj.files) && obj.files.length) {
            const hasMedia = obj.files.some((f) => f && typeof f === 'object' && /^(image|video)\\//.test(String(f.mime_type || '').toLowerCase()));
            if (hasMedia) {
              for (const f of obj.files) pushFile(f);
              if (!parentId) parentId = String(obj.files[0]?.parent_id || '').trim();
              if (!nextPage && obj.next_page_token) nextPage = String(obj.next_page_token || '').trim();
              if (!passCodeToken && obj.pass_code_token) passCodeToken = String(obj.pass_code_token || '').trim();
            }
          }
        }
      }
    } catch {}
  }

  const hdrs = {};
  try {
    const credKey = Object.keys(localStorage).find((k) => k.startsWith('credentials_'));
    const capKey = Object.keys(localStorage).find((k) => k.startsWith('captcha_'));
    const cred = credKey ? JSON.parse(localStorage.getItem(credKey) || '{}') : {};
    const cap = capKey ? JSON.parse(localStorage.getItem(capKey) || '{}') : {};
    const devId = (localStorage.getItem('deviceid') || '').replace(/^"|"$/g, '');
    if (cred.access_token) hdrs['Authorization'] = `${cred.token_type || 'Bearer'} ${cred.access_token}`;
    if (cap.captcha_token) hdrs['x-captcha-token'] = String(cap.captcha_token);
    if (devId) hdrs['x-device-id'] = devId;
  } catch {}

  const parts = location.pathname.split('/').filter(Boolean);
  const shareId = parts[1] || '';
  if (!parentId && parts.length > 2) parentId = parts[parts.length - 1] || '';

  if (parentId && shareId && (nextPage || (photos.length + videos.length === 0))) {
    let pageToken = nextPage;
    for (let pg = 0; pg < 15 && (photos.length + videos.length) < maxImages; pg++) {
      let apiUrl = `https://api-drive.mypikpak.com/drive/v1/share/detail?limit=100&thumbnail_size=SIZE_LARGE&order=6&share_id=${encodeURIComponent(shareId)}&parent_id=${encodeURIComponent(parentId)}&pass_code_token=${encodeURIComponent(passCodeToken || '')}`;
      if (pageToken) apiUrl += `&page_token=${encodeURIComponent(pageToken)}`;
      try {
        const resp = await fetch(apiUrl, { headers: hdrs });
        if (!resp.ok) break;
        const j = await resp.json();
        const files = Array.isArray(j.files) ? j.files : [];
        if (!passCodeToken && j.pass_code_token) passCodeToken = String(j.pass_code_token || '').trim();
        for (const f of files) pushFile(f);
        pageToken = String(j.next_page_token || '').trim();
        if (!pageToken || !files.length) break;
      } catch {
        break;
      }
    }
  }

  return {
    share_id: shareId,
    parent_id: parentId,
    pass_code_token: passCodeToken,
    logged_in: Boolean(hdrs.Authorization),
    headers: hdrs,
    photos: photos.slice(0, maxImages),
    videos,
  };
})
"""


async def _drill_down_detail_pages(
    detail_items: list[dict[str, str]],
    cookies_file: str,
) -> dict[str, str]:
    """Concurrently fetch thumbnail detail HTML pages to extract full-resolution image URLs."""
    if not detail_items:
        return {}
    from bs4 import BeautifulSoup
    import httpx
    from .article_extractor import _pick_img_url

    cookies = None
    cookie_list = load_mozilla_cookies_list(cookies_file)
    if cookie_list:
        jar = httpx.Cookies()
        for c in cookie_list:
            jar.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
        cookies = jar

    sem = asyncio.Semaphore(4)
    results: dict[str, str] = {}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
        )
    }

    async def _one(cli: httpx.AsyncClient, rec: dict[str, str]) -> None:
        d_url = rec["detail_url"]
        async with sem:
            try:
                r = await cli.get(d_url, timeout=12.0)
                if r.status_code >= 400 or "html" not in (r.headers.get("content-type") or "").lower():
                    return
                soup = BeautifulSoup(r.text, "html.parser")
                cand = ""
                og = soup.find("meta", attrs={"property": "og:image"}) or soup.find("meta", attrs={"name": "twitter:image"})
                if og and og.get("content"):
                    cand = upgrade_highres_image_url(str(og["content"]).strip())
                else:
                    for img in soup.find_all("img"):
                        u = _pick_img_url(img, str(r.url))
                        if u:
                            cand = u
                            break
                if cand and cand.startswith(("http://", "https://")):
                    results[d_url] = cand
            except Exception:
                return

    async with httpx.AsyncClient(follow_redirects=True, headers=headers, cookies=cookies) as cli:
        await asyncio.gather(*(_one(cli, it) for it in detail_items[:60]))
    return results


async def deep_scan_page(
    url: str,
    *,
    cookies_file: str = "",
    viewport_width: int = 1280,
    max_images: int = 600,
    drill_down: bool = False,
    use_auth_profile: bool = False,
    auth_browser: str = "auto",
) -> dict[str, Any]:
    """Run Tier 2-3 Hybrid Deep Scan in Headless Chrome/Edge (auto-scroll, JSON sniffer, persistent auth profile, optional drill-down)."""
    import urllib.request
    import websockets

    event_sink: list[dict[str, Any]] = []
    session_cookies: list[dict[str, Any]] = []

    async with _acquire_browser_profile_dir(use_auth_profile, "omnihub_deep_", auth_browser) as (user_data_dir, _scratch_dir, browser_exe):
        proc: subprocess.Popen[bytes] | None = None
        try:
            cmd = [
                browser_exe,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--hide-scrollbars",
                "--mute-audio",
                "--remote-debugging-port=0",
                f"--user-data-dir={user_data_dir}",
                f"--window-size={viewport_width},900",
                "about:blank",
            ]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=SUBPROCESS_FLAGS,
            )
            assign_pid_to_job(proc.pid)

            browser_ws = ""
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline and not browser_ws:
                if proc.poll() is not None:
                    raise RuntimeError(f"Headless browser thoát sớm với mã {proc.returncode}.")
                browser_ws = _read_devtools_ws_from_profile(user_data_dir)
                if browser_ws:
                    break
                await asyncio.sleep(0.12)
            if not browser_ws:
                raise RuntimeError("Không kết nối được DevTools của Edge/Chrome headless.")

            port_m = re.search(r"127\.0\.0\.1:(\d+)", browser_ws)
            assert port_m is not None
            debug_port = port_m.group(1)

            def _get_page_ws() -> str:
                with urllib.request.urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=3.0) as resp:
                    items = json.loads(resp.read().decode("utf-8"))
                    for it in items:
                        if it.get("type") == "page" and it.get("webSocketDebuggerUrl"):
                            return str(it["webSocketDebuggerUrl"])
                return ""

            page_ws_url = await asyncio.to_thread(_get_page_ws)
            if not page_ws_url:
                raise RuntimeError("Không tìm thấy page target để quét sâu.")

            photo_map: dict[str, dict[str, Any]] = {}
            dom_photos: list[dict[str, str]] = []
            seen_dom_urls: set[str] = set()
            videos: list[str] = []
            seen_videos: set[str] = set()
            inspected_req_ids: set[str] = set()
            fetched_json_bodies = 0
            target_host = (urlparse(url).hostname or "").lower()

            async with websockets.connect(page_ws_url, max_size=64 * 1024 * 1024) as ws:
                mid = [0]
                await _cdp_call(ws, mid, "Page.enable", event_sink=event_sink)
                await _cdp_call(ws, mid, "Runtime.enable", event_sink=event_sink)
                await _cdp_call(ws, mid, "Network.enable", event_sink=event_sink)

                if cookies_file:
                    for ck in load_mozilla_cookies_list(cookies_file):
                        dom = ck["domain"].lstrip(".").lower()
                        if not dom or target_host == dom or target_host.endswith("." + dom):
                            try:
                                await _cdp_call(ws, mid, "Network.setCookie", ck, timeout=3.0, event_sink=event_sink)
                            except Exception:
                                pass

                await _cdp_call(
                    ws,
                    mid,
                    "Emulation.setDeviceMetricsOverride",
                    {"width": viewport_width, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                    event_sink=event_sink,
                )
                await _cdp_call(ws, mid, "Page.navigate", {"url": url}, timeout=30.0, event_sink=event_sink)
                await _drain_cdp_events(ws, event_sink, 1.3)

                async def _process_network_events() -> None:
                    nonlocal fetched_json_bodies
                    while event_sink:
                        ev = event_sink.pop(0)
                        if ev.get("method") != "Network.responseReceived":
                            continue
                        params = ev.get("params") or {}
                        resp = params.get("response") or {}
                        resp_url = str(resp.get("url") or "")
                        mime = str(resp.get("mimeType") or "").lower()
                        req_id = str(params.get("requestId") or "")
                        if "json" not in mime or not req_id or req_id in inspected_req_ids or fetched_json_bodies >= 80:
                            continue
                        if _IGNORE_JSON_URL_RE.search(resp_url):
                            continue
                        inspected_req_ids.add(req_id)
                        fetched_json_bodies += 1
                        try:
                            body_res = await _cdp_call(
                                ws,
                                mid,
                                "Network.getResponseBody",
                                {"requestId": req_id},
                                timeout=5.0,
                                event_sink=event_sink,
                            )
                            txt = str(body_res.get("body") or "")
                            if body_res.get("base64Encoded"):
                                txt = base64.b64decode(txt).decode("utf-8", errors="ignore")
                            if txt.strip():
                                _sniff_media_from_json_obj(json.loads(txt), photo_map, videos, seen_videos)
                        except Exception:
                            pass

                await _process_network_events()

                pikpak_ctx: dict[str, Any] = {}
                pikpak_photos: list[dict[str, str]] = []
                is_pikpak_share = target_host.endswith(("mypikpak.com", "pikpak.me")) and "/s/" in urlparse(url).path
                if is_pikpak_share:
                    try:
                        pp_eval = await _cdp_call(
                            ws,
                            mid,
                            "Runtime.evaluate",
                            {"expression": f"({_PIKPAK_EXTRACT_JS})({int(max_images)})", "awaitPromise": True, "returnByValue": True},
                            timeout=25.0,
                            event_sink=event_sink,
                        )
                        pp_val = dict((pp_eval.get("result") or {}).get("value") or {})
                        for ph in pp_val.get("photos") or []:
                            th = str(ph.get("thumb") or "").strip()
                            if not th:
                                continue
                            pikpak_photos.append(
                                {
                                    "url": th,
                                    "fallback": th,
                                    "thumb": th,
                                    "name": str(ph.get("name") or "").strip(),
                                    "size": str(ph.get("size") or "").strip(),
                                    "file_id": str(ph.get("id") or "").strip(),
                                    "mime_type": str(ph.get("mime_type") or "").strip(),
                                }
                            )
                        if pikpak_photos or pp_val.get("videos"):
                            pikpak_ctx = {
                                "provider": "pikpak",
                                "share_id": str(pp_val.get("share_id") or "").strip(),
                                "pass_code_token": str(pp_val.get("pass_code_token") or "").strip(),
                                "headers": dict(pp_val.get("headers") or {}),
                                "logged_in": bool(pp_val.get("logged_in")),
                            }
                    except Exception:
                        pikpak_ctx = {}
                        pikpak_photos = []

                stale_rounds = 0
                if not pikpak_photos:
                    for step in range(45):
                        prev_total = len(dom_photos) + len(photo_map)
                        ev_res = await _cdp_call(
                            ws,
                            mid,
                            "Runtime.evaluate",
                            {"expression": f"({_DEEP_HARVEST_STEP_JS})({step})", "returnByValue": True},
                            timeout=15.0,
                            event_sink=event_sink,
                        )
                        step_val = dict((ev_res.get("result") or {}).get("value") or {})
                        for ph in step_val.get("photos") or []:
                            u = upgrade_highres_image_url(str(ph.get("url") or ""))
                            if u and u not in seen_dom_urls:
                                seen_dom_urls.add(u)
                                dom_photos.append(
                                    {
                                        "url": u,
                                        "fallback": str(ph.get("fallback") or u),
                                        "detail_url": str(ph.get("detail_url") or ""),
                                    }
                                )
                        for vu in step_val.get("videos") or []:
                            if vu and vu not in seen_videos:
                                seen_videos.add(vu)
                                videos.append(vu)

                        await _drain_cdp_events(ws, event_sink, 0.45)
                        await _process_network_events()

                        new_total = len(dom_photos) + len(photo_map)
                        if new_total >= max_images:
                            break
                        if new_total == prev_total and step > 0 and step_val.get("atBottom"):
                            stale_rounds += 1
                            if stale_rounds >= 3:
                                break
                        elif new_total > prev_total or not step_val.get("atBottom"):
                            stale_rounds = 0

                html_eval = await _cdp_call(
                    ws,
                    mid,
                    "Runtime.evaluate",
                    {"expression": "({html: document.documentElement.outerHTML || '', title: document.title || ''})", "returnByValue": True},
                    timeout=12.0,
                    event_sink=event_sink,
                )
                page_snap = dict((html_eval.get("result") or {}).get("value") or {})

                # Optional Tier 3 Lightbox probe when no detail HTML hrefs exist (non-PikPak)
                lightbox_photos: list[dict[str, str]] = []
                seen_lb: set[str] = set()
                detail_cands = [d for d in dom_photos if d.get("detail_url")]
                if not pikpak_photos and drill_down and not detail_cands and dom_photos:
                    lb_js = """
                    (async () => {
                      const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
                      const skipRe = /(?:avatar|logo|icon|favicon)/i;
                      const galleryImgs = Array.from(document.images).filter((im) => {
                        const s = im.currentSrc || im.src || '';
                        return im.offsetParent !== null && im.clientWidth >= 140 && im.clientHeight >= 100 && s.startsWith('http') && !skipRe.test(s);
                      });
                      if (!galleryImgs.length) return {before: [], large: []};
                      const firstImg = galleryImgs[0];
                      try { firstImg.scrollIntoView({block: 'center'}); } catch {}
                      await sleep(120);
                      const beforeList = Array.from(document.images).map((i) => i.currentSrc || i.src || '').filter((s) => s.startsWith('http'));
                      const before = new Set(beforeList);
                      (firstImg.closest('a,button,[role="button"],figure,div') || firstImg).click();
                      const large = [];
                      for (let r = 0; r < 3; r++) {
                        await sleep(450);
                        for (const im of document.images) {
                          const s = im.currentSrc || im.src || '';
                          if (s.startsWith('http') && !before.has(s) && (im.naturalWidth >= 450 || im.clientWidth >= 320)) {
                            if (!large.includes(s)) large.push(s);
                          }
                        }
                        if (large.length) break;
                      }
                      return {before: beforeList, large};
                    })()
                    """
                    try:
                        lb_res = await _cdp_call(
                            ws,
                            mid,
                            "Runtime.evaluate",
                            {"expression": lb_js, "awaitPromise": True, "returnByValue": True},
                            timeout=10.0,
                            event_sink=event_sink,
                        )
                        await _drain_cdp_events(ws, event_sink, 0.2)
                        await _process_network_events()
                        lb_val = dict((lb_res.get("result") or {}).get("value") or {})
                        before_set = set(lb_val.get("before") or [])
                        first_large = list(lb_val.get("large") or [])
                        if first_large:
                            for lu in first_large:
                                up = upgrade_highres_image_url(lu)
                                if up not in seen_lb:
                                    seen_lb.add(up)
                                    lightbox_photos.append({"url": up, "fallback": lu})
                            stale_lb = 0
                            for _ in range(min(39, max(0, max_images - 1))):
                                await _cdp_call(
                                    ws,
                                    mid,
                                    "Input.dispatchKeyEvent",
                                    {"type": "keyDown", "key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
                                    timeout=3.0,
                                    event_sink=event_sink,
                                )
                                await _cdp_call(
                                    ws,
                                    mid,
                                    "Input.dispatchKeyEvent",
                                    {"type": "keyUp", "key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
                                    timeout=3.0,
                                    event_sink=event_sink,
                                )
                                await asyncio.sleep(0.42)
                                await _drain_cdp_events(ws, event_sink, 0.15)
                                await _process_network_events()
                                cur_res = await _cdp_call(
                                    ws,
                                    mid,
                                    "Runtime.evaluate",
                                    {
                                        "expression": "Array.from(document.images).filter((i)=>i.naturalWidth>=450||i.clientWidth>=320).map((i)=>i.currentSrc||i.src).filter((s)=>s&&s.startsWith('http'))",
                                        "returnByValue": True,
                                    },
                                    timeout=4.0,
                                    event_sink=event_sink,
                                )
                                added_here = 0
                                for lu in (cur_res.get("result") or {}).get("value") or []:
                                    if lu in before_set:
                                        continue
                                    up = upgrade_highres_image_url(lu)
                                    if up not in seen_lb:
                                        seen_lb.add(up)
                                        lightbox_photos.append({"url": up, "fallback": lu})
                                        added_here += 1
                                if added_here == 0:
                                    stale_lb += 1
                                    if stale_lb >= 2:
                                        break
                                else:
                                    stale_lb = 0
                    except Exception:
                        pass

                # Harvest session cookies cleanly for downstream Lightbox proxy & parallel image download
                try:
                    ck_res = await _cdp_call(ws, mid, "Network.getCookies", {"urls": [url]}, timeout=4.0, event_sink=event_sink)
                    raw_cks = list(ck_res.get("cookies") or [])
                    if not raw_cks:
                        all_ck_res = await _cdp_call(ws, mid, "Network.getAllCookies", {}, timeout=4.0, event_sink=event_sink)
                        raw_cks = list(all_ck_res.get("cookies") or [])
                    for ck in raw_cks[:120]:
                        name = str(ck.get("name") or "").strip()
                        val = str(ck.get("value") or "")
                        dom = str(ck.get("domain") or "").strip()
                        if name:
                            session_cookies.append(
                                {
                                    "name": name,
                                    "value": val,
                                    "domain": dom,
                                    "path": str(ck.get("path") or "/"),
                                }
                            )
                except Exception:
                    pass

            # Tier 3 detail HTML resolution outside browser session
            if drill_down and detail_cands:
                upgraded_map = await _drill_down_detail_pages(detail_cands, cookies_file)
                for item in dom_photos:
                    du = item.get("detail_url") or ""
                    if du and du in upgraded_map:
                        item["fallback"] = item["url"]
                        item["url"] = upgraded_map[du]

            # Merge results prioritizing PikPak file-id list / Lightbox / Network JSON over outer low-res thumbnails
            final_photos: list[dict[str, str]] = []
            seen_final: set[str] = set()
            superseded: set[str] = set()

            if pikpak_photos:
                final_photos = list(pikpak_photos)
            else:
                for rec in lightbox_photos:
                    u = rec["url"]
                    if u not in seen_final:
                        seen_final.add(u)
                        final_photos.append({"url": u, "fallback": rec.get("fallback") or u})

                only_lowres_pmap = all(int(r.get("prio", 1)) <= 1 for r in photo_map.values())
                skip_outer_thumbs = bool(lightbox_photos) and (len(lightbox_photos) >= len(dom_photos) or only_lowres_pmap)

                if not skip_outer_thumbs:
                    for rec in photo_map.values():
                        u = rec["url"]
                        fb = str(rec.get("fallback") or "")
                        if fb:
                            superseded.add(fb)
                            superseded.add(upgrade_highres_image_url(fb))
                        if u not in seen_final:
                            seen_final.add(u)
                            final_photos.append({"url": u, "fallback": fb or u})
                    for rec in dom_photos:
                        u = rec["url"]
                        fb = str(rec.get("fallback") or u)
                        if u in seen_final or u in superseded or fb in superseded:
                            continue
                        seen_final.add(u)
                        final_photos.append({"url": u, "fallback": fb})

            return {
                "html": str(page_snap.get("html") or ""),
                "title": str(page_snap.get("title") or ""),
                "photos": final_photos[:max_images],
                "videos": videos,
                "session_cookies": session_cookies,
                "pikpak_ctx": pikpak_ctx,
                "deep_scanned": True,
            }
        finally:
            await asyncio.to_thread(_kill_proc_tree, proc)


def slice_png_smart(png_bytes: bytes, *, target_height: int = 1650) -> list[bytes]:
    """Slice a long PNG into readable pages at clean horizontal whitespace bands (no split text)."""
    from PIL import Image

    with Image.open(BytesIO(png_bytes)) as src:
        img = src.convert("RGB")
        w, h = img.size
        target_h = max(600, int(target_height or 1650))
        if h <= int(target_h * 1.15):
            buf = BytesIO()
            img.save(buf, format="PNG", optimize=True)
            return [buf.getvalue()]

        gray = img.convert("L")
        sample_step = max(1, w // 240)
        # Fast row energy: lower diff between pixels and row median/border color means cleaner whitespace band
        raw_gray = gray.tobytes()

        def _row_spread(y: int) -> float:
            row_off = y * w
            vals = [raw_gray[row_off + x] for x in range(0, w, sample_step)]
            lo = min(vals)
            hi = max(vals)
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            # Small spread + uniform tone (prefers solid background gaps over text/image rows)
            return var + (hi - lo) * 0.25

        cuts: list[int] = [0]
        cur_y = 0
        while cur_y + int(target_h * 1.15) < h:
            nominal = cur_y + target_h
            search_lo = max(cur_y + 320, nominal - 240)
            search_hi = min(h - 120, nominal + 160)
            if search_lo >= search_hi:
                cuts.append(nominal)
                cur_y = nominal
                continue
            best_y = nominal
            best_score = float("inf")
            for ry in range(search_lo, search_hi + 1, 2):
                # Slight preference for bands closer to nominal height when scores tie
                sc = _row_spread(ry) + abs(ry - nominal) * 0.002
                if sc < best_score:
                    best_score = sc
                    best_y = ry
                    if sc < 0.05:
                        break
            cuts.append(best_y)
            cur_y = best_y
        cuts.append(h)

        pages: list[bytes] = []
        for idx in range(len(cuts) - 1):
            y0, y1 = cuts[idx], cuts[idx + 1]
            if y1 - y0 < 40:
                continue
            crop = img.crop((0, y0, w, y1))
            out_buf = BytesIO()
            crop.save(out_buf, format="PNG", optimize=True)
            pages.append(out_buf.getvalue())
        return pages or [png_bytes]
