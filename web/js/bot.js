/** Lazy-loaded Bot Runner fleet & live console module. */

import { $, esc, formatUptime, hubState as state, nativeApi, reqJson, toast } from "./core.js";

function getExtBadge(filePath) {
  const clean = String(filePath || "").trim();
  const dot = clean.lastIndexOf(".");
  if (dot < 0 || dot === clean.length - 1) return "APP";
  return clean.slice(dot + 1).toUpperCase().slice(0, 5);
}

const ICON_EXPAND = '<svg class="bot-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';
const ICON_SHRINK = '<svg class="bot-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/></svg>';

function isolateBotUrl(rawUrl, botId) {
  const clean = String(rawUrl || "").trim();
  if (!clean) return clean;
  try {
    const u = new URL(clean, window.location.origin);
    if (u.hostname === "127.0.0.1" || u.hostname === "localhost") {
      const slug =
        String(botId || "bot")
          .toLowerCase()
          .replace(/[^a-z0-9-]+/g, "-")
          .replace(/^-+|-+$/g, "")
          .slice(0, 24) || "app";
      u.hostname = `bot-${slug}.localhost`;
      return u.toString();
    }
    return u.toString();
  } catch (_e) {
    return clean;
  }
}

function postBotPane(botId, pane) {
  if (!botId) return;
  const fr = document.querySelector(`iframe.bot-view-frame[data-bot-id="${CSS.escape(botId)}"]`);
  if (!fr || !fr.contentWindow) return;
  try {
    fr.contentWindow.postMessage({ type: "omnihub-bot-pane", pane }, "*");
  } catch (_e) {}
}

function postBotVisibility(fr, visible) {
  if (!fr || !fr.contentWindow) return;
  const nextFlag = visible ? "1" : "0";
  if (fr.dataset.hubVisible === nextFlag) return;
  fr.dataset.hubVisible = nextFlag;
  try {
    fr.contentWindow.postMessage({ type: visible ? "omnihub-tab-visible" : "omnihub-tab-hidden" }, "*");
  } catch (_e) {}
}

