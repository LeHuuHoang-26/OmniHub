/** Shared DOM helpers, state, IPC bridges, and formatting utilities for OmniHub Shell. */

export const $ = (sel) => document.querySelector(sel);
export const $$ = (sel) => Array.from(document.querySelectorAll(sel));

export const hubState = {
  activeTab: "lumiscan",
  theme: "light",
  loadedIframes: { lumiscan: false, telegram: false },
  statusTimer: null,
  clockTimer: null,
  fbPreviews: [],
  fbPreviewReqId: 0,
  fbLightbox: { slides: [], index: 0, hd: false, zoomed: false },
  lastGpu: null,
  sysConfigHydrated: false,
  lastFbTasksSig: "",
  lastCompJobsSig: "",
  bots: [],
  selectedBotLogId: "",
  botViewMode: "view",
  botExpanded: false,
  botOverlayCfg: { bg_mode: "mini", hotkey: "alt+m" },
  botQueueCountById: {},
  lastBotsSig: "",
  busyBotIds: new Set(),
  botSubmitting: false,
  extensions: [],
  selectedExtId: "",
  lastExtSig: "",
  extSubmitting: false,
  lastCompStatus: null,
  customRunningCount: 0,
  extCustomBusy: false,
  hydratedCustomExtId: "",
};

export function nativeApi() {
  return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
}

export function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export function toast(msg, type = "info") {
  const box = $("#hubToast");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `hub-toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

export async function reqJson(url, opts = {}) {
  const resp = await fetch(url, opts);
  const txt = await resp.text();
  let data = {};
  try {
    data = txt ? JSON.parse(txt) : {};
  } catch (_e) {
    data = { detail: txt };
  }
  if (!resp.ok) {
    throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
  }
  return data;
}

export async function copyText(text, okMsg = "Đã sao chép vào clipboard.") {
  const clean = String(text || "");
  if (!clean) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(clean);
    } else {
      const ta = document.createElement("textarea");
      ta.value = clean;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    toast(okMsg, "ok");
  } catch (_err) {
    toast("Không thể sao chép tự động, hãy bôi đen và nhấn Ctrl+C.", "info");
  }
}

export function formatBytesCompact(bytes) {
  const b = Number(bytes) || 0;
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatUptime(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}p ${s % 60}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}p`;
}

export function revealNativePickers() {
  const nat = nativeApi();
  const botGrid = $("#botLaunchGrid");
  if (botGrid) botGrid.classList.toggle("no-picker", !(nat && nat.pick_files));
  const extGrid = $("#extAddGrid");
  if (extGrid) extGrid.classList.toggle("no-picker", !(nat && (nat.pick_folder || nat.pick_files)));
  const customGrid = $("#extCustomGrid");
  if (customGrid) customGrid.classList.toggle("no-picker", !(nat && nat.pick_files));
  if (!nat) return;
  if (nat.pick_folder) {
    $("#fbPickDirBtn")?.classList.remove("hidden");
    $("#lnkPickDirBtn")?.classList.remove("hidden");
    $("#compPickDirBtn")?.classList.remove("hidden");
    $("#extPickFolderBtn")?.classList.remove("hidden");
  }
  if (nat.pick_files) {
    $("#fbPickCookiesBtn")?.classList.remove("hidden");
    $("#lnkPickCookiesBtn")?.classList.remove("hidden");
    $("#botPickFileBtn")?.classList.remove("hidden");
    $("#extPickFileBtn")?.classList.remove("hidden");
    $("#extPickCustomScriptBtn")?.classList.remove("hidden");
  }
}
