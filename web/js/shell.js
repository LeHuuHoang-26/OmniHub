/** Lightweight startup coordinator for OmniHub Shell (rail, clock, status bar, lazy tab loader). */

import { $, $$, hubState as state, reqJson, revealNativePickers, toast } from "./core.js";

const tabModules = {};
const tabPromises = {};

const ICON_SUN =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
const ICON_MOON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

function syncIframeTheme(iframeEl, theme) {
  if (!iframeEl) return;
  try {
    const doc = iframeEl.contentDocument;
    if (doc && doc.documentElement) {
      doc.documentElement.setAttribute("data-theme", theme);
    }
    iframeEl.contentWindow?.postMessage({ type: "omnihub-theme", theme }, "*");
  } catch (_e) {}
}

async function applyHubTheme(theme, persist = false) {
  const clean = theme === "dark" ? "dark" : "light";
  state.theme = clean;
  try {
    localStorage.setItem("omnihub_theme", clean);
  } catch (_e) {}
  document.documentElement.setAttribute("data-theme", clean);
  const icon = $("#railThemeIcon");
  const btn = $("#railThemeBtn");
  const hint =
    clean === "dark"
      ? "Chế độ đêm (bấm để chuyển sang ngày)"
      : "Chế độ ngày (bấm để chuyển sang đêm)";
  if (icon) icon.innerHTML = clean === "dark" ? ICON_MOON : ICON_SUN;
  if (btn) {
    btn.title = hint;
    btn.setAttribute("aria-label", hint);
  }

  syncIframeTheme($("#frameLumiscan"), clean);
  syncIframeTheme($("#frameTelegram"), clean);
  $$(".bot-view-frame").forEach((fr) => syncIframeTheme(fr, clean));

  if (persist) {
    try {
      await reqJson("/api/lumiscan/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ theme: clean }),
      });
    } catch (_e) {}
  }
}

function updateStatusBar(t) {
  const dRam = t?.daemon?.ram_mb ?? 0;
  const uRam = t?.ui?.ram_mb ?? 0;
  $("#sbDaemonRam").textContent = `${Math.round((dRam + uRam) * 10) / 10} MB`;

  const compOn = Boolean(t?.companion?.running);
  $("#sbCompDot").className = `dot ${compOn ? "dot-ok" : ""}`;
  $("#sbCompText").textContent = compOn ? "Bật" : "Tắt";

  const ocrOn = Boolean(t?.ocr?.running);
  $("#sbOcrDot").className = `dot ${ocrOn ? "dot-run" : ""}`;
  $("#sbOcrText").textContent = ocrOn ? `${t.ocr.ram_mb} MB` : "Ngủ";

  const aiOn = Boolean(t?.ai?.running);
  $("#sbAiDot").className = `dot ${aiOn ? "dot-run" : ""}`;
  $("#sbAiText").textContent = aiOn ? `${t.ai.ram_mb} MB` : "Ngủ";

  const tgOn = Boolean(t?.telegram?.connected);
  $("#sbTgDot").className = `dot ${tgOn ? "dot-ok" : ""}`;
  $("#sbTgText").textContent = tgOn ? "Đã nối" : "Ngắt";

  const botRun = Number(t?.bots?.running ?? 0);
  $("#sbBotDot").className = `dot ${botRun > 0 ? "dot-ok" : ""}`;
  $("#sbBotText").textContent = botRun > 0 ? `${botRun} chạy` : "0";
}

async function refreshTelemetry(includeGpu = false, forceConfig = false) {
  try {
    const t = await reqJson(`/api/hub/status?gpu=${includeGpu ? "1" : "0"}`);
    updateStatusBar(t);
    if (state.activeTab === "system" && tabModules.system) {
      tabModules.system.render(t, forceConfig);
    }
    return t;
  } catch (_e) {
    return null;
  }
}

async function handleReleaseRam() {
  try {
    const res = await reqJson("/api/hub/release-ram", { method: "POST" });
    toast(`Đã giải phóng RAM (${res.before_daemon_mb} → ${res.after_daemon_mb} MB).`, "ok");
    refreshTelemetry(false);
  } catch (err) {
    toast(`Lỗi giải phóng RAM: ${err.message}`, "err");
  }
}

const tabCtx = {
  refreshTelemetry,
  handleReleaseRam,
};

async function ensureTabModule(tab) {
  if (tabModules[tab]) return tabModules[tab];
  if (tabPromises[tab]) return tabPromises[tab];
  const loaders = {
    lnkscan: () => import("./lnkscan.js?v=15").then((m) => m.initLnkScan(tabCtx)),
    extension: () => import("./extension.js?v=2").then((m) => m.initExtension(tabCtx)),
    bot: () => import("./bot.js?v=5").then((m) => m.initBot(tabCtx)),
    system: () => import("./system.js").then((m) => m.initSystem(tabCtx)),
  };
  const loader = loaders[tab];
  if (!loader) return null;
  tabPromises[tab] = loader()
    .then((mod) => {
      tabModules[tab] = mod;
      revealNativePickers();
      return mod;
    })
    .finally(() => {
      delete tabPromises[tab];
    });
  return tabPromises[tab];
}