function syncBotRightPane() {
  const active = (state.bots || []).find((b) => b.id === state.selectedBotLogId);
  const ui = active?.running ? active.ui : null;
  const hasView = Boolean(ui && ui.view_url);
  const hasChat = Boolean(ui && ui.chat_api);
  const hasKnownQueue = Boolean(
    active &&
      state.botQueueCountById &&
      Object.prototype.hasOwnProperty.call(state.botQueueCountById, active.id)
  );
  const supportsQueue = Boolean(hasView && (ui?.supports_queue || hasKnownQueue));

  let mode = state.botViewMode || "view";
  if (mode === "queue" && !supportsQueue) mode = "view";
  const showView = hasView && mode !== "log";
  const activePane = mode === "queue" ? "queue" : "view";
  $("#panel-bot")?.classList.toggle("is-expanded", Boolean(state.botExpanded && hasView));

  $("#botModeSwitch")?.classList.toggle("hidden", !hasView);
  const qBtn = $("#botModeQueueBtn");
  if (qBtn) {
    qBtn.classList.toggle("hidden", !supportsQueue);
    qBtn.classList.toggle("active", showView && mode === "queue");
  }
  const qCountEl = $("#botModeQueueCount");
  if (qCountEl && active) {
    qCountEl.textContent = String(state.botQueueCountById?.[active.id] ?? 0);
  }
  $("#botMiniBtn")?.classList.toggle("hidden", !Boolean(ui && ui.mini_url));
  const expBtn = $("#botExpandBtn");
  if (expBtn) {
    expBtn.classList.toggle("hidden", !hasView);
    expBtn.classList.toggle("active", Boolean(state.botExpanded && hasView));
    const isExp = Boolean(state.botExpanded && hasView);
    expBtn.innerHTML = isExp ? ICON_SHRINK : ICON_EXPAND;
    expBtn.title = isExp ? "Thu gọn về 2 cột" : "Mở rộng toàn chiều ngang";
  }
  $("#botOverlayCfgWrap")?.classList.toggle("hidden", !hasView);
  if (!hasView) $("#botOverlayPopover")?.classList.add("hidden");
  $("#botChatForm")?.classList.toggle("hidden", !hasChat);

  if (state.botOverlayCfg) {
    const bgSel = $("#botBgModeSelect");
    if (bgSel) bgSel.value = state.botOverlayCfg.bg_mode || "mini";
    const hkInp = $("#botHotkeyInput");
    if (hkInp && document.activeElement !== hkInp) {
      hkInp.value = state.botOverlayCfg.hotkey || "alt+m";
    }
  }

  $("#botModeViewBtn")?.classList.toggle("active", showView && mode === "view");
  $("#botModeLogBtn")?.classList.toggle("active", !showView);
  $("#botLogSelect")?.classList.toggle("hidden", showView && !state.botExpanded);
  $("#botRefreshLogBtn")?.classList.toggle("hidden", showView);
  $("#botClearLogBtn")?.classList.toggle("hidden", showView);
  $("#botViewWrap")?.classList.toggle("hidden", !showView);
  $("#botLogViewer")?.classList.toggle("hidden", showView);

  // Keep running bot view iframes alive across View/Hàng đợi/Log and tab switches; remove stopped/deleted ones
  const wrap = $("#botViewWrap");
  if (!wrap) return;
  const liveUiBots = new Map(
    (state.bots || [])
      .filter((b) => b.running && b.ui && b.ui.view_url)
      .map((b) => [b.id, isolateBotUrl(b.ui.view_url, b.id)])
  );
  Array.from(wrap.querySelectorAll("iframe.bot-view-frame")).forEach((fr) => {
    const bid = fr.dataset.botId;
    if (!bid || !liveUiBots.has(bid)) {
      fr.remove();
    } else {
      const base = liveUiBots.get(bid);
      const targetSrc = `${base}?theme=${encodeURIComponent(state.theme || "dark")}&pane=${encodeURIComponent(activePane)}`;
      if (fr.dataset.baseUrl !== base) {
        fr.dataset.baseUrl = base;
        fr.src = targetSrc;
      }
      const isVisible = state.activeTab === "bot" && showView && bid === state.selectedBotLogId;
      fr.style.display = showView && bid === state.selectedBotLogId ? "block" : "none";
      postBotVisibility(fr, isVisible);
    }
  });
  if (showView && active && ui?.view_url && !wrap.querySelector(`iframe.bot-view-frame[data-bot-id="${CSS.escape(active.id)}"]`)) {
    const isolatedBase = isolateBotUrl(ui.view_url, active.id);
    const fr = document.createElement("iframe");
    fr.className = "bot-view-frame";
    fr.dataset.botId = active.id;
    fr.dataset.baseUrl = isolatedBase;
    fr.allow = "autoplay";
    const isInitialVisible = state.activeTab === "bot" && showView;
    fr.dataset.hubVisible = isInitialVisible ? "1" : "0";
    fr.addEventListener("load", () => {
      const curMode = (state.botViewMode || "view") === "queue" ? "queue" : "view";
      postBotPane(active.id, curMode);
      fr.dataset.hubVisible = "";
      postBotVisibility(fr, state.activeTab === "bot" && (state.botViewMode || "view") !== "log" && state.selectedBotLogId === active.id);
    });
    fr.src = `${isolatedBase}?theme=${encodeURIComponent(state.theme || "dark")}&pane=${encodeURIComponent(activePane)}`;
    wrap.appendChild(fr);
  }
  if (showView && active) {
    postBotPane(active.id, activePane);
  }
}

async function hydrateOverlayConfig() {
  try {
    const cfg = await reqJson("/api/hub/bot-overlay/config");
    state.botOverlayCfg = { bg_mode: cfg.bg_mode || "mini", hotkey: cfg.hotkey || "alt+m" };
    syncBotRightPane();
  } catch (_e) {}
}

async function pushOverlayAction(action, extra = {}) {
  try {
    const res = await reqJson("/api/hub/bot-overlay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        action,
        bot_id: state.selectedBotLogId || null,
        ...extra,
      }),
    });
    state.botOverlayCfg = { bg_mode: res.bg_mode || "mini", hotkey: res.hotkey || "alt+m" };
    syncBotRightPane();
    return res;
  } catch (err) {
    toast(err.message, "err");
    return null;
  }
}

