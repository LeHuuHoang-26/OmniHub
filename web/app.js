(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    activeTab: "lumiscan",
    theme: "light",
    loadedIframes: { lumiscan: false, telegram: false },
    fbPollTimer: null,
    compPollTimer: null,
    statusTimer: null,
    fbPreviews: [],
    fbPreviewReqId: 0,
    fbLightbox: { slides: [], index: 0 },
    lastGpu: null,
    sysConfigHydrated: false,
    lastFbTasksSig: "",
    lastCompJobsSig: "",
    bots: [],
    selectedBotLogId: "",
    lastBotsSig: "",
    busyBotIds: new Set(),
    botSubmitting: false,
  };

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
    document.documentElement.setAttribute("data-theme", clean);
    const icon = $("#railThemeIcon");
    const label = $("#railThemeLabel");
    if (icon) icon.innerHTML = clean === "dark" ? "&#9790;" : "&#9728;";
    if (label) label.textContent = clean === "dark" ? "Ca cao tối" : "Kem sáng";

    syncIframeTheme($("#frameLumiscan"), clean);
    syncIframeTheme($("#frameTelegram"), clean);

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

  function nativeApi() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, type = "info") {
    const box = $("#hubToast");
    const el = document.createElement("div");
    el.className = `hub-toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => el.remove(), 3400);
  }

  async function reqJson(url, opts = {}) {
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

  function switchTab(tab) {
    const valid = ["lumiscan", "telegram", "facebook", "extension", "bot", "system"];
    if (!valid.includes(tab)) tab = "lumiscan";
    const prevTab = state.activeTab;
    if (prevTab === "telegram" && tab !== "telegram") {
      try {
        $("#frameTelegram")?.contentWindow?.postMessage({ type: "omnihub-tab-hidden" }, "*");
      } catch (_e) {}
    }
    if (prevTab === "facebook" && tab !== "facebook") {
      const fbVid = $("#fbLbVideo");
      if (fbVid && !fbVid.paused) fbVid.pause();
    }
    state.activeTab = tab;

    const shell = $("#hubShell");
    if (shell) shell.setAttribute("data-active-tab", tab);

    $$(".rail-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    $$(".hub-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tab}`));

    // Lazy-load heavy module iframes only on first activation
    if (tab === "lumiscan" && !state.loadedIframes.lumiscan) {
      const fr = $("#frameLumiscan");
      fr.src = fr.dataset.src;
      state.loadedIframes.lumiscan = true;
    }
    if (tab === "telegram" && !state.loadedIframes.telegram) {
      const fr = $("#frameTelegram");
      fr.src = fr.dataset.src;
      state.loadedIframes.telegram = true;
    }

    if (tab === "facebook") refreshFacebookTasks();
    if (tab === "extension") refreshCompanion();
    if (tab === "bot") {
      refreshBots(true);
      refreshBotLogs();
    }
    if (tab === "system") {
      refreshTelemetry(true, true);
      refreshLogs();
    }
  }

  // ================= STATUS BAR & TELEMETRY =================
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
      if (state.activeTab === "system") {
        renderSystemPanel(t, forceConfig);
      }
      return t;
    } catch (_e) {
      return null;
    }
  }

  function renderSystemPanel(t, forceConfig = false) {
    if (t.gpu) state.lastGpu = t.gpu;
    const gpu = t.gpu || state.lastGpu || {};
    const gpuVal = gpu.available ? `${gpu.free_mb} / ${gpu.total_mb} MB` : "N/A";
    const gpuSub = gpu.available ? gpu.name : "Chưa đo";

    $("#sysTelemetryCards").innerHTML = `
      <div class="tel-card">
        <div class="tel-label">Core Daemon</div>
        <div class="tel-val">${t.daemon.ram_mb} MB</div>
        <div class="tel-sub">PID ${t.daemon.pid}</div>
      </div>
      <div class="tel-card">
        <div class="tel-label">UI PyWebView</div>
        <div class="tel-val">${t.ui.ram_mb} MB</div>
        <div class="tel-sub">${t.ui.running ? `PID ${t.ui.pid}` : "Đã đóng"}</div>
      </div>
      <div class="tel-card">
        <div class="tel-label">OCR Worker</div>
        <div class="tel-val">${t.ocr.running ? `${t.ocr.ram_mb} MB` : "0 MB"}</div>
        <div class="tel-sub">${t.ocr.running ? `Rảnh ${t.ocr.idle_sec}s` : "Ngủ"}</div>
      </div>
      <div class="tel-card">
        <div class="tel-label">GPU VRAM trống</div>
        <div class="tel-val">${esc(gpuVal)}</div>
        <div class="tel-sub">${esc(gpuSub)}</div>
      </div>
    `;

    const c = t.config || {};
    if (forceConfig || !state.sysConfigHydrated) {
      const cfgFields = [
        ["#cfgMaxDl", c.max_downloads ?? 2],
        ["#cfgMaxFf", c.max_ffmpeg ?? 1],
        ["#cfgOcrTtl", c.ocr_ttl_sec ?? 180],
        ["#cfgAiTtl", c.ai_ttl_sec ?? 180],
        ["#cfgTgIdle", c.tg_idle_sec ?? 480],
        ["#cfgCacheMb", c.thumb_cache_max_mb ?? 100],
        ["#cfgVramGuard", c.ai_vram_guard_mb ?? 2200],
        ["#cfgCpuThreads", c.ai_cpu_threads ?? 4],
      ];
      cfgFields.forEach(([sel, val]) => {
        const el = $(sel);
        if (el && document.activeElement !== el) el.value = val;
      });
      state.sysConfigHydrated = true;
    }

    const ai = t.ai || {};
    const modelName = ai.model_path ? ai.model_path.split(/[\\/]/).pop() : "Chưa có";
    $("#aiSetupStatus").innerHTML = `
      <div class="kv-row"><span>Trạng thái</span><span>${ai.running ? `${ai.mode?.toUpperCase()} · ${ai.ram_mb} MB` : "Ngủ"}</span></div>
      <div class="kv-row"><span>llama-server</span><span>${ai.binary_found ? "Sẵn sàng" : "Chưa có"}</span></div>
      <div class="kv-row"><span>Model</span><span>${esc(modelName)}</span></div>
      <div class="kv-row"><span>Cache Telegram</span><span>${t.storage.tg_cache_mb} / ${t.storage.tg_cache_max_mb} MB</span></div>
    `;
  }

  async function refreshLogs() {
    try {
      const res = await reqJson("/api/hub/logs?lines=80");
      $("#sysLogViewer").textContent = res.text || "(Chưa có log)";
    } catch (err) {
      $("#sysLogViewer").textContent = `Lỗi tải log: ${err.message}`;
    }
  }

  // ================= FACEBOOK MODULE =================
  function formatFbDuration(seconds) {
    if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
    const s = Math.floor(seconds);
    const hrs = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const secs = s % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(secs)}` : `${mins}:${pad(secs)}`;
  }

  function buildFbLightboxSlides(items) {
    const slides = [];
    items.forEach((item) => {
      if (item.has_video && item.video_proxy_url) {
        slides.push({
          type: "video",
          url: item.url,
          title: item.title || item.url,
          desc: item.description || "",
          poster: item.thumb_proxy_url || "",
          src: item.video_proxy_url,
        });
      } else if (item.photo_proxy_urls && item.photo_proxy_urls.length > 0) {
        item.photo_proxy_urls.forEach((pUrl, pIdx) => {
          slides.push({
            type: "photo",
            url: item.url,
            title: item.photo_proxy_urls.length > 1 ? `${item.title || "Ảnh"} (${pIdx + 1}/${item.photo_proxy_urls.length})` : (item.title || item.url),
            desc: item.description || "",
            thumb: pIdx === 0 ? (item.thumb_proxy_url || pUrl) : pUrl,
            src: pUrl,
          });
        });
      } else if (item.thumb_proxy_url) {
        slides.push({
          type: "photo",
          url: item.url,
          title: item.title || item.url,
          desc: item.description || "",
          thumb: item.thumb_proxy_url,
          src: item.thumb_proxy_url,
        });
      }
    });
    return slides;
  }

  function renderFbPreviewsSkeleton(count) {
    const card = $("#fbPreviewCard");
    const grid = $("#fbPreviewGrid");
    const st = $("#fbPreviewStatus");
    card.classList.remove("hidden");
    $("#fbPreviewCount").textContent = String(count);
    st.textContent = "Đang tải bản xem trước...";
    st.classList.remove("hidden");
    grid.innerHTML = Array.from({ length: Math.min(count, 8) })
      .map(
        () => `
          <article class="fb-preview-card">
            <div class="fb-thumb-wrap skeleton"></div>
            <div class="fb-preview-body">
              <div class="fb-preview-title">Đang phân tích liên kết...</div>
            </div>
          </article>
        `
      )
      .join("");
  }

  function renderFbPreviews() {
    const card = $("#fbPreviewCard");
    const grid = $("#fbPreviewGrid");
    const st = $("#fbPreviewStatus");
    const items = state.fbPreviews || [];

    if (!items.length) {
      card.classList.add("hidden");
      grid.innerHTML = "";
      st.classList.add("hidden");
      return;
    }

    card.classList.remove("hidden");
    $("#fbPreviewCount").textContent = String(items.length);
    st.classList.add("hidden");

    grid.innerHTML = items
      .map((item, idx) => {
        const isVideo = item.media_type === "video" || item.has_video;
        const dur = isVideo ? formatFbDuration(item.duration) : "";
        const badgeText = isVideo
          ? dur || "Video"
          : item.photo_count > 1
          ? `${item.photo_count} ảnh`
          : "Ảnh";
        const thumbHtml = item.thumb_proxy_url
          ? `<img loading="${idx < 8 ? "eager" : "lazy"}" decoding="async" src="${esc(item.thumb_proxy_url)}" alt="" onload="this.classList.add('loaded')" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'fb-thumb-placeholder',textContent:'${isVideo ? "🎬" : "🖼️"}'}))" />`
          : `<div class="fb-thumb-placeholder">${isVideo ? "🎬" : "🖼️"}</div>`;
        const canOpen = Boolean(item.video_proxy_url || (item.photo_proxy_urls && item.photo_proxy_urls.length) || item.thumb_proxy_url);

        return `
          <article class="fb-preview-card" data-idx="${idx}">
            <div class="fb-thumb-wrap" data-idx="${idx}">
              ${thumbHtml}
              <span class="fb-kind-badge">${esc(badgeText)}</span>
            </div>
            <div class="fb-preview-body">
              <div class="fb-preview-title" title="${esc(item.title || item.url)}">${esc(item.title || item.url)}</div>
              ${item.error ? `<div class="fb-preview-err">${esc(item.error)}</div>` : ""}
              <div class="fb-preview-actions">
                <button type="button" class="btn btn-secondary btn-sm fb-pv-open" data-idx="${idx}" ${canOpen ? "" : "disabled"}>Xem</button>
                <button type="button" class="btn btn-primary btn-sm fb-pv-dl" data-idx="${idx}">Tải</button>
                <button type="button" class="btn btn-ghost btn-sm fb-pv-rm" data-idx="${idx}">&times;</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    grid.querySelectorAll(".fb-thumb-wrap img").forEach((imgEl) => {
      if (imgEl.complete && imgEl.naturalWidth > 0) imgEl.classList.add("loaded");
    });
    grid.querySelectorAll(".fb-thumb-wrap, .fb-pv-open").forEach((el) =>
      el.addEventListener("click", () => {
        const idx = Number(el.dataset.idx);
        openFbLightboxForItem(idx);
      })
    );
    grid.querySelectorAll(".fb-pv-dl").forEach((el) =>
      el.addEventListener("click", async () => {
        const item = state.fbPreviews[Number(el.dataset.idx)];
        if (item) await enqueueFacebookText(item.url);
      })
    );
    grid.querySelectorAll(".fb-pv-rm").forEach((el) =>
      el.addEventListener("click", () => {
        const idx = Number(el.dataset.idx);
        state.fbPreviews.splice(idx, 1);
        renderFbPreviews();
      })
    );
  }

  let fbLbSeq = 0;

  function stopFbLightboxVideo() {
    const vid = $("#fbLbVideo");
    vid.onloadedmetadata = null;
    vid.oncanplay = null;
    vid.onerror = null;
    vid.pause();
    vid.removeAttribute("src");
    vid.removeAttribute("poster");
    vid.load();
  }

  function openFbLightboxForItem(itemIdx) {
    const item = state.fbPreviews[itemIdx];
    if (!item) return;
    const slides = buildFbLightboxSlides(state.fbPreviews);
    if (!slides.length) {
      toast("Không có ảnh hoặc luồng video để xem trước.", "info");
      return;
    }
    const targetIdx = Math.max(0, slides.findIndex((s) => s.url === item.url));
    state.fbLightbox = { slides, index: targetIdx };
    $("#fbLightbox").classList.remove("hidden");
    renderFbLightboxSlide();
  }

  function closeFbLightbox() {
    fbLbSeq += 1;
    stopFbLightboxVideo();
    $("#fbLbImg").removeAttribute("src");
    $("#fbLightbox").classList.add("hidden");
  }

  function renderFbLightboxSlide() {
    const { slides, index } = state.fbLightbox;
    const slide = slides[index];
    if (!slide) return;

    const token = ++fbLbSeq;
    stopFbLightboxVideo();
    const img = $("#fbLbImg");
    const vid = $("#fbLbVideo");
    const loader = $("#fbLbLoader");
    const err = $("#fbLbError");

    img.classList.add("hidden");
    img.removeAttribute("src");
    vid.classList.add("hidden");
    loader.classList.add("hidden");
    err.classList.add("hidden");

    $("#fbLbCounter").textContent = `${index + 1} / ${slides.length}`;
    $("#fbLbTitle").textContent = slide.title || "Xem trước";
    $("#fbLbDesc").textContent = slide.desc || slide.url || "";
    $("#fbLbPrevBtn").disabled = index <= 0;
    $("#fbLbNextBtn").disabled = index >= slides.length - 1;

    if (slide.type === "video") {
      if (slide.poster) vid.poster = slide.poster;
      vid.preload = "auto";
      vid.classList.remove("hidden");
      loader.textContent = "Đang kết nối luồng video...";
      loader.classList.remove("hidden");
      vid.onloadedmetadata = () => {
        if (token !== fbLbSeq) return;
        loader.classList.add("hidden");
      };
      vid.oncanplay = () => {
        if (token !== fbLbSeq) return;
        loader.classList.add("hidden");
      };
      vid.onerror = () => {
        if (token !== fbLbSeq) return;
        loader.classList.add("hidden");
        vid.classList.add("hidden");
        if (slide.poster) {
          img.src = slide.poster;
          img.classList.remove("hidden");
        } else {
          err.textContent = "Không phát được luồng video trực tiếp. Hãy bấm Tải ngay.";
          err.classList.remove("hidden");
        }
      };
      vid.src = slide.src;
    } else {
      const thumbFirst = slide.thumb && slide.thumb !== slide.src ? slide.thumb : "";
      if (thumbFirst) {
        img.src = thumbFirst;
        img.classList.remove("hidden");
      }
      loader.textContent = "Đang tải ảnh...";
      loader.classList.remove("hidden");
      const hi = new Image();
      hi.onload = () => {
        if (token !== fbLbSeq) return;
        img.src = slide.src;
        img.classList.remove("hidden");
        loader.classList.add("hidden");
      };
      hi.onerror = () => {
        if (token !== fbLbSeq) return;
        loader.classList.add("hidden");
        if (!thumbFirst) {
          err.textContent = "Không tải được ảnh xem trước.";
          err.classList.remove("hidden");
        }
      };
      hi.src = slide.src;
    }
  }

  async function runFacebookPreview(rawText, silentEmpty = false) {
    const clean = (rawText ?? $("#fbUrlInput").value ?? "").trim();
    if (!clean) {
      if (!silentEmpty) toast("Vui lòng dán ít nhất 1 đường dẫn Facebook.", "err");
      return;
    }
    const urlMatches = clean.match(/https?:\/\/[^\s]+/gi) || [];
    if (!urlMatches.length) {
      if (!silentEmpty) toast("Không tìm thấy đường dẫn Facebook hợp lệ.", "err");
      return;
    }

    const reqId = ++state.fbPreviewReqId;
    renderFbPreviewsSkeleton(urlMatches.length);
    try {
      const res = await reqJson("/api/fb/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: clean }),
      });
      if (reqId !== state.fbPreviewReqId) return;
      state.fbPreviews = res.items || [];
      renderFbPreviews();
    } catch (err) {
      if (reqId !== state.fbPreviewReqId) return;
      state.fbPreviews = [];
      renderFbPreviews();
      if (!silentEmpty) toast(err.message, "err");
    }
  }

  async function enqueueFacebookText(text) {
    const clean = (text || "").trim();
    if (!clean) {
      toast("Vui lòng dán ít nhất 1 đường dẫn Facebook.", "err");
      return null;
    }
    try {
      const res = await reqJson("/api/fb/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: clean, quality: $("#fbQualitySelect").value }),
      });
      toast(`Đã thêm ${res.count} tác vụ Facebook vào hàng đợi!`, "ok");
      refreshFacebookTasks();
      return res;
    } catch (err) {
      toast(err.message, "err");
      return null;
    }
  }

  async function loadFacebookSettings() {
    try {
      const res = await reqJson("/api/fb/settings");
      const s = res.settings || {};
      $("#fbDirInput").value = s.download_dir || "";
      $("#fbQualitySelect").value = s.quality || "best";
      $("#fbCookiesInput").value = s.cookies_file || "";
    } catch (_e) {}
  }

  async function refreshFacebookTasks() {
    try {
      const res = await reqJson("/api/fb/tasks");
      const items = res.items || [];
      const sig = JSON.stringify(items);
      if (sig === state.lastFbTasksSig) return;
      state.lastFbTasksSig = sig;
      const box = $("#fbTasksList");
      if (!items.length) {
        box.innerHTML = '<div class="empty-msg">Chưa có tác vụ tải Facebook nào.</div>';
        return;
      }
      box.innerHTML = items
        .map((t) => {
          const cls = t.status === "completed" ? "ok" : t.status === "failed" ? "err" : t.status === "downloading" ? "run" : "";
          const firstFile = (t.output_files && t.output_files[0]) || "";
          return `
            <div class="task-row">
              <div class="task-info">
                <div class="task-title">${esc(t.title || t.url)}</div>
                <div class="task-sub">${esc(t.media_kind)} · ${esc(t.quality)} · ${esc(t.progress_text)}${t.error ? ` — ${esc(t.error)}` : ""}</div>
              </div>
              <div class="task-actions">
                <span class="badge ${cls}">${esc(t.status)}</span>
                ${firstFile ? `<button class="btn btn-ghost btn-sm fb-open-file" data-path="${esc(firstFile)}">Mở</button>` : ""}
                ${t.status === "downloading" || t.status === "pending" ? `<button class="btn btn-danger btn-sm fb-cancel" data-id="${esc(t.task_id)}">Hủy</button>` : `<button class="btn btn-ghost btn-sm fb-del" data-id="${esc(t.task_id)}">Xóa</button>`}
              </div>
            </div>
          `;
        })
        .join("");

      box.querySelectorAll(".fb-open-file").forEach((b) =>
        b.addEventListener("click", () =>
          reqJson("/api/fb/open-folder", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: b.dataset.path, select_file: true }),
          })
        )
      );
      box.querySelectorAll(".fb-cancel").forEach((b) =>
        b.addEventListener("click", async () => {
          await reqJson(`/api/fb/tasks/${encodeURIComponent(b.dataset.id)}/cancel`, { method: "POST" });
          refreshFacebookTasks();
        })
      );
      box.querySelectorAll(".fb-del").forEach((b) =>
        b.addEventListener("click", async () => {
          await reqJson(`/api/fb/tasks/${encodeURIComponent(b.dataset.id)}`, { method: "DELETE" });
          refreshFacebookTasks();
        })
      );
    } catch (_e) {}
  }

  // ================= COMPANION MODULE =================
  async function refreshCompanion() {
    try {
      const st = await reqJson("/api/companion/status");
      const toggleBtn = $("#compToggleBtn");
      toggleBtn.textContent = st.running ? "Tạm dừng Companion" : "Bật Companion :17892";
      toggleBtn.className = st.running ? "btn btn-danger" : "btn btn-primary";

      $("#compStatusDetail").innerHTML = `
        <div class="kv-row"><span>Trạng thái cổng :${st.port}</span><span>${st.running ? "Đang chạy ẩn" : "Đã tắt"}</span></div>
        <div class="kv-row"><span>FFmpeg</span><span>${st.ffmpeg ? "Sẵn sàng" : "Không thấy"}</span></div>
        <div class="kv-row"><span>yt-dlp</span><span>${st.ytdlp ? esc(st.ytdlp_version || "Sẵn sàng") : "Không thấy"}</span></div>
        <div class="kv-row"><span>Deno JS Runtime</span><span>${st.deno ? "Sẵn sàng" : "Không thấy"}</span></div>
        <div class="kv-row"><span>Đang xử lý</span><span>${st.active_jobs || 0} / ${st.total_jobs || 0} job</span></div>
      `;
      if (!$("#compDirInput").matches(":focus")) {
        $("#compDirInput").value = st.output_dir || "";
      }

      const jobsRes = await reqJson("/api/companion/jobs");
      const jobs = jobsRes.items || [];
      const jobsSig = JSON.stringify(jobs);
      if (jobsSig === state.lastCompJobsSig) return;
      state.lastCompJobsSig = jobsSig;
      const box = $("#compJobsList");
      if (!jobs.length) {
        box.innerHTML = '<div class="empty-msg">Chưa có tác vụ nào từ extension.</div>';
        return;
      }
      box.innerHTML = jobs
        .map((j) => {
          const cls = j.status === "done" ? "ok" : j.status === "error" ? "err" : j.status === "running" ? "run" : "";
          return `
            <div class="task-row">
              <div class="task-info">
                <div class="task-title">${esc(j.filename || j.url || j.id)}</div>
                <div class="task-sub">${esc(j.format || "")} · ${esc(j.progress || 0)}% · ${esc(j.message || "")}${j.error ? ` — ${esc(j.error)}` : ""}</div>
              </div>
              <div class="task-actions">
                <span class="badge ${cls}">${esc(j.status)}</span>
                ${j.status === "running" || j.status === "queued" ? `<button class="btn btn-danger btn-sm comp-cancel" data-id="${esc(j.id)}">Hủy</button>` : ""}
              </div>
            </div>
          `;
        })
        .join("");

      box.querySelectorAll(".comp-cancel").forEach((b) =>
        b.addEventListener("click", async () => {
          await reqJson(`/api/companion/jobs/${encodeURIComponent(b.dataset.id)}/cancel`, { method: "POST" });
          refreshCompanion();
        })
      );
    } catch (_e) {}
  }

  // ================= BOT RUNNER MODULE =================
  function formatUptime(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}p ${s % 60}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${m % 60}p`;
  }

  function getExtBadge(filePath) {
    const clean = String(filePath || "").trim();
    const dot = clean.lastIndexOf(".");
    if (dot < 0 || dot === clean.length - 1) return "APP";
    return clean.slice(dot + 1).toUpperCase().slice(0, 5);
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

  async function refreshBots(forceRender = false) {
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
          tileEl.querySelectorAll(".bot-start, .bot-stop, .bot-restart, .bot-del").forEach((btn) => {
            btn.disabled = true;
          });
        }
        try {
          await fn();
        } finally {
          state.busyBotIds.delete(botId);
          await refreshBots(true);
          await refreshBotLogs();
          refreshTelemetry(false);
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

  // ================= EVENT BINDINGS =================
  function revealNativePickers() {
    const nat = nativeApi();
    const botGrid = $("#botLaunchGrid");
    if (botGrid) botGrid.classList.toggle("no-picker", !(nat && nat.pick_files));
    if (!nat) return;
    if (nat.pick_folder) {
      $("#fbPickDirBtn").classList.remove("hidden");
      $("#compPickDirBtn").classList.remove("hidden");
    }
    if (nat.pick_files) {
      $("#fbPickCookiesBtn").classList.remove("hidden");
      $("#botPickFileBtn").classList.remove("hidden");
    }
  }

  function bindEvents() {
    $$(".rail-btn").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));

    const handleReleaseRam = async () => {
      try {
        const res = await reqJson("/api/hub/release-ram", { method: "POST" });
        toast(`Đã giải phóng RAM (${res.before_daemon_mb} → ${res.after_daemon_mb} MB).`, "ok");
        refreshTelemetry(false);
      } catch (err) {
        toast(`Lỗi giải phóng RAM: ${err.message}`, "err");
      }
    };
    $("#sbReleaseBtn").addEventListener("click", handleReleaseRam);
    $("#sysReleaseRamBtn").addEventListener("click", handleReleaseRam);
    $("#sbBotPill").addEventListener("click", () => switchTab("bot"));

    // Facebook actions
    let fbPasteTimer = null;
    const scheduleAutoPreview = () => {
      clearTimeout(fbPasteTimer);
      fbPasteTimer = setTimeout(() => {
        const val = ($("#fbUrlInput").value || "").trim();
        if (/https?:\/\/.*(facebook\.com|fb\.watch|fb\.com|fbcdn\.net)/i.test(val)) {
          runFacebookPreview(val, true);
        }
      }, 320);
    };

    $("#fbUrlInput").addEventListener("paste", scheduleAutoPreview);

    $("#fbPasteBtn").addEventListener("click", async () => {
      try {
        const txt = await navigator.clipboard.readText();
        if (txt) {
          const inp = $("#fbUrlInput");
          inp.value = inp.value.trim() ? `${inp.value.trim()}\n${txt}` : txt;
          scheduleAutoPreview();
        }
      } catch (_e) {
        toast("Trình duyệt chặn đọc clipboard, hãy nhấn Ctrl+V trực tiếp vào ô nhập.", "info");
      }
    });

    $("#fbPreviewBtn").addEventListener("click", () => runFacebookPreview(null, false));

    $("#fbDownloadBtn").addEventListener("click", async () => {
      const text = ($("#fbUrlInput").value || "").trim();
      const res = await enqueueFacebookText(text);
      if (res) {
        $("#fbUrlInput").value = "";
      }
    });

    $("#fbDownloadPreviewAllBtn").addEventListener("click", async () => {
      const urls = (state.fbPreviews || []).map((it) => it.url).filter(Boolean);
      if (!urls.length) return;
      await enqueueFacebookText(urls.join("\n"));
    });

    $("#fbClearPreviewBtn").addEventListener("click", () => {
      state.fbPreviewReqId += 1;
      state.fbPreviews = [];
      renderFbPreviews();
    });

    $("#fbLbCloseBtn").addEventListener("click", closeFbLightbox);
    $("#fbLightbox").addEventListener("click", (e) => {
      if (e.target === $("#fbLightbox")) closeFbLightbox();
    });
    $("#fbLbPrevBtn").addEventListener("click", () => {
      if (state.fbLightbox.index > 0) {
        state.fbLightbox.index -= 1;
        renderFbLightboxSlide();
      }
    });
    $("#fbLbNextBtn").addEventListener("click", () => {
      if (state.fbLightbox.index < state.fbLightbox.slides.length - 1) {
        state.fbLightbox.index += 1;
        renderFbLightboxSlide();
      }
    });
    $("#fbLbDownloadBtn").addEventListener("click", async () => {
      const slide = state.fbLightbox.slides[state.fbLightbox.index];
      if (slide?.url) await enqueueFacebookText(slide.url);
    });
    document.addEventListener("keydown", (e) => {
      if ($("#fbLightbox").classList.contains("hidden")) return;
      if (e.key === "Escape") closeFbLightbox();
      else if (e.key === "ArrowLeft" && state.fbLightbox.index > 0) {
        state.fbLightbox.index -= 1;
        renderFbLightboxSlide();
      } else if (e.key === "ArrowRight" && state.fbLightbox.index < state.fbLightbox.slides.length - 1) {
        state.fbLightbox.index += 1;
        renderFbLightboxSlide();
      }
    });

    $("#fbSaveSettingsBtn").addEventListener("click", async () => {
      try {
        await reqJson("/api/fb/settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            download_dir: $("#fbDirInput").value,
            quality: $("#fbQualitySelect").value,
            cookies_file: $("#fbCookiesInput").value,
          }),
        });
        toast("Đã lưu cài đặt Facebook.", "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });

    $("#fbOpenFolderBtn").addEventListener("click", () =>
      reqJson("/api/fb/open-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      })
    );

    $("#fbClearDoneBtn").addEventListener("click", async () => {
      await reqJson("/api/fb/tasks/clear", { method: "POST" });
      refreshFacebookTasks();
    });

    $("#fbPickDirBtn").addEventListener("click", async () => {
      const nat = nativeApi();
      if (nat?.pick_folder) {
        const p = await nat.pick_folder($("#fbDirInput").value);
        if (p) $("#fbDirInput").value = p;
      }
    });

    $("#fbPickCookiesBtn").addEventListener("click", async () => {
      const nat = nativeApi();
      if (nat?.pick_files) {
        const paths = await nat.pick_files("cookies", false);
        if (paths && paths[0]) $("#fbCookiesInput").value = paths[0];
      }
    });

    // Companion actions
    $("#compToggleBtn").addEventListener("click", async () => {
      try {
        await reqJson("/api/companion/toggle", { method: "POST" });
        refreshCompanion();
        refreshTelemetry(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });
    $("#compRefreshBtn").addEventListener("click", refreshCompanion);
    $("#compOpenExtDirBtn").addEventListener("click", () =>
      reqJson("/api/companion/open-extension-dir", { method: "POST" })
    );
    $("#compOpenDirBtn").addEventListener("click", () =>
      reqJson("/api/companion/open-output-dir", { method: "POST" })
    );
    $("#compSaveDirBtn").addEventListener("click", async () => {
      try {
        await reqJson("/api/companion/output-dir", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ output_dir: $("#compDirInput").value }),
        });
        toast("Đã cập nhật thư mục Extension.", "ok");
        refreshCompanion();
      } catch (err) {
        toast(err.message, "err");
      }
    });
    $("#compPickDirBtn").addEventListener("click", async () => {
      const nat = nativeApi();
      if (nat?.pick_folder) {
        const p = await nat.pick_folder($("#compDirInput").value);
        if (p) $("#compDirInput").value = p;
      }
    });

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

    // Bot runner actions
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
        await refreshBots(true);
        await refreshBotLogs();
        refreshTelemetry(false);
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
      refreshBots(true);
      refreshBotLogs();
    });
    $("#botStopAllBtn").addEventListener("click", async () => {
      const btn = $("#botStopAllBtn");
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        const res = await reqJson("/api/bots/stop-all", { method: "POST" });
        await refreshBots(true);
        await refreshBotLogs();
        refreshTelemetry(false);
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

    // System & AI actions
    const sysPanel = $("#panel-system");
    if (sysPanel) {
      sysPanel.addEventListener("click", (e) => {
        const btn = e.target.closest(".num-step");
        if (!btn) return;
        const wrap = btn.closest(".num-control");
        const inp = wrap ? wrap.querySelector("input.num-input") : null;
        if (!inp) return;
        const step = Number(inp.step) || 1;
        const min = inp.min !== "" ? Number(inp.min) : -Infinity;
        const max = inp.max !== "" ? Number(inp.max) : Infinity;
        const cur = Number(inp.value) || 0;
        const dir = Number(btn.dataset.stepDir) || 0;
        const next = Math.min(max, Math.max(min, cur + dir * step));
        inp.value = String(next);
        inp.focus({ preventScroll: true });
      });
    }
    $("#sysRefreshBtn").addEventListener("click", () => refreshTelemetry(true, true));
    $("#sysRefreshLogsBtn").addEventListener("click", refreshLogs);
    $("#sysSaveConfigBtn").addEventListener("click", async () => {
      try {
        await reqJson("/api/hub/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            max_downloads: Number($("#cfgMaxDl").value),
            max_ffmpeg: Number($("#cfgMaxFf").value),
            ocr_ttl_sec: Number($("#cfgOcrTtl").value),
            ai_ttl_sec: Number($("#cfgAiTtl").value),
            tg_idle_sec: Number($("#cfgTgIdle").value),
            thumb_cache_max_mb: Number($("#cfgCacheMb").value),
            ai_vram_guard_mb: Number($("#cfgVramGuard").value),
            ai_cpu_threads: Number($("#cfgCpuThreads").value),
          }),
        });
        toast("Đã lưu cấu hình quản trị tài nguyên.", "ok");
        refreshTelemetry(false, true);
      } catch (err) {
        toast(err.message, "err");
      }
    });
    $("#sysPruneCacheBtn").addEventListener("click", async () => {
      const res = await reqJson("/api/hub/prune-cache", { method: "POST" });
      toast(`Đã dọn ${res.deleted} tệp cache (${res.freed_mb} MB).`, "ok");
      refreshTelemetry(false);
    });
    $("#sysUnloadOcrBtn").addEventListener("click", async () => {
      await reqJson("/api/hub/ocr/unload", { method: "POST" });
      toast("Đã tắt OCR Worker.", "ok");
      refreshTelemetry(false);
    });
    $("#sysUnloadAiBtn").addEventListener("click", async () => {
      await reqJson("/api/ai/unload", { method: "POST" });
      toast("Đã tắt AI Worker.", "ok");
      refreshTelemetry(false);
    });
    $("#sysDiagnoseBtn").addEventListener("click", async () => {
      const box = $("#aiDiagnosisBox");
      box.classList.remove("hidden");
      box.textContent = "Đang gọi AI Local đọc log & chẩn đoán...";
      try {
        const res = await reqJson("/api/ai/diagnose-logs", { method: "POST" });
        box.textContent = res.diagnosis || "Không có kết quả.";
        refreshTelemetry(false);
      } catch (err) {
        box.textContent = `Chưa thể chạy chẩn đoán AI:\n${err.message}`;
      }
    });
  }

  async function init() {
    bindEvents();
    revealNativePickers();
    window.addEventListener("pywebviewready", revealNativePickers);

    try {
      const lumi = await reqJson("/api/lumiscan/state");
      const savedTheme = lumi?.settings?.theme === "dark" ? "dark" : "light";
      await applyHubTheme(savedTheme, false);
    } catch (_e) {
      await applyHubTheme("light", false);
    }

    const params = new URLSearchParams(window.location.search);
    const initialTab = params.get("tab") || "lumiscan";
    switchTab(initialTab);
    loadFacebookSettings();
    refreshTelemetry(false);

    // Lightweight periodic polling only for visible native tabs / status bar
    state.statusTimer = setInterval(async () => {
      refreshTelemetry(false);
      if (state.activeTab === "facebook") refreshFacebookTasks();
      if (state.activeTab === "extension") refreshCompanion();
      if (state.activeTab === "bot") {
        refreshBots(false);
        refreshBotLogs();
      }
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
})();