function switchTab(tab) {
  if (tab === "facebook") tab = "lnkscan";
  const valid = ["lumiscan", "telegram", "lnkscan", "extension", "bot", "system"];
  if (!valid.includes(tab)) tab = "lumiscan";
  const prevTab = state.activeTab;

  if (prevTab === "telegram" && tab !== "telegram") {
    try {
      $("#frameTelegram")?.contentWindow?.postMessage({ type: "omnihub-tab-hidden" }, "*");
    } catch (_e) {}
  }
  if (prevTab !== tab && tabModules[prevTab]?.onLeave) {
    tabModules[prevTab].onLeave();
  }
  state.activeTab = tab;

  const shell = $("#hubShell");
  if (shell) shell.setAttribute("data-active-tab", tab);

  $$(".rail-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".hub-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tab}`));

  if (tab === "lumiscan" && !state.loadedIframes.lumiscan) {
    const fr = $("#frameLumiscan");
    fr.src = fr.dataset.src;
    state.loadedIframes.lumiscan = true;
  }
  if (tab === "telegram" && !state.loadedIframes.telegram) {
    const fr = $("#frameTelegram");
    const raw = fr.dataset.src || "/modules/telegram/";
    let tgUrl = raw;
    try {
      const u = new URL(raw, window.location.origin);
      if (u.hostname === "127.0.0.1" || u.hostname === "localhost") {
        u.hostname = "127.0.0.2";
      }
      u.searchParams.set("theme", state.theme || "light");
      tgUrl = u.toString();
    } catch (_e) {}
    fr.src = tgUrl;
    state.loadedIframes.telegram = true;
  }

  if (tabModules[tab]) {
    tabModules[tab].onEnter?.();
  } else if (tab === "lnkscan" || tab === "extension" || tab === "bot" || tab === "system") {
    ensureTabModule(tab).then((mod) => {
      if (state.activeTab === tab) mod?.onEnter?.();
    });
  }
}

function bindShellEvents() {
  $$(".rail-btn").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  $("#sbReleaseBtn").addEventListener("click", handleReleaseRam);
  $("#sbBotPill").addEventListener("click", () => switchTab("bot"));
  $("#railClock")?.addEventListener("click", () => switchTab("lumiscan"));

  $("#railThemeBtn").addEventListener("click", () => {
    const next = state.theme === "dark" ? "light" : "dark";
    applyHubTheme(next, true);
  });

  $("#frameLumiscan").addEventListener("load", () => syncIframeTheme($("#frameLumiscan"), state.theme));
  $("#frameTelegram").addEventListener("load", () => syncIframeTheme($("#frameTelegram"), state.theme));

  window.addEventListener("message", (e) => {
    if (e.data && e.data.type === "omnihub-theme" && e.data.theme) {
      if (e.data.theme !== state.theme) {
        applyHubTheme(e.data.theme, false);
      }
    }
  });
}

function startHubClock() {
  const shortDays = ["CN", "T2", "T3", "T4", "T5", "T6", "T7"];
  const fullDays = ["Chủ nhật", "Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7"];
  const tick = () => {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mm = String(now.getMinutes()).padStart(2, "0");
    const ss = String(now.getSeconds()).padStart(2, "0");
    const dd = String(now.getDate()).padStart(2, "0");
    const mo = String(now.getMonth() + 1).padStart(2, "0");
    const yyyy = now.getFullYear();
    const dow = now.getDay();

    const hmEl = $("#railClockHM");
    const secEl = $("#railClockSec");
    const dateEl = $("#railClockDate");
    const btnEl = $("#railClock");
    if (hmEl) hmEl.textContent = `${hh}:${mm}`;
    if (secEl) secEl.textContent = `:${ss}`;
    if (dateEl) dateEl.textContent = `${shortDays[dow]} · ${dd}/${mo}`;
    if (btnEl) btnEl.title = `${fullDays[dow]}, ${dd}/${mo}/${yyyy} · ${hh}:${mm}:${ss} — Mở LumiScan`;
  };
  tick();
  if (!state.clockTimer) {
    state.clockTimer = setInterval(() => {
      if (!document.hidden) tick();
    }, 1000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        tick();
        refreshTelemetry(false);
      }
    });
  }
}

async function init() {
  window.__omnihubSwitchTab = (tab) => switchTab(tab);
  bindShellEvents();
  startHubClock();
  revealNativePickers();
  window.addEventListener("pywebviewready", revealNativePickers);

  let savedTheme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  if (!document.documentElement.hasAttribute("data-theme-server")) {
    try {
      const cachedTheme = localStorage.getItem("omnihub_theme");
      if (cachedTheme === "dark" || cachedTheme === "light") savedTheme = cachedTheme;
    } catch (_e) {}
  }
  applyHubTheme(savedTheme, false);

  if (window.__OMNIHUB_LUMI_PRELOADED) {
    state.loadedIframes.lumiscan = true;
  }
  const params = new URLSearchParams(window.location.search);
  const initialTab = params.get("tab") || "lumiscan";
  switchTab(initialTab);
  refreshTelemetry(false);

  state.statusTimer = setInterval(async () => {
    if (document.hidden) return;
    refreshTelemetry(false);
    tabModules[state.activeTab]?.poll?.();
    try {
      const pt = await reqJson("/api/hub/ui/pending-tab");
      if (pt && pt.tab) switchTab(pt.tab);
    } catch (_e) {}
  }, 2500);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