function syncBotLogSelector() {
  const sel = $("#botLogSelect");
  const bots = state.bots || [];
  if (!bots.length) {
    state.selectedBotLogId = "";
    sel.innerHTML = '<option value="">(Chưa có bot)</option>';
    $("#botConsoleTitle").textContent = "Console";
    $("#botConsoleDot").className = "dot";
    $("#botConsoleMeta").textContent = "Chưa có bot nào được thêm";
    $("#botLogViewer").textContent = "(Chọn một bot để xem log trực tiếp)";
    return;
  }
  if (!state.selectedBotLogId || !bots.some((b) => b.id === state.selectedBotLogId)) {
    const runningOne = bots.find((b) => b.running);
    state.selectedBotLogId = (runningOne || bots[0]).id;
  }
  sel.innerHTML = bots
    .map((b) => `<option value="${esc(b.id)}" ${b.id === state.selectedBotLogId ? "selected" : ""}>${esc(b.name)}</option>`)
    .join("");

  const active = bots.find((b) => b.id === state.selectedBotLogId);
  if (active) {
    $("#botConsoleTitle").textContent = active.name;
    $("#botConsoleDot").className = `dot ${active.running ? "dot-ok" : active.status === "error" ? "dot-err" : ""}`;
    const infoParts = [active.path];
    if (active.running) {
      infoParts.push(`PID ${active.pid}`, `${active.ram_mb} MB`, formatUptime(active.uptime_sec));
    } else if (active.last_error) {
      infoParts.push(active.last_error);
    }
    $("#botConsoleMeta").textContent = infoParts.join("  •  ");
  }
  $("#botList").querySelectorAll(".bot-tile").forEach((tile) => {
    tile.classList.toggle("selected", tile.dataset.id === state.selectedBotLogId);
  });
  syncBotRightPane();
}

