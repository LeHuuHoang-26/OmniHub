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
    const valid = ["lumiscan", "telegram", "facebook", "extension", "system"];
    if (!valid.includes(tab)) tab = "lumiscan";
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
    if (tab === "system") {
      refreshTelemetry(true);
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
  }

  async function refreshTelemetry(includeGpu = false) {
    try {
      const t = await reqJson(`/api/hub/status?gpu=${includeGpu ? "1" : "0"}`);
      updateStatusBar(t);
      if (state.activeTab === "system") {
        renderSystemPanel(t);
      }
      return t;
    } catch (_e) {
      return null;
    }
  }

  function renderSystemPanel(t) {
    const gpu = t.gpu || {};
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
    $("#cfgMaxDl").value = c.max_downloads ?? 2;
    $("#cfgMaxFf").value = c.max_ffmpeg ?? 1;
    $("#cfgOcrTtl").value = c.ocr_ttl_sec ?? 180;
    $("#cfgAiTtl").value = c.ai_ttl_sec ?? 180;
    $("#cfgTgIdle").value = c.tg_idle_sec ?? 480;
    $("#cfgCacheMb").value = c.thumb_cache_max_mb ?? 100;
    $("#cfgVramGuard").value = c.ai_vram_guard_mb ?? 2600;
    $("#cfgCpuThreads").value = c.ai_cpu_threads ?? 4;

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

  // ================= EVENT BINDINGS =================
  function revealNativePickers() {
    const nat = nativeApi();
    if (!nat) return;
    if (nat.pick_folder) {
      $("#fbPickDirBtn").classList.remove("hidden");
      $("#compPickDirBtn").classList.remove("hidden");
    }
    if (nat.pick_files) {
      $("#fbPickCookiesBtn").classList.remove("hidden");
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

    // System & AI actions
    $("#sysRefreshBtn").addEventListener("click", () => refreshTelemetry(true));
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
        refreshTelemetry(false);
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
