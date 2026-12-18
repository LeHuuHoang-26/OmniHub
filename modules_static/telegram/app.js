(() => {
  "use strict";

  function syncTelegramTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme === "dark" ? "dark" : "light");
  }

  try {
    const qsTheme = new URLSearchParams(window.location.search).get("theme");
    if (qsTheme === "dark" || qsTheme === "light") {
      syncTelegramTheme(qsTheme);
    } else {
      const parentTheme = window.parent?.document?.documentElement?.getAttribute("data-theme");
      syncTelegramTheme(parentTheme || "light");
    }
  } catch (_e) {
    syncTelegramTheme("light");
  }

  window.addEventListener("message", (e) => {
    if (!e.data) return;
    if (e.data.type === "omnihub-theme" && e.data.theme) {
      syncTelegramTheme(e.data.theme);
    } else if (e.data.type === "omnihub-tab-hidden") {
      const vid = document.getElementById("previewVideo");
      if (vid && !vid.paused) vid.pause();
    }
  });

  const state = {
    auth: null,
    dialogs: [],
    dialogFilter: "all",
    selectedChatId: null,
    browseMediaType: "all",
    browseVideos: [],
    browseSelected: new Set(),
    browseOffsetId: 0,
    browseHasMore: false,
    resolvedVideos: [],
    resolvedSelected: new Set(),
    preview: { list: [], index: -1, source: null },
    downloads: [],
    eventSource: null,
    settings: null,
    dialogsReqSeq: 0,
    mediaReqSeq: 0,
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  // --- Helpers ---

  async function api(url, options = {}) {
    const opts = {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    };
    const res = await fetch(url, opts);
    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }
    if (!res.ok) {
      const msg = (data && (data.detail || data.error)) || `Lỗi HTTP ${res.status}`;
      throw new Error(msg);
    }
    return data;
  }

  function toast(message, type = "info") {
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    $("#toastContainer").appendChild(el);
    setTimeout(() => el.remove(), 3800);
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    let val = bytes;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i += 1;
    }
    return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function formatDuration(seconds) {
    if (seconds == null) return "";
    const s = Math.max(0, Math.floor(seconds));
    const hrs = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const secs = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(secs)}` : `${mins}:${pad(secs)}`;
  }

  function formatDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleDateString("vi-VN");
  }

  function formatEta(seconds) {
    if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
    const s = Math.ceil(seconds);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    return `${m}m ${s % 60}s`;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // --- Auth & Initialization ---

  function setAuthStep(stepNum, is2FA = false) {
    $$(".stepper .step-item").forEach((el) => {
      const s = Number(el.dataset.step);
      el.classList.toggle("active", s === stepNum);
      el.classList.toggle("done", s < stepNum);
    });
    $("#apiForm").classList.toggle("hidden", stepNum !== 1);
    $("#phoneForm").classList.toggle("hidden", stepNum !== 2);
    $("#codeForm").classList.toggle("hidden", !(stepNum === 3 && !is2FA));
    $("#passwordForm").classList.toggle("hidden", !(stepNum === 3 && is2FA));
    $("#authError").classList.add("hidden");
  }

  function showAuthError(msg) {
    const box = $("#authError");
    box.textContent = msg;
    box.classList.remove("hidden");
  }

  async function refreshAuthStatus() {
    const badge = $("#cryptgBadge");
    try {
      const auth = await api("/api/auth/status");
      state.auth = auth;

      if (auth.cryptg_enabled) {
        badge.className = "badge badge-ok";
        badge.textContent = "⚡ Tăng tốc Rust AES-NI";
        badge.title = "Giải mã AES-IGE native (Rust/AES-NI) + 4 luồng đọc trước song song";
      } else {
        badge.className = "badge badge-warn";
        badge.textContent = "⚠️ Chế độ tiêu chuẩn";
      }

      const ffBadge = $("#ffmpegBadge");
      ffBadge.classList.remove("hidden");
      if (auth.ffmpeg_enabled) {
        ffBadge.className = "badge badge-ok";
        ffBadge.textContent = "🎬 H.264 MP4 (FFmpeg)";
      } else {
        ffBadge.className = "badge badge-warn";
        ffBadge.textContent = "⚠️ Thiếu FFmpeg (giữ codec gốc)";
      }

      if (auth.authorized) {
        $("#authView").classList.add("hidden");
        $("#workspaceView").classList.remove("hidden");
        $("#userPill").classList.remove("hidden");
        $("#logoutBtn").classList.remove("hidden");
        $("#userName").textContent = auth.user?.name || "Đã đăng nhập";
        await Promise.all([loadDialogs(), loadInitialDownloads()]);
        connectSSE();
      } else {
        $("#workspaceView").classList.add("hidden");
        $("#authView").classList.remove("hidden");
        $("#userPill").classList.add("hidden");
        $("#logoutBtn").classList.add("hidden");
        disconnectSSE();

        if (auth.configured) {
          $("#configuredApiId").textContent = auth.api_id;
          setAuthStep(2);
        } else {
          setAuthStep(1);
        }
      }
    } catch (err) {
      badge.className = "badge badge-danger";
      badge.textContent = "Mất kết nối";
      showAuthError(`Không kết nối được máy chủ Telegram cục bộ: ${err.message}`);
    }
  }

  function bindAuthEvents() {
    $("#apiForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("#authError").classList.add("hidden");
      try {
        const api_id = Number($("#apiIdInput").value.trim());
        const api_hash = $("#apiHashInput").value.trim();
        const auth = await api("/api/auth/config", {
          method: "POST",
          body: JSON.stringify({ api_id, api_hash }),
        });
        $("#configuredApiId").textContent = auth.api_id;
        setAuthStep(2);
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("#changeApiBtn").addEventListener("click", () => setAuthStep(1));
    $("#backToPhoneBtn").addEventListener("click", () => setAuthStep(2));

    $("#phoneForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("#authError").classList.add("hidden");
      try {
        const phone = $("#phoneInput").value.trim();
        await api("/api/auth/send-code", {
          method: "POST",
          body: JSON.stringify({ phone }),
        });
        $("#pendingPhoneLabel").textContent = phone;
        setAuthStep(3, false);
        $("#otpInput").focus();
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("#codeForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("#authError").classList.add("hidden");
      try {
        const code = $("#otpInput").value.trim();
        const res = await api("/api/auth/verify-code", {
          method: "POST",
          body: JSON.stringify({ code }),
        });
        if (res.status === "2fa_required") {
          setAuthStep(3, true);
          $("#twoFaInput").focus();
        } else {
          toast("Đăng nhập Telegram thành công!", "success");
          await refreshAuthStatus();
        }
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("#passwordForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("#authError").classList.add("hidden");
      try {
        const password = $("#twoFaInput").value;
        await api("/api/auth/verify-password", {
          method: "POST",
          body: JSON.stringify({ password }),
        });
        toast("Đăng nhập Telegram thành công!", "success");
        await refreshAuthStatus();
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("#logoutBtn").addEventListener("click", async () => {
      if (!confirm("Bạn muốn đăng xuất khỏi tài khoản Telegram trên tool này?")) return;
      await api("/api/auth/logout", { method: "POST" });
      toast("Đã đăng xuất.", "info");
      await refreshAuthStatus();
    });
  }

  // --- Tabs ---

  function switchTab(tabName) {
    $$(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    $$(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
  }

  function bindTabs() {
    $$(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
  }

  // --- Browse Chats & Videos ---

  async function loadDialogs() {
    const reqSeq = ++state.dialogsReqSeq;
    const search = $("#chatSearchInput").value.trim();
    const listEl = $("#chatList");
    listEl.innerHTML = `<div class="empty-state">Đang tải danh sách chat...</div>`;
    try {
      const data = await api(
        `/api/dialogs?search=${encodeURIComponent(search)}&filter=${encodeURIComponent(state.dialogFilter)}`
      );
      if (reqSeq !== state.dialogsReqSeq) return;
      state.dialogs = data.items || [];
      renderDialogs();
    } catch (err) {
      if (reqSeq !== state.dialogsReqSeq) return;
      listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderDialogs() {
    const listEl = $("#chatList");
    if (!state.dialogs.length) {
      listEl.innerHTML = `<div class="empty-state">Không tìm thấy kênh/nhóm nào phù hợp.</div>`;
      return;
    }

    const typeLabel = { channel: "Kênh", group: "Nhóm", user: "Chat riêng" };
    listEl.innerHTML = state.dialogs
      .map((d) => {
        const active = d.id === state.selectedChatId ? "active" : "";
        const lock = d.restricted ? `<span class="badge badge-warn" title="Chặn lưu / copy">🔒 Khóa lưu</span>` : "";
        return `
          <button class="chat-item ${active}" data-chat-id="${d.id}">
            <div class="chat-item-main">
              <div class="chat-item-title">${escapeHtml(d.title)}</div>
              <div class="chat-item-sub">${typeLabel[d.type] || d.type}${d.username ? " • @" + escapeHtml(d.username) : ""}</div>
            </div>
            ${lock}
          </button>
        `;
      })
      .join("");

    listEl.querySelectorAll(".chat-item").forEach((el) => {
      el.addEventListener("click", () => selectChat(Number(el.dataset.chatId)));
    });
  }

  async function selectChat(chatId) {
    state.selectedChatId = chatId;
    state.browseVideos = [];
    state.browseSelected.clear();
    state.browseOffsetId = 0;
    state.browseHasMore = false;
    renderDialogs();

    $("#videoSearchInput").disabled = false;
    $("#includeDocsCheckbox").disabled = false;
    $("#selectAllBrowseBtn").disabled = false;
    updateBrowseSelectedButton();
    await fetchChatVideos(false);
  }

  async function fetchChatVideos(append) {
    if (!state.selectedChatId) return;
    const reqSeq = ++state.mediaReqSeq;
    const targetChatId = state.selectedChatId;
    const grid = $("#videoGrid");
    if (!append) {
      grid.innerHTML = `<div class="empty-state-lg">Đang tải danh sách ảnh &amp; video...</div>`;
    }
    const search = $("#videoSearchInput").value.trim();
    const includeDocs = $("#includeDocsCheckbox").checked;
    const offset = append ? state.browseOffsetId : 0;

    try {
      const data = await api(
        `/api/chats/${targetChatId}/media?limit=30&offset_id=${offset}&search=${encodeURIComponent(
          search
        )}&include_docs=${includeDocs}&media_type=${encodeURIComponent(state.browseMediaType)}`
      );
      if (reqSeq !== state.mediaReqSeq || targetChatId !== state.selectedChatId) return;
      $("#selectedChatTitle").textContent = data.chat_title || "Kênh / Nhóm";
      $("#selectedChatBadge").classList.toggle("hidden", !data.restricted);

      state.browseVideos = append ? [...state.browseVideos, ...data.items] : data.items;
      state.browseOffsetId = data.next_offset_id || 0;
      state.browseHasMore = Boolean(data.has_more);
      $("#loadMoreVideosBtn").classList.toggle("hidden", !state.browseHasMore);

      renderMediaGrid(grid, state.browseVideos, state.browseSelected, "browse", () => {
        updateBrowseSelectedButton();
      });
    } catch (err) {
      if (reqSeq !== state.mediaReqSeq || targetChatId !== state.selectedChatId) return;
      grid.innerHTML = `<div class="empty-state-lg">${escapeHtml(err.message)}</div>`;
    }
  }

  function updateBrowseSelectedButton() {
    const count = state.browseSelected.size;
    const btn = $("#downloadSelectedBrowseBtn");
    btn.textContent = `Tải đã chọn (${count})`;
    btn.disabled = count === 0;
  }

  function syncGridSelectionClasses(container, selectedSet) {
    container.querySelectorAll(".video-card").forEach((card) => {
      const key = card.dataset.key;
      const checked = selectedSet.has(key);
      card.classList.toggle("selected", checked);
      const cb = card.querySelector(".thumb-select-box");
      if (cb) cb.checked = checked;
    });
  }

  function renderMediaGrid(container, items, selectedSet, source, onSelectionChange) {
    if (!items.length) {
      container.innerHTML = `<div class="empty-state-lg">Không tìm thấy video hoặc ảnh nào. (Nếu kênh gửi dạng File, hãy bật tùy chọn "Gồm ảnh/video dạng file".)</div>`;
      return;
    }

    container.innerHTML = items
      .map((v, idx) => {
        const key = `${v.chat_id}:${v.msg_id}`;
        const checked = selectedSet.has(key);
        const isPhoto = v.media_type === "photo";
        const title = v.caption ? v.caption.split("\n")[0] : v.file_name || v.suggested_filename;
        const dims = v.width && v.height ? `${v.width}×${v.height}` : "";
        const dur = !isPhoto ? formatDuration(v.duration) : "";
        const fallbackIcon = isPhoto ? "🖼️" : "🎬";
        const badgeHtml = isPhoto
          ? `<span class="media-type-badge">🖼️ Ảnh</span>`
          : `<span class="duration-badge">${dur || "🎬 Video"}</span>`;
        const eagerAttrs = idx < 8 ? `loading="eager" fetchpriority="high"` : `loading="lazy"`;
        const blurStyle = v.thumb_blur ? ` style="background-image:url('${v.thumb_blur}')"` : "";
        const blurClass = v.thumb_blur ? " has-blur" : "";
        const thumbHtml = v.has_thumb
          ? `<img ${eagerAttrs} decoding="async" src="/api/chats/${v.chat_id}/messages/${v.msg_id}/thumb" alt="" onload="this.classList.add('loaded')" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'thumb-placeholder',textContent:'${fallbackIcon}'}))" />`
          : `<div class="thumb-placeholder">${fallbackIcon}</div>`;

        return `
          <article class="video-card ${checked ? "selected" : ""}" data-key="${key}">
            <div class="video-thumb-wrap${blurClass}"${blurStyle} title="Bấm để xem trước">
              ${thumbHtml}
              <input type="checkbox" class="thumb-select-box" ${checked ? "checked" : ""} aria-label="Chọn mục này" />
              <button type="button" class="thumb-preview-btn" title="Xem trước">👁️</button>
              ${badgeHtml}
            </div>
            <div class="video-body">
              <div class="video-title" title="${escapeHtml(title)}">${escapeHtml(title)}</div>
              <div class="video-meta">
                <span>${formatBytes(v.size)}</span>
                ${dims ? `<span>${dims}</span>` : ""}
                <span>${formatDate(v.date)}</span>
              </div>
              <div class="video-footer">
                <span class="badge badge-muted">#${v.msg_id}</span>
                <div class="video-footer-actions">
                  <button type="button" class="btn btn-secondary btn-sm preview-btn" title="Xem trước">👁️</button>
                  <button type="button" class="btn btn-primary btn-sm single-dl-btn">⬇️ Tải</button>
                </div>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    container.querySelectorAll(".video-card").forEach((card, idx) => {
      const imgEl = card.querySelector("img");
      if (imgEl && imgEl.complete && imgEl.naturalWidth > 0) {
        imgEl.classList.add("loaded");
      }
      const item = items[idx];
      const key = `${item.chat_id}:${item.msg_id}`;
      const cb = card.querySelector(".thumb-select-box");
      const toggle = (forceVal) => {
        const next = typeof forceVal === "boolean" ? forceVal : !selectedSet.has(key);
        if (next) selectedSet.add(key);
        else selectedSet.delete(key);
        cb.checked = next;
        card.classList.toggle("selected", next);
        onSelectionChange();
      };

      cb.addEventListener("click", (e) => {
        e.stopPropagation();
        toggle(cb.checked);
      });
      card.querySelector(".video-thumb-wrap").addEventListener("click", () => openPreview(items, idx, source));
      card.querySelector(".thumb-preview-btn").addEventListener("click", (e) => {
        e.stopPropagation();
        openPreview(items, idx, source);
      });
      card.querySelector(".preview-btn").addEventListener("click", () => openPreview(items, idx, source));
      card.querySelector(".single-dl-btn").addEventListener("click", () => enqueueVideos([item]));
    });
  }

  function bindBrowseEvents() {
    let chatSearchTimer = null;
    $("#chatSearchInput").addEventListener("input", () => {
      clearTimeout(chatSearchTimer);
      chatSearchTimer = setTimeout(loadDialogs, 280);
    });

    $("#chatFilterChips").addEventListener("click", (e) => {
      const btn = e.target.closest(".chip");
      if (!btn) return;
      state.dialogFilter = btn.dataset.filter;
      $$("#chatFilterChips .chip").forEach((c) => c.classList.toggle("active", c === btn));
      loadDialogs();
    });

    $("#mediaTypeChips").addEventListener("click", (e) => {
      const btn = e.target.closest(".chip");
      if (!btn) return;
      state.browseMediaType = btn.dataset.media || "all";
      $$("#mediaTypeChips .chip").forEach((c) => c.classList.toggle("active", c === btn));
      state.browseSelected.clear();
      updateBrowseSelectedButton();
      if (state.selectedChatId) {
        fetchChatVideos(false);
      }
    });

    let vidSearchTimer = null;
    $("#videoSearchInput").addEventListener("input", () => {
      clearTimeout(vidSearchTimer);
      vidSearchTimer = setTimeout(() => fetchChatVideos(false), 350);
    });

    $("#includeDocsCheckbox").addEventListener("change", () => fetchChatVideos(false));
    $("#loadMoreVideosBtn").addEventListener("click", () => fetchChatVideos(true));

    $("#selectAllBrowseBtn").addEventListener("click", () => {
      const allSelected =
        state.browseVideos.length > 0 &&
        state.browseVideos.every((v) => state.browseSelected.has(`${v.chat_id}:${v.msg_id}`));
      if (allSelected) {
        state.browseSelected.clear();
      } else {
        state.browseVideos.forEach((v) => state.browseSelected.add(`${v.chat_id}:${v.msg_id}`));
      }
      syncGridSelectionClasses($("#videoGrid"), state.browseSelected);
      updateBrowseSelectedButton();
    });

    $("#downloadSelectedBrowseBtn").addEventListener("click", () => {
      const chosen = state.browseVideos.filter((v) => state.browseSelected.has(`${v.chat_id}:${v.msg_id}`));
      enqueueVideos(chosen);
    });
  }

  // --- Paste Links Tab ---

  function updateLinksSelectedButton() {
    const count = state.resolvedSelected.size;
    const btn = $("#downloadSelectedLinksBtn");
    btn.textContent = `Tải đã chọn (${count})`;
    btn.disabled = count === 0;
  }

  async function resolveLinks(downloadAllImmediately) {
    const text = $("#linksTextarea").value.trim();
    if (!text) {
      toast("Vui lòng dán ít nhất 1 link Telegram.", "error");
      return;
    }

    const includeAlbum = $("#linksIncludeAlbum").checked;
    const fb = $("#linksFeedback");
    fb.classList.remove("hidden");
    fb.textContent = "Đang kiểm tra link và lấy thông tin video / ảnh...";

    try {
      const data = await api("/api/links/resolve", {
        method: "POST",
        body: JSON.stringify({ text, include_album: includeAlbum }),
      });

      state.resolvedVideos = data.items || [];
      state.resolvedSelected = new Set(state.resolvedVideos.map((v) => `${v.chat_id}:${v.msg_id}`));

      const vCount = data.video_count ?? state.resolvedVideos.filter((x) => x.media_type !== "photo").length;
      const pCount = data.photo_count ?? state.resolvedVideos.filter((x) => x.media_type === "photo").length;
      const nonMedia = data.non_media_count ?? data.non_video_count ?? 0;
      const msgs = [
        `Tìm thấy <strong>${state.resolvedVideos.length}</strong> mục (${vCount} video, ${pCount} ảnh).`,
      ];
      if (nonMedia > 0) {
        msgs.push(`Bỏ qua ${nonMedia} tin nhắn không phải video/ảnh.`);
      }
      if (data.errors && data.errors.length) {
        msgs.push(`<br/><span style="color:var(--danger)">${data.errors.map(escapeHtml).join("<br/>")}</span>`);
      }
      fb.innerHTML = msgs.join(" ");

      $("#resolvedResultsBar").classList.toggle("hidden", state.resolvedVideos.length === 0);
      $("#resolvedSummary").textContent = `Đã sẵn sàng ${state.resolvedVideos.length} mục (${vCount} video, ${pCount} ảnh)`;
      renderMediaGrid($("#resolvedGrid"), state.resolvedVideos, state.resolvedSelected, "links", updateLinksSelectedButton);
      updateLinksSelectedButton();

      if (downloadAllImmediately && state.resolvedVideos.length > 0) {
        await enqueueVideos(state.resolvedVideos);
        switchTab("queue");
      }
    } catch (err) {
      fb.innerHTML = `<span style="color:var(--danger)">${escapeHtml(err.message)}</span>`;
    }
  }

  function bindLinksEvents() {
    $("#resolveLinksBtn").addEventListener("click", () => resolveLinks(false));
    $("#resolveAndDownloadBtn").addEventListener("click", () => resolveLinks(true));

    $("#selectAllLinksBtn").addEventListener("click", () => {
      const allSelected =
        state.resolvedVideos.length > 0 &&
        state.resolvedVideos.every((v) => state.resolvedSelected.has(`${v.chat_id}:${v.msg_id}`));
      if (allSelected) {
        state.resolvedSelected.clear();
      } else {
        state.resolvedVideos.forEach((v) => state.resolvedSelected.add(`${v.chat_id}:${v.msg_id}`));
      }
      syncGridSelectionClasses($("#resolvedGrid"), state.resolvedSelected);
      updateLinksSelectedButton();
    });

    $("#downloadSelectedLinksBtn").addEventListener("click", async () => {
      const chosen = state.resolvedVideos.filter((v) => state.resolvedSelected.has(`${v.chat_id}:${v.msg_id}`));
      await enqueueVideos(chosen);
    });
  }

  // --- Lightbox Preview ---

  let previewRenderSeq = 0;
  const prefetchedPreviewUrls = new Set();

  function prefetchAdjacentPreview(list, index) {
    for (const offset of [1, -1]) {
      const nb = list[index + offset];
      if (!nb) continue;
      if (nb.media_type === "photo") {
        const url = `/api/chats/${nb.chat_id}/messages/${nb.msg_id}/preview`;
        if (!prefetchedPreviewUrls.has(url)) {
          prefetchedPreviewUrls.add(url);
          const pre = new Image();
          pre.src = url;
        }
      } else if (nb.has_thumb) {
        const tUrl = `/api/chats/${nb.chat_id}/messages/${nb.msg_id}/thumb`;
        if (!prefetchedPreviewUrls.has(tUrl)) {
          prefetchedPreviewUrls.add(tUrl);
          const pre = new Image();
          pre.src = tUrl;
        }
      }
    }
  }

  function stopPreviewVideo() {
    const vid = $("#previewVideo");
    vid.onloadedmetadata = null;
    vid.onloadeddata = null;
    vid.oncanplay = null;
    vid.onplay = null;
    vid.onplaying = null;
    vid.onerror = null;
    vid.pause();
    vid.removeAttribute("src");
    vid.removeAttribute("poster");
    vid.load();
  }

  function updatePreviewSelectButton(item) {
    const set = state.preview.source === "links" ? state.resolvedSelected : state.browseSelected;
    const key = `${item.chat_id}:${item.msg_id}`;
    const selected = set.has(key);
    const btn = $("#previewSelectBtn");
    btn.textContent = selected ? "☑ Đã chọn" : "☐ Chọn";
    btn.classList.toggle("btn-primary", selected);
    btn.classList.toggle("btn-secondary", !selected);
  }

  function openPreview(list, index, source) {
    if (!list || !list.length || index < 0 || index >= list.length) return;
    state.preview = { list, index, source };
    $("#previewModal").classList.remove("hidden");
    renderPreviewItem();
  }

  function closePreview() {
    previewRenderSeq += 1;
    stopPreviewVideo();
    $("#previewImage").removeAttribute("src");
    $("#previewImage").classList.remove("zoomed");
    $("#previewModal").classList.add("hidden");
  }

  function renderPreviewItem() {
    const { list, index } = state.preview;
    const item = list[index];
    if (!item) return;

    const renderToken = ++previewRenderSeq;
    stopPreviewVideo();
    const img = $("#previewImage");
    const vid = $("#previewVideo");
    const loader = $("#previewLoader");
    const errBox = $("#previewError");

    img.classList.add("hidden");
    img.classList.remove("zoomed");
    img.removeAttribute("src");
    vid.classList.add("hidden");
    errBox.classList.add("hidden");
    loader.classList.add("hidden");
    loader.textContent = "Đang tải bản xem trước...";

    const isPhoto = item.media_type === "photo";
    $("#previewCounter").textContent = `${index + 1} / ${list.length}`;
    $("#previewTypeBadge").textContent = isPhoto ? "🖼️ Ảnh" : "🎬 Video";
    $("#previewTitle").textContent = item.suggested_filename || `#${item.msg_id}`;
    $("#previewCaption").textContent = item.caption || "";

    const metaParts = [
      formatBytes(item.size),
      item.width && item.height ? `${item.width}×${item.height}` : "",
      !isPhoto && item.duration != null ? formatDuration(item.duration) : "",
      formatDate(item.date),
      `#${item.msg_id}`,
    ].filter(Boolean);
    $("#previewMeta").textContent = metaParts.join(" • ");

    $("#previewPrevBtn").disabled = index <= 0;
    $("#previewNextBtn").disabled = index >= list.length - 1;
    updatePreviewSelectButton(item);

    if (isPhoto) {
      const fullUrl = `/api/chats/${item.chat_id}/messages/${item.msg_id}/preview`;
      const thumbUrl = item.has_thumb ? `/api/chats/${item.chat_id}/messages/${item.msg_id}/thumb` : item.thumb_blur;
      if (thumbUrl) {
        img.src = thumbUrl;
        img.classList.remove("hidden");
      }
      loader.textContent = "Đang tải ảnh nét...";
      loader.classList.remove("hidden");
      const hi = new Image();
      hi.onload = () => {
        if (renderToken !== previewRenderSeq) return;
        img.src = fullUrl;
        img.classList.remove("hidden");
        loader.classList.add("hidden");
      };
      hi.onerror = () => {
        if (renderToken !== previewRenderSeq) return;
        loader.classList.add("hidden");
        if (!thumbUrl) {
          errBox.textContent = "Không tải được ảnh xem trước (hoặc ảnh gốc vượt quá 25MB). Bạn vẫn có thể bấm Tải về.";
          errBox.classList.remove("hidden");
        }
      };
      hi.src = fullUrl;
    } else {
      let compatFallback = false;
      const triggerCompatFallback = () => {
        if (renderToken !== previewRenderSeq) return;
        if (!compatFallback) {
          compatFallback = true;
          vid.pause();
          vid.classList.add("hidden");
          vid.removeAttribute("poster");
          loader.textContent = "Video gốc không tương thích trình phát (HEVC / sai Level) — đang chuyển luồng xem trước H.264...";
          loader.classList.remove("hidden");
          errBox.classList.add("hidden");
          vid.src = `/api/chats/${item.chat_id}/messages/${item.msg_id}/stream?compat=1`;
          vid.load();
          vid.play().catch(() => {});
        } else {
          loader.classList.add("hidden");
          vid.pause();
          vid.classList.add("hidden");
          errBox.textContent =
            "Không thể phát trực tiếp luồng xem trước của video này. Hãy bấm Tải về — tool sẽ tự động sửa về MP4 (H.264) xem đầy đủ hình và tiếng trên Windows.";
          errBox.classList.remove("hidden");
        }
      };

      const checkVideoOrFallback = () => {
        if (renderToken !== previewRenderSeq) return false;
        if (vid.videoWidth === 0 || vid.videoHeight === 0) {
          triggerCompatFallback();
          return false;
        }
        vid.classList.remove("hidden");
        loader.classList.add("hidden");
        errBox.classList.add("hidden");
        return true;
      };

      vid.preload = "auto";
      vid.classList.remove("hidden");
      vid.onloadedmetadata = () => checkVideoOrFallback();
      vid.onloadeddata = () => checkVideoOrFallback();
      vid.oncanplay = () => checkVideoOrFallback();
      vid.onplay = () => {
        if (renderToken !== previewRenderSeq) return;
        if (vid.readyState >= 1 && (vid.videoWidth === 0 || vid.videoHeight === 0)) {
          triggerCompatFallback();
        }
      };
      vid.onplaying = () => checkVideoOrFallback();
      vid.onerror = () => triggerCompatFallback();

      if (item.has_thumb) {
        vid.poster = `/api/chats/${item.chat_id}/messages/${item.msg_id}/thumb`;
      } else if (item.thumb_blur) {
        vid.poster = item.thumb_blur;
      }
      vid.src = `/api/chats/${item.chat_id}/messages/${item.msg_id}/stream`;
    }
    prefetchAdjacentPreview(list, index);
  }

  function bindPreviewEvents() {
    $("#closePreviewBtn").addEventListener("click", closePreview);
    $("#previewModal").addEventListener("click", (e) => {
      if (e.target === $("#previewModal")) closePreview();
    });

    $("#previewPrevBtn").addEventListener("click", () => {
      if (state.preview.index > 0) {
        state.preview.index -= 1;
        renderPreviewItem();
      }
    });

    $("#previewNextBtn").addEventListener("click", () => {
      if (state.preview.index < state.preview.list.length - 1) {
        state.preview.index += 1;
        renderPreviewItem();
      }
    });

    $("#previewImage").addEventListener("click", () => {
      $("#previewImage").classList.toggle("zoomed");
    });

    $("#previewSelectBtn").addEventListener("click", () => {
      const { list, index, source } = state.preview;
      const item = list[index];
      if (!item) return;
      const set = source === "links" ? state.resolvedSelected : state.browseSelected;
      const key = `${item.chat_id}:${item.msg_id}`;
      if (set.has(key)) set.delete(key);
      else set.add(key);

      updatePreviewSelectButton(item);
      if (source === "links") {
        syncGridSelectionClasses($("#resolvedGrid"), state.resolvedSelected);
        updateLinksSelectedButton();
      } else {
        syncGridSelectionClasses($("#videoGrid"), state.browseSelected);
        updateBrowseSelectedButton();
      }
    });

    $("#previewDownloadBtn").addEventListener("click", () => {
      const item = state.preview.list[state.preview.index];
      if (item) enqueueVideos([item]);
    });

    document.addEventListener("keydown", (e) => {
      if ($("#previewModal").classList.contains("hidden")) return;
      if (e.key === "Escape") {
        closePreview();
      } else if (e.key === "ArrowLeft" && state.preview.index > 0) {
        state.preview.index -= 1;
        renderPreviewItem();
      } else if (e.key === "ArrowRight" && state.preview.index < state.preview.list.length - 1) {
        state.preview.index += 1;
        renderPreviewItem();
      }
    });
  }

  // --- Downloads & SSE ---

  async function enqueueVideos(videos) {
    if (!videos.length) return;
    try {
      const res = await api("/api/downloads", {
        method: "POST",
        body: JSON.stringify({ items: videos, force: false }),
      });
      if (res.count > 0) {
        toast(`Đã thêm ${res.count} mục vào hàng đợi tải.`, "success");
      } else {
        toast("Các mục này đã có trong hàng đợi tải.", "info");
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadInitialDownloads() {
    const data = await api("/api/downloads");
    state.downloads = data.items || [];
    renderQueue();
  }

  function connectSSE() {
    disconnectSSE();
    const es = new EventSource("/api/downloads/events");
    es.addEventListener("snapshot", (ev) => {
      const data = JSON.parse(ev.data);
      state.downloads = data.items || [];
      renderQueue();
    });
    es.addEventListener("update", (ev) => {
      const data = JSON.parse(ev.data);
      if (!data.item) return;
      const idx = state.downloads.findIndex((it) => it.id === data.item.id);
      if (idx >= 0) {
        state.downloads[idx] = data.item;
      } else {
        state.downloads.push(data.item);
      }
      renderQueue();
    });
    state.eventSource = es;
  }

  function disconnectSSE() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  function renderQueue() {
    const active = state.downloads.filter(
      (it) => it.status === "queued" || it.status === "downloading" || it.status === "converting"
    );
    const done = state.downloads.filter((it) => it.status === "completed" || it.status === "skipped");
    const totalSpeed = state.downloads
      .filter((it) => it.status === "downloading")
      .reduce((acc, it) => acc + (it.speed_bps || 0), 0);

    $("#queueCountBadge").textContent = String(active.length);
    $("#statActive").textContent = String(active.length);
    $("#statSpeed").textContent = `${(totalSpeed / (1024 * 1024)).toFixed(2)} MB/s`;
    $("#statDone").textContent = String(done.length);

    const listEl = $("#queueList");
    if (!state.downloads.length) {
      listEl.innerHTML = `<div class="empty-state-lg">Chưa có video nào trong hàng đợi tải.</div>`;
      return;
    }

    const statusBadge = {
      queued: `<span class="badge badge-muted">Đang chờ</span>`,
      downloading: `<span class="badge badge-ok">Đang tải</span>`,
      converting: `<span class="badge badge-warn">Đang chuyển MP4</span>`,
      completed: `<span class="badge badge-ok">Hoàn tất</span>`,
      skipped: `<span class="badge badge-muted">Đã có sẵn</span>`,
      cancelled: `<span class="badge badge-warn">Đã hủy</span>`,
      failed: `<span class="badge badge-danger">Lỗi</span>`,
    };

    const ordered = [...state.downloads].reverse();
    listEl.innerHTML = ordered
      .map((it) => {
        const fillClass =
          it.status === "completed" || it.status === "skipped"
            ? "done"
            : it.status === "converting"
            ? "converting"
            : it.status === "failed"
            ? "failed"
            : "";
        const speedText = it.status === "downloading" ? `${(it.speed_bps / (1024 * 1024)).toFixed(2)} MB/s` : "";
        const etaText = it.status === "downloading" ? formatEta(it.eta_seconds) : "";
        const actions = [];
        if (it.status === "queued" || it.status === "downloading" || it.status === "converting") {
          actions.push(`<button class="btn btn-ghost btn-sm q-cancel" data-id="${it.id}">Hủy</button>`);
        }
        if (it.status === "failed" || it.status === "cancelled") {
          actions.push(`<button class="btn btn-secondary btn-sm q-retry" data-id="${it.id}">Thử lại</button>`);
        }
        if (it.status === "completed" || it.status === "skipped") {
          actions.push(`<button class="btn btn-secondary btn-sm q-open" data-path="${escapeHtml(it.file_path)}">Mở file</button>`);
        }
        actions.push(`<button class="btn btn-ghost btn-sm q-remove" data-id="${it.id}" title="Xóa khỏi danh sách">✕</button>`);

        return `
          <div class="queue-item">
            <div class="queue-item-top">
              <div>
                <div class="queue-filename">${it.media_type === "photo" ? "🖼️" : "🎬"} ${escapeHtml(it.filename)}</div>
                <div class="queue-chat">${escapeHtml(it.chat_title)}${it.msg_id ? " • #" + it.msg_id : ""}</div>
              </div>
              <div class="queue-item-controls">
                ${statusBadge[it.status] || ""}
                ${actions.join("")}
              </div>
            </div>
            <div class="progress-track">
              <div class="progress-fill ${fillClass}" style="width:${it.progress || 0}%"></div>
            </div>
            <div class="queue-item-bottom">
              <span>${formatBytes(it.downloaded_bytes)} / ${formatBytes(it.total_bytes)} (${(it.progress || 0).toFixed(1)}%)</span>
              <span>${[it.note || "", speedText, etaText ? "Còn " + etaText : "", it.error ? "Lỗi: " + it.error : ""].filter(Boolean).join(" • ")}</span>
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll(".q-cancel").forEach((b) =>
      b.addEventListener("click", () => api(`/api/downloads/${b.dataset.id}/cancel`, { method: "POST" }))
    );
    listEl.querySelectorAll(".q-retry").forEach((b) =>
      b.addEventListener("click", () => api(`/api/downloads/${b.dataset.id}/retry`, { method: "POST" }))
    );
    listEl.querySelectorAll(".q-remove").forEach((b) =>
      b.addEventListener("click", () => api(`/api/downloads/${b.dataset.id}`, { method: "DELETE" }))
    );
    listEl.querySelectorAll(".q-open").forEach((b) =>
      b.addEventListener("click", () => openFolder(b.dataset.path, true))
    );
  }

  function bindQueueEvents() {
    $("#fixExistingBtn").addEventListener("click", async () => {
      const btn = $("#fixExistingBtn");
      btn.disabled = true;
      try {
        const res = await api("/api/downloads/fix-existing", { method: "POST" });
        if (res.queued > 0) {
          toast(`Đã tìm thấy ${res.queued} video cần sửa codec và thêm vào hàng đợi.`, "success");
        } else {
          toast(`Tất cả ${res.scanned} video trong thư mục đã là MP4 (H.264) tương thích Windows!`, "info");
        }
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });
    $("#clearFinishedBtn").addEventListener("click", async () => {
      await api("/api/downloads/clear", { method: "POST" });
    });
    $("#openQueueFolderBtn").addEventListener("click", () => openFolder(null, false));
    $("#openFolderTopBtn").addEventListener("click", () => openFolder(null, false));
  }

  async function openFolder(path, selectFile) {
    try {
      await api("/api/system/open-folder", {
        method: "POST",
        body: JSON.stringify({ path, select_file: selectFile }),
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // --- Settings Modal ---

  async function openSettings() {
    const data = await api("/api/settings");
    state.settings = data.settings;
    $("#downloadDirInput").value = data.settings.download_dir;
    $("#maxConcurrentInput").value = String(data.settings.max_concurrent);
    $("#organizeByChatInput").checked = Boolean(data.settings.organize_by_chat);
    $("#defaultIncludeAlbumInput").checked = Boolean(data.settings.include_album);
    $("#ensureH264Input").checked = data.settings.ensure_h264_mp4 !== false;
    $("#linksIncludeAlbum").checked = Boolean(data.settings.include_album);

    $("#presetDirs").innerHTML = (data.presets || [])
      .map((p) => `<button type="button" class="chip" data-path="${escapeHtml(p.path)}">${escapeHtml(p.label)}</button>`)
      .join("");
    $("#presetDirs")
      .querySelectorAll(".chip")
      .forEach((c) => c.addEventListener("click", () => ($("#downloadDirInput").value = c.dataset.path)));

    $("#settingsFeedback").classList.add("hidden");
    $("#settingsModal").classList.remove("hidden");
  }

  function closeSettings() {
    $("#settingsModal").classList.add("hidden");
  }

  function getNativeBridge() {
    try {
      if (window.pywebview && window.pywebview.api) return window.pywebview.api;
      if (window.parent && window.parent !== window && window.parent.pywebview && window.parent.pywebview.api) {
        return window.parent.pywebview.api;
      }
    } catch (_e) {}
    return null;
  }

  function bindSettingsEvents() {
    const revealDesktopPicker = () => {
      const bridge = getNativeBridge();
      if (bridge && bridge.pick_folder) {
        $("#pickFolderBtn").classList.remove("hidden");
      }
    };
    revealDesktopPicker();
    window.addEventListener("pywebviewready", revealDesktopPicker);
    try {
      window.parent?.addEventListener("pywebviewready", revealDesktopPicker);
    } catch (_e) {}

    $("#pickFolderBtn").addEventListener("click", async () => {
      const bridge = getNativeBridge();
      if (!(bridge && bridge.pick_folder)) return;
      try {
        const chosen = await bridge.pick_folder($("#downloadDirInput").value || "");
        if (chosen) {
          $("#downloadDirInput").value = chosen;
        }
      } catch (err) {
        toast("Không mở được hộp thoại chọn thư mục.", "error");
      }
    });

    document.addEventListener("click", (e) => {
      const link = e.target.closest("a.external-link");
      if (!link) return;
      const bridge = getNativeBridge();
      if (bridge && bridge.open_external) {
        e.preventDefault();
        bridge.open_external(link.href);
      }
    });

    $("#settingsBtn").addEventListener("click", openSettings);
    $("#closeSettingsBtn").addEventListener("click", closeSettings);
    $("#cancelSettingsBtn").addEventListener("click", closeSettings);
    $("#settingsModal").addEventListener("click", (e) => {
      if (e.target === $("#settingsModal")) closeSettings();
    });

    $("#settingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("#settingsFeedback").classList.add("hidden");
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify({
            download_dir: $("#downloadDirInput").value.trim(),
            max_concurrent: Number($("#maxConcurrentInput").value),
            organize_by_chat: $("#organizeByChatInput").checked,
            include_album: $("#defaultIncludeAlbumInput").checked,
            ensure_h264_mp4: $("#ensureH264Input").checked,
          }),
        });
        $("#linksIncludeAlbum").checked = Boolean(res.settings.include_album);
        closeSettings();
        toast("Đã lưu cài đặt.", "success");
      } catch (err) {
        const fb = $("#settingsFeedback");
        fb.textContent = err.message;
        fb.classList.remove("hidden");
      }
    });
  }

  // --- Boot ---

  async function init() {
    bindAuthEvents();
    bindTabs();
    bindBrowseEvents();
    bindLinksEvents();
    bindPreviewEvents();
    bindQueueEvents();
    bindSettingsEvents();
    try {
      const settingsData = await api("/api/settings");
      $("#linksIncludeAlbum").checked = Boolean(settingsData.settings.include_album);
    } catch {
      // ignore initial settings read failure
    }
    await refreshAuthStatus();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