async function refreshBotLogs() {
  const targetId = state.selectedBotLogId;
  if (!targetId) return;
  try {
    const res = await reqJson(`/api/bots/${encodeURIComponent(targetId)}/logs?lines=200`);
    if (targetId !== state.selectedBotLogId) return;
    const box = $("#botLogViewer");
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
    box.textContent = res.text || "(Chưa có output từ bot này)";
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (err) {
    if (targetId !== state.selectedBotLogId) return;
    $("#botLogViewer").textContent = `Không đọc được log: ${err.message}`;
  }
}

function updateBotKpis(items) {
  const runningItems = items.filter((b) => b.running);
  const totalRam = runningItems.reduce((acc, b) => acc + (Number(b.ram_mb) || 0), 0);
  $("#botKpiRunning").textContent = String(runningItems.length);
  $("#botKpiDot").className = `dot ${runningItems.length > 0 ? "dot-ok" : ""}`;
  $("#botKpiRam").textContent = `${Math.round(totalRam * 10) / 10} MB`;
  $("#botKpiTotal").textContent = String(items.length);
  $("#botFleetBadge").textContent = String(items.length);
  $("#botStopAllBtn").disabled = runningItems.length === 0;
}

async function refreshBots(forceRender = false, ctx = null) {
  try {
    const res = await reqJson("/api/bots");
    const items = res.items || [];
    state.bots = items;
    updateBotKpis(items);

    const sig = JSON.stringify(items);
    if (!forceRender && sig === state.lastBotsSig) {
      syncBotLogSelector();
      return;
    }
    state.lastBotsSig = sig;
    syncBotLogSelector();

    const box = $("#botList");
    if (!items.length) {
      box.innerHTML = '<div class="empty-msg">Chưa có bot nào được thêm.</div>';
      return;
    }

    box.innerHTML = items
      .map((b) => {
        const busy = state.busyBotIds.has(b.id);
        const disAttr = busy ? "disabled" : "";
        const cls = b.running ? "ok" : b.status === "error" ? "err" : "";
        const stateCls = b.running ? "is-running" : b.status === "error" ? "is-error" : "";
        const selCls = b.id === state.selectedBotLogId ? "selected" : "";
        const statusLabel = b.running ? "Chạy ngầm" : b.status === "error" ? "Lỗi" : "Đã tắt";
        const dotCls = b.running ? "dot-ok" : b.status === "error" ? "dot-err" : "";
        const metrics = b.running
          ? `PID ${b.pid} · ${b.ram_mb} MB · ${formatUptime(b.uptime_sec)}`
          : b.last_error
          ? b.last_error
          : b.auto_start
          ? "Tự chạy khi mở OmniHub"
          : "Đang nghỉ";
        return `
          <div class="bot-tile ${stateCls} ${selCls}" data-id="${esc(b.id)}">
            <div class="bot-tile-top">
              <div class="bot-tile-title">
                <span class="dot ${dotCls}"></span>
                <span class="bot-tile-name">${esc(b.name)}</span>
                <span class="bot-ext-pill">${esc(getExtBadge(b.path))}</span>
              </div>
              <span class="badge ${cls}">${esc(statusLabel)}</span>
            </div>
            <div class="bot-tile-path" title="${esc(b.path)}">${esc(b.path)}${b.args ? ` ${esc(b.args)}` : ""}</div>
            <div class="bot-tile-bottom">
              <span class="bot-tile-metrics ${b.last_error && !b.running ? "err" : ""}">${esc(metrics)}</span>
              <div class="bot-tile-actions">
                ${
                  b.running
                    ? `<button class="btn btn-danger btn-xs bot-stop" data-id="${esc(b.id)}" ${disAttr}>Tắt</button>
                       <button class="btn btn-secondary btn-xs bot-restart" data-id="${esc(b.id)}" title="Khởi động lại" ${disAttr}>&#8635;</button>`
                    : `<button class="btn btn-primary btn-xs bot-start" data-id="${esc(b.id)}" ${disAttr}>Bật</button>`
                }
                <button class="btn btn-ghost btn-xs bot-autostart ${b.auto_start ? "is-on" : ""}" data-id="${esc(b.id)}" data-auto="${b.auto_start ? "1" : "0"}" title="${b.auto_start ? "Đang tự chạy khi mở OmniHub (bấm để tắt)" : "Bật tự chạy khi mở OmniHub"}" ${disAttr}>Tự chạy</button>
                <button class="btn btn-ghost btn-xs bot-folder" data-id="${esc(b.id)}">Thư mục</button>
                <button class="btn btn-ghost btn-xs bot-del" data-id="${esc(b.id)}" title="Xóa bot" ${disAttr}>&times;</button>
              </div>
            </div>
          </div>
        `;
      })
      .join("");

    const runBotAction = async (botId, tileEl, fn) => {
      if (!botId || state.busyBotIds.has(botId)) return;
      state.busyBotIds.add(botId);
      if (tileEl) {
        tileEl.querySelectorAll(".bot-start, .bot-stop, .bot-restart, .bot-autostart, .bot-del").forEach((btn) => {
          btn.disabled = true;
        });
      }
      try {
        await fn();
      } finally {
        state.busyBotIds.delete(botId);
        await refreshBots(true, ctx);
        await refreshBotLogs();
        if (ctx) ctx.refreshTelemetry(false);
      }
    };

    box.querySelectorAll(".bot-tile").forEach((tile) =>
      tile.addEventListener("click", async () => {
        state.selectedBotLogId = tile.dataset.id;
        syncBotLogSelector();
        await refreshBotLogs();
      })
    );
    box.querySelectorAll(".bot-start").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const botId = el.dataset.id;
        runBotAction(botId, el.closest(".bot-tile"), async () => {
          try {
            await reqJson(`/api/bots/${encodeURIComponent(botId)}/start`, { method: "POST" });
            state.selectedBotLogId = botId;
            toast("Đã kích hoạt bot chạy ngầm.", "ok");
          } catch (err) {
            toast(err.message, "err");
          }
        });
      })
    );
    box.querySelectorAll(".bot-stop").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const botId = el.dataset.id;
        runBotAction(botId, el.closest(".bot-tile"), async () => {
          try {
            await reqJson(`/api/bots/${encodeURIComponent(botId)}/stop`, { method: "POST" });
            toast("Đã tắt bot.", "info");
          } catch (err) {
            toast(err.message, "err");
          }
        });
      })
    );
    box.querySelectorAll(".bot-restart").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const botId = el.dataset.id;
        runBotAction(botId, el.closest(".bot-tile"), async () => {
          try {
            await reqJson(`/api/bots/${encodeURIComponent(botId)}/restart`, { method: "POST" });
            state.selectedBotLogId = botId;
            toast("Đã khởi động lại bot.", "ok");
          } catch (err) {
            toast(err.message, "err");
          }
        });
      })
    );
    box.querySelectorAll(".bot-autostart").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const botId = el.dataset.id;
        const nextAuto = el.dataset.auto !== "1";
        runBotAction(botId, el.closest(".bot-tile"), async () => {
          try {
            await reqJson(`/api/bots/${encodeURIComponent(botId)}`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ auto_start: nextAuto }),
            });
            toast(nextAuto ? "Đã bật tự chạy khi mở OmniHub." : "Đã tắt tự chạy khi mở OmniHub.", nextAuto ? "ok" : "info");
          } catch (err) {
            toast(err.message, "err");
          }
        });
      })
    );
    box.querySelectorAll(".bot-folder").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        reqJson(`/api/bots/${encodeURIComponent(el.dataset.id)}/open-folder`, { method: "POST" });
      })
    );
    box.querySelectorAll(".bot-del").forEach((el) =>
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        const botId = el.dataset.id;
        runBotAction(botId, el.closest(".bot-tile"), async () => {
          try {
            await reqJson(`/api/bots/${encodeURIComponent(botId)}`, { method: "DELETE" });
            if (state.selectedBotLogId === botId) state.selectedBotLogId = "";
            toast("Đã xóa bot.", "info");
          } catch (err) {
            toast(err.message, "err");
          }
        });
      })
    );
  } catch (_e) {}
}

export function initBot(ctx) {
  const submitBotForm = async (startNow) => {
    if (state.botSubmitting) return;
    const path = ($("#botPathInput").value || "").trim();
    const name = ($("#botNameInput").value || "").trim();
    const args = ($("#botArgsInput").value || "").trim();
    const autoStart = Boolean($("#botAutoStartChk").checked);
    if (!path) {
      toast("Vui lòng nhập hoặc chọn đường dẫn tệp bot.", "err");
      return;
    }
    state.botSubmitting = true;
    $("#botAddBtn").disabled = true;
    $("#botAddStartBtn").disabled = true;
    try {
      const res = await reqJson("/api/bots", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          path,
          name,
          args,
          auto_start: autoStart,
          start_now: startNow,
        }),
      });
      $("#botPathInput").value = "";
      $("#botNameInput").value = "";
      $("#botArgsInput").value = "";
      $("#botAutoStartChk").checked = false;
      if (res?.item?.id) state.selectedBotLogId = res.item.id;
      await refreshBots(true, ctx);
      await refreshBotLogs();
      ctx.refreshTelemetry(false);
      toast(startNow ? "Đã thêm và kích hoạt bot chạy ngầm!" : "Đã lưu bot vào danh sách.", "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.botSubmitting = false;
      $("#botAddBtn").disabled = false;
      $("#botAddStartBtn").disabled = false;
    }
  };

  $("#botPickFileBtn").addEventListener("click", async () => {
    const nat = nativeApi();
    if (!(nat && nat.pick_files)) {
      toast("Hãy mở OmniHub Desktop để dùng hộp thoại chọn tệp, hoặc dán đường dẫn trực tiếp.", "info");
      return;
    }
    try {
      const paths = await nat.pick_files("bot", false);
      if (paths && paths[0]) {
        $("#botPathInput").value = paths[0];
        if (!$("#botNameInput").value.trim()) {
          const fname = paths[0].split(/[\\/]/).pop() || "";
          $("#botNameInput").value = fname.replace(/\.[^.]+$/, "");
        }
      }
    } catch (err) {
      toast(`Không mở được hộp thoại chọn tệp: ${err.message || err}`, "err");
    }
  });
  $("#botAddBtn").addEventListener("click", () => submitBotForm(false));
  $("#botAddStartBtn").addEventListener("click", () => submitBotForm(true));
  $("#botRefreshBtn").addEventListener("click", () => {
    refreshBots(true, ctx);
    refreshBotLogs();
  });
  $("#botStopAllBtn").addEventListener("click", async () => {
    const btn = $("#botStopAllBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      const res = await reqJson("/api/bots/stop-all", { method: "POST" });
      await refreshBots(true, ctx);
      await refreshBotLogs();
      ctx.refreshTelemetry(false);
      toast(`Đã tắt ${res.stopped || 0} bot đang chạy.`, "info");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      updateBotKpis(state.bots || []);
    }
  });
  $("#botLogSelect").addEventListener("change", (e) => {
    state.selectedBotLogId = e.target.value;
    refreshBotLogs();
  });
  $("#botRefreshLogBtn").addEventListener("click", refreshBotLogs);
  $("#botClearLogBtn").addEventListener("click", async () => {
    if (!state.selectedBotLogId) return;
    await reqJson(`/api/bots/${encodeURIComponent(state.selectedBotLogId)}/logs/clear`, { method: "POST" });
    refreshBotLogs();
  });

  $("#botModeViewBtn")?.addEventListener("click", () => {
    state.botViewMode = "view";
    syncBotRightPane();
  });
  $("#botModeQueueBtn")?.addEventListener("click", () => {
    state.botViewMode = "queue";
    syncBotRightPane();
  });
  $("#botModeLogBtn")?.addEventListener("click", () => {
    state.botViewMode = "log";
    syncBotRightPane();
    refreshBotLogs();
  });
  $("#botMiniBtn")?.addEventListener("click", () => pushOverlayAction("show_mini"));
  $("#botExpandBtn")?.addEventListener("click", () => {
    state.botExpanded = !state.botExpanded;
    syncBotRightPane();
  });
  $("#botOverlayCfgBtn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    $("#botOverlayPopover")?.classList.toggle("hidden");
  });
  document.addEventListener("click", (e) => {
    const wrap = $("#botOverlayCfgWrap");
    const pop = $("#botOverlayPopover");
    if (wrap && pop && !pop.classList.contains("hidden") && !wrap.contains(e.target)) {
      pop.classList.add("hidden");
    }
  });
  $("#botBgModeSelect")?.addEventListener("change", (e) => {
    pushOverlayAction("set_config", { bg_mode: e.target.value });
  });
  const saveHotkey = () => {
    const val = ($("#botHotkeyInput")?.value || "").trim().toLowerCase();
    if (!val || val === state.botOverlayCfg?.hotkey) return;
    pushOverlayAction("set_config", { hotkey: val }).then((res) => {
      if (res) toast(`Đã cập nhật phím tắt nhanh: ${res.hotkey}`, "ok");
    });
  };
  $("#botHotkeyInput")?.addEventListener("blur", saveHotkey);
  $("#botHotkeyInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("#botHotkeyInput").blur();
    }
  });

  $("#botChatForm")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const inp = $("#botChatInput");
    const msg = (inp?.value || "").trim();
    if (!msg || !state.selectedBotLogId) return;
    inp.value = "";
    $("#botChatSendBtn").disabled = true;
    try {
      const res = await reqJson(`/api/bots/${encodeURIComponent(state.selectedBotLogId)}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: msg }),
      });
      if (res?.reply) toast(res.reply, "ok");
      if (res?.overlay_action === "show_mini" || res?.overlay_action === "hide_mini") {
        await pushOverlayAction(res.overlay_action);
      }
      refreshBotLogs();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      $("#botChatSendBtn").disabled = false;
      inp?.focus();
    }
  });

  window.addEventListener("message", (e) => {
    if (e.data?.type === "omnihub-bot-overlay" && e.data.action) {
      const extra = {};
      if (e.data.bg_mode) extra.bg_mode = e.data.bg_mode;
      pushOverlayAction(e.data.action, extra);
    } else if (e.data?.type === "omnihub-bot-queue-meta") {
      const senderFrame = Array.from(document.querySelectorAll("iframe.bot-view-frame")).find(
        (fr) => fr.contentWindow === e.source
      );
      const bid = senderFrame?.dataset.botId || state.selectedBotLogId;
      if (!bid) return;
      const cnt = Math.max(0, Number(e.data.count || 0));
      state.botQueueCountById = state.botQueueCountById || {};
      state.botQueueCountById[bid] = cnt;
      if (bid === state.selectedBotLogId) {
        const qCountEl = $("#botModeQueueCount");
        if (qCountEl) qCountEl.textContent = String(cnt);
        $("#botModeQueueBtn")?.classList.remove("hidden");
      }
    }
  });

  hydrateOverlayConfig();

  return {
    onEnter() {
      syncBotRightPane();
      refreshBots(true, ctx);
      refreshBotLogs();
      hydrateOverlayConfig();
    },
    onLeave() {
      document.querySelectorAll("iframe.bot-view-frame").forEach((fr) => {
        postBotVisibility(fr, false);
      });
    },
    poll() {
      refreshBots(false, ctx);
      refreshBotLogs();
    },
  };
}
