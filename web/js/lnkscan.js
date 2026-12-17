/** LnkScan UI module: focused multi-asset workspace, 3-tier deep scan, and Visual Region Picker. */

import { $, $$, esc, hubState as state, nativeApi, reqJson, toast } from "./core.js";

function formatDuration(seconds) {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return "";
  const s = Math.floor(seconds);
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const secs = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return hrs > 0 ? `${hrs}:${pad(mins)}:${pad(secs)}` : `${mins}:${pad(secs)}`;
}

function _typeBadgeLabel(t) {
  if (t === "video") return "Video";
  if (t === "image") return "Ảnh";
  if (t === "article") return "Bài viết";
  return t;
}

function _targetBadgeLabel(t) {
  if (t === "video") return "Video";
  if (t === "images") return "Ảnh";
  if (t === "article") return "Bài viết";
  return t;
}

function _mapUnifiedQuality(val) {
  const v = String(val || "original");
  if (v === "1440p") return { video: "best", image: "1440p" };
  if (v === "1080p") return { video: "1080p", image: "1080p" };
  if (v === "720p") return { video: "720p", image: "720p" };
  if (v === "upscale_2x") return { video: "best", image: "upscale_2x" };
  if (v === "upscale_4k") return { video: "best", image: "upscale_4k" };
  if (v === "audio") return { video: "audio", image: "original" };
  if (v === "2160p") return { video: "best", image: "2160p" };
  return { video: "best", image: "original" };
}

function _toUnifiedSelectValue(videoQ, imageQ) {
  if (videoQ === "audio") return "audio";
  if (["1440p", "1080p", "720p", "upscale_2x", "upscale_4k"].includes(imageQ)) return imageQ;
  if (["1080p", "720p"].includes(videoQ)) return videoQ;
  return "original";
}

export function initLnkScan(_ctx) {
  if (!Array.isArray(state.lnkPreviews)) state.lnkPreviews = [];
  if (!state.lnkFilter) state.lnkFilter = "all";
  if (typeof state.lnkSelectedIdx !== "number") state.lnkSelectedIdx = -1;
  if (typeof state.lastLnkTasksSig !== "string") state.lastLnkTasksSig = "";
  if (!state.lnkSettings) {
    state.lnkSettings = {
      render_mode: "reader",
      md_download_assets: false,
      slice_height: 1650,
      quality: "best",
      image_quality: "original",
      image_format: "original",
      use_auth_profile: true,
      auth_browser: "auto",
    };
  }

  let settingsLoaded = false;
  let pollTimer = null;
  let authPollTimer = null;
  let prefetchPollTimer = null;
  let lbSeq = 0;
  let lbLoaderTimer = null;

  function getEffectiveImageQuality(item) {
    if (item && item.selectedImgQuality) return item.selectedImgQuality;
    const uni = $("#lnkQualitySelect")?.value;
    if (uni) return _mapUnifiedQuality(uni).image;
    return state.lnkSettings?.image_quality || "original";
  }

  function getEffectiveImageFormat(item) {
    if (item && item.selectedImgFormat) return item.selectedImgFormat;
    return state.lnkSettings?.image_format || "original";
  }

  function buildPhotoPreviewUrl(item, photoIdx) {
    const photos = Array.isArray(item?.photo_proxy_urls) ? item.photo_proxy_urls : [];
    const base = photos[photoIdx] || item?.thumb_proxy_url || "";
    if (!base || !base.includes("/api/lnkscan/media")) return base;
    const q = getEffectiveImageQuality(item);
    const f = getEffectiveImageFormat(item);
    let url = base;
    if (q && q !== "original") url += `&quality=${encodeURIComponent(q)}`;
    if (f && f !== "original") url += `&fmt=${encodeURIComponent(f)}`;
    return url;
  }

  // Interactive Visual Picker state (4 flexible modes: range | blocks | lasso | box)
  const picker = {
    itemIndex: -1,
    token: "",
    host: "",
    mode: "range",
    pageWidth: 1280,
    pageHeight: 1800,
    blocks: [],
    selectedBlockIds: new Set(),
    baseSelectedIds: new Set(),
    startBlockId: null,
    endBlockId: null,
    startSelector: "",
    endSelector: "",
    cropBox: null, // { left, top, right, bottom } in 0..1
    polygon: [],   // [[rx, ry], ...] in 0..1
    dragging: false,
    dragOp: null,  // "lasso" | "draw" | "move" | "nw"|"n"|"ne"|"e"|"se"|"s"|"sw"|"w"
    dragModifier: "replace", // "replace" | "add" | "sub"
    dragStartX: 0,
    dragStartY: 0,
    dragOrigBox: null,
  };

  const PICKER_HINTS = {
    range: "Bấm khối bắt đầu để chọn từ đó trở xuống; bấm thêm khối kết thúc để cắt gọn phần dưới. Bấm lần 3 để chọn lại.",
    blocks: "Bấm từng đoạn / khối để chọn hoặc bỏ chọn độc lập (dễ bỏ qua quảng cáo nằm xen giữa bài viết).",
    lasso: "Giữ chuột trái khoanh tự do vùng bất kỳ (hình tròn, đường cong, đa giác). Giữ Shift để cộng thêm, Alt để trừ bớt.",
    box: "Kéo vẽ khung, sau đó kéo 8 chấm góc/cạnh để chỉnh kích thước hoặc kéo ruột khung để di chuyển. Giữ Shift cộng thêm, Alt trừ bớt.",
  };

  // --- Shared Lightbox helpers (#fbLightbox) ---
  function clearLightboxError() {
    const err = $("#fbLbError");
    if (err) {
      err.textContent = "";
      err.classList.add("hidden");
    }
  }

  function showLightboxError(msg) {
    const loader = $("#fbLbLoader");
    const img = $("#fbLbImg");
    const vid = $("#fbLbVideo");
    const err = $("#fbLbError");
    if (loader) loader.classList.add("hidden");
    if (img) img.classList.add("hidden");
    if (vid) {
      try { vid.pause(); } catch {}
      vid.classList.add("hidden");
    }
    if (err) {
      err.textContent = msg;
      err.classList.remove("hidden");
    }
  }

  function resetLightboxTransform() {
    const lb = state.fbLightbox;
    if (!lb) return;
    lb.scale = 1;
    lb.panX = 0;
    lb.panY = 0;
    lb.dragging = false;
    lb.dragMoved = false;
  }

  function applyLightboxTransform(_animate = true) {
    const img = $("#fbLbImg");
    const wrap = $("#fbLbMediaWrap");
    const pctBtn = $("#fbLbZoomPctBtn");
    const lb = state.fbLightbox || { scale: 1, panX: 0, panY: 0, dragging: false, baseW: 0, baseH: 0 };
    const scale = Number.isFinite(lb.scale) ? lb.scale : 1;
    const panX = Number.isFinite(lb.panX) ? lb.panX : 0;
    const panY = Number.isFinite(lb.panY) ? lb.panY : 0;
    const isFit = scale >= 0.99 && scale <= 1.01;
    const isZoomed = scale > 1.01;
    if (img) {
      if (isFit) {
        img.classList.remove("pixel-zoomed", "is-zoomed", "dragging");
        img.style.width = "";
        img.style.height = "";
        img.style.transform = "translate3d(0px, 0px, 0px)";
      } else {
        const bw = lb.baseW || img.clientWidth || img.naturalWidth || 1;
        const bh = lb.baseH || img.clientHeight || img.naturalHeight || 1;
        img.classList.add("pixel-zoomed");
        img.style.width = `${(bw * scale).toFixed(1)}px`;
        img.style.height = `${(bh * scale).toFixed(1)}px`;
        img.style.transform = `translate3d(${panX.toFixed(1)}px, ${panY.toFixed(1)}px, 0)`;
        img.classList.toggle("is-zoomed", isZoomed);
        img.classList.toggle("dragging", !!lb.dragging);
      }
    }
    if (wrap) {
      wrap.classList.toggle("can-pan", isZoomed);
      wrap.classList.toggle("dragging", !!lb.dragging);
    }
    if (pctBtn) {
      pctBtn.textContent = isFit ? "Vừa" : `${Math.round(scale * 100)}%`;
    }
  }

  function zoomAtPoint(newScale, clientX = null, clientY = null, animate = true) {
    const lb = state.fbLightbox;
    if (!lb || lb.mode !== "photo") return;
    const clamped = Math.max(0.5, Math.min(8.0, newScale));
    if (Math.abs(clamped - 1) < 0.04) {
      resetLightboxTransform();
      applyLightboxTransform(animate);
      return;
    }
    const img = $("#fbLbImg");
    if (img && (!lb.baseW || !lb.baseH) && !img.classList.contains("hidden")) {
      lb.baseW = img.clientWidth || img.naturalWidth || 1;
      lb.baseH = img.clientHeight || img.naturalHeight || 1;
    }
    const ratio = clamped / Math.max(0.1, lb.scale || 1);
    const wrap = $("#fbLbMediaWrap");
    if (clamped <= 1.01) {
      lb.panX = 0;
      lb.panY = 0;
    } else if (wrap && clientX !== null && clientY !== null) {
      const rect = wrap.getBoundingClientRect();
      const ox = clientX - (rect.left + rect.width / 2);
      const oy = clientY - (rect.top + rect.height / 2);
      lb.panX = ox - (ox - (lb.panX || 0)) * ratio;
      lb.panY = oy - (oy - (lb.panY || 0)) * ratio;
    } else {
      lb.panX = (lb.panX || 0) * ratio;
      lb.panY = (lb.panY || 0) * ratio;
    }
    lb.scale = clamped;
    applyLightboxTransform(animate);
  }

  function zoomToNative1to1() {
    const lb = state.fbLightbox;
    const img = $("#fbLbImg");
    if (!lb || lb.mode !== "photo" || !img || !img.naturalWidth) return;
    const bw = lb.baseW || img.clientWidth || 1;
    const target = Math.max(1.0, Math.min(8.0, img.naturalWidth / bw));
    if (target <= 1.04 || Math.abs((lb.scale || 1) - target) < 0.08) {
      resetLightboxTransform();
      applyLightboxTransform(true);
      return;
    }
    zoomAtPoint(target, null, null, true);
  }

  function setVideoQuality(item, hdMode) {
    const vid = $("#fbLbVideo");
    const qBtn = $("#fbLbQualityBtn");
    const loader = $("#fbLbLoader");
    if (!vid || !item) return;
    const lb = state.fbLightbox;
    const targetUrl = hdMode && item.video_hd_proxy_url ? item.video_hd_proxy_url : item.video_proxy_url;
    if (!targetUrl) return;
    lb.videoHd = !!hdMode;
    if (qBtn && item.video_hd_proxy_url) {
      qBtn.textContent = hdMode ? "HD" : "SD";
      qBtn.classList.toggle("active", !!hdMode);
    }
    const prevTime = Number.isFinite(vid.currentTime) ? vid.currentTime : 0;
    const wasPaused = vid.paused;
    const seq = lbSeq;
    clearLightboxError();
    if (loader) loader.classList.remove("hidden");
    const onMeta = () => {
      if (seq !== lbSeq) return;
      if (prevTime > 0.5) {
        try { vid.currentTime = Math.min(prevTime, Math.max(0, (vid.duration || prevTime) - 0.3)); } catch {}
      }
      if (!wasPaused) vid.play().catch(() => {});
    };
    const onReady = () => {
      if (seq !== lbSeq) return;
      if (loader) loader.classList.add("hidden");
      vid.classList.remove("hidden");
    };
    const onErr = () => {
      if (seq !== lbSeq) return;
      if (hdMode && item.video_proxy_url && item.video_proxy_url !== targetUrl) {
        setVideoQuality(item, false);
        return;
      }
      showLightboxError("Không phát được luồng xem trước. Bạn vẫn có thể bấm Tải video.");
    };
    vid.addEventListener("loadedmetadata", onMeta, { once: true });
    vid.addEventListener("canplay", onReady, { once: true });
    vid.addEventListener("error", onErr, { once: true });
    vid.src = targetUrl;
    vid.load();
  }

  function renderLightbox() {
    const modal = $("#fbLightbox");
    const lb = state.fbLightbox;
    if (!modal || !lb || lb.itemIndex < 0) return;
    const item = state.lnkPreviews[lb.itemIndex];
    if (!item) return;

    lbSeq += 1;
    const seq = lbSeq;
    const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    const total = photos.length;
    const canVideo = !!(item.has_video && item.video_proxy_url);
    const kind = lb.mode === "video" && canVideo ? "video" : "photo";
    lb.mode = kind;

    const img = $("#fbLbImg");
    const vid = $("#fbLbVideo");
    const loader = $("#fbLbLoader");
    const counter = $("#fbLbCounter");
    const kindBadge = $("#fbLbKindBadge");
    const titleEl = $("#fbLbTitle");
    const descEl = $("#fbLbDesc");
    const qBtn = $("#fbLbQualityBtn");
    const imgQualSel = $("#fbLbImgQualitySel");
    const zoomControls = $("#fbLbZoomControls");
    const prevBtn = $("#fbLbPrevBtn");
    const nextBtn = $("#fbLbNextBtn");
    const strip = $("#fbLbStrip");

    clearLightboxError();
    if (lbLoaderTimer) {
      clearTimeout(lbLoaderTimer);
      lbLoaderTimer = null;
    }
    if (titleEl) titleEl.textContent = item.title || item.url || "Xem trước";
    if (descEl) descEl.textContent = item.description || item.url || "";
    if (kindBadge) {
      kindBadge.textContent = kind === "video" ? "Video" : total > 1 ? "Album ảnh" : "Ảnh";
    }

    const dlBtn = $("#fbLbDownloadBtn");
    if (dlBtn) {
      dlBtn.textContent = kind === "video" ? "Tải Video" : "Tải Ảnh";
    }

    if (kind === "video") {
      if (loader) loader.classList.remove("hidden");
      if (counter) counter.textContent = item.duration ? formatDuration(item.duration) : "Video";
      if (img) {
        img.classList.add("hidden");
        img.classList.remove("is-swapping");
        img.removeAttribute("src");
      }
      if (imgQualSel) imgQualSel.classList.add("hidden");
      if (zoomControls) zoomControls.classList.add("hidden");
      if (prevBtn) prevBtn.classList.add("hidden");
      if (nextBtn) nextBtn.classList.add("hidden");
      if (strip) {
        strip.classList.add("hidden");
        strip.dataset.stripKey = "";
      }
      if (qBtn) {
        qBtn.classList.toggle("hidden", !item.video_hd_proxy_url);
        qBtn.textContent = lb.videoHd ? "HD" : "SD";
        qBtn.classList.toggle("active", !!lb.videoHd);
      }
      if (vid) {
        vid.poster = item.thumb_proxy_url || "";
        setVideoQuality(item, !!lb.videoHd);
      }
      return;
    }

    // Only touch <video> if it was previously active (avoids useless vid.load() on every photo switch)
    if (vid && (!vid.classList.contains("hidden") || vid.getAttribute("src"))) {
      try { vid.pause(); } catch {}
      vid.classList.add("hidden");
      vid.removeAttribute("src");
      vid.load();
    }
    if (qBtn) qBtn.classList.add("hidden");
    if (imgQualSel) {
      imgQualSel.classList.remove("hidden");
      imgQualSel.value = getEffectiveImageQuality(item);
    }
    if (zoomControls) zoomControls.classList.remove("hidden");

    const safeIdx = total ? Math.max(0, Math.min(total - 1, lb.photoIndex)) : 0;
    lb.photoIndex = safeIdx;
    if (counter) counter.textContent = total ? `${safeIdx + 1} / ${total}` : "0 / 0";
    if (prevBtn) prevBtn.classList.toggle("hidden", total <= 1);
    if (nextBtn) nextBtn.classList.toggle("hidden", total <= 1);

    const src = buildPhotoPreviewUrl(item, safeIdx);
    const thumbs = Array.isArray(item.photo_thumb_proxy_urls) ? item.photo_thumb_proxy_urls : photos;

    // Update thumbnail strip WITHOUT rebuilding DOM if same album (zero strip flicker & preserves scroll!)
    if (strip) {
      if (total > 1 && total <= 80) {
        const stripKey = `${item.token || item.url || lb.itemIndex}:${total}`;
        strip.classList.remove("hidden");
        if (strip.dataset.stripKey !== stripKey) {
          strip.dataset.stripKey = stripKey;
          strip.innerHTML = photos
            .map(
              (pUrl, i) => `
              <button class="fb-lb-thumb ${i === safeIdx ? "active" : ""}" type="button" data-lb-idx="${i}">
                <img src="${esc(thumbs[i] || pUrl)}" alt="Ảnh ${i + 1}" loading="lazy" />
              </button>`,
            )
            .join("");
        } else {
          strip.querySelector(".fb-lb-thumb.active")?.classList.remove("active");
          const curBtn = strip.querySelector(`.fb-lb-thumb[data-lb-idx="${safeIdx}"]`);
          if (curBtn) {
            curBtn.classList.add("active");
            curBtn.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
          }
        }
      } else {
        strip.classList.add("hidden");
        strip.dataset.stripKey = "";
        strip.innerHTML = "";
      }
    }

    if (img && src) {
      const hasVisibleImg = !img.classList.contains("hidden") && Boolean(img.getAttribute("src"));
      if (loader) loader.classList.add("hidden");
      if (hasVisibleImg) {
        // Delay loader & subtle dim by 180ms so prefetched/fast photos swap seamlessly with ZERO flicker!
        lbLoaderTimer = setTimeout(() => {
          if (seq !== lbSeq) return;
          img.classList.add("is-swapping");
          if (loader) loader.classList.remove("hidden");
        }, 180);
      } else {
        if (loader) loader.classList.remove("hidden");
      }

      const commitDecoded = (loadedW, loadedH) => {
        if (seq !== lbSeq) return;
        if (lbLoaderTimer) {
          clearTimeout(lbLoaderTimer);
          lbLoaderTimer = null;
        }
        if (loader) loader.classList.add("hidden");
        lb.baseW = 0;
        lb.baseH = 0;
        resetLightboxTransform();
        img.classList.remove("pixel-zoomed", "is-zoomed", "dragging", "is-swapping", "hidden");
        img.style.width = "";
        img.style.height = "";
        img.style.transform = "";
        img.src = src;
        applyLightboxTransform(false);
        requestAnimationFrame(() => {
          if (seq !== lbSeq) return;
          lb.baseW = img.clientWidth || loadedW || img.naturalWidth || 1;
          lb.baseH = img.clientHeight || loadedH || img.naturalHeight || 1;
        });
        const nw = loadedW || img.naturalWidth || 0;
        const nh = loadedH || img.naturalHeight || 0;
        if (counter) {
          const resLabel = nw && nh ? ` · ${nw}\u00d7${nh}` : "";
          counter.textContent = total ? `${safeIdx + 1} / ${total}${resLabel}` : "0 / 0";
        }
        if (total > 1) {
          const lookahead = total > 2 ? [1, 2] : [1];
          for (const offset of lookahead) {
            const nextIdx = (safeIdx + offset) % total;
            const nextUrl = buildPhotoPreviewUrl(item, nextIdx);
            if (nextUrl) {
              const pre = new Image();
              pre.src = nextUrl;
            }
          }
        }
        if (item.token) {
          if (!item.prefetch) item.prefetch = { running: false, total, done: 0, failed: 0, cached: [] };
          if (!item.prefetch.cached.includes(safeIdx)) {
            item.prefetch.cached.push(safeIdx);
            item.prefetch.done = Math.max(item.prefetch.done || 0, item.prefetch.cached.length);
            syncPrefetchItemDom(lb.itemIndex);
          }
        }
      };

      // Double-buffer decode off-screen before swapping visible <img>
      const probe = new Image();
      probe.decoding = "async";
      probe.onload = () => {
        if (seq !== lbSeq) return;
        const nw = probe.naturalWidth || 0;
        const nh = probe.naturalHeight || 0;
        if (typeof probe.decode === "function") {
          probe.decode().then(
            () => commitDecoded(nw, nh),
            () => commitDecoded(nw, nh),
          );
        } else {
          commitDecoded(nw, nh);
        }
      };
      probe.onerror = () => {
        if (seq !== lbSeq) return;
        if (lbLoaderTimer) {
          clearTimeout(lbLoaderTimer);
          lbLoaderTimer = null;
        }
        img.classList.remove("is-swapping");
        showLightboxError("Không tải được ảnh xem trước.");
      };
      probe.src = src;
    } else {
      showLightboxError("Không có ảnh xem trước.");
    }
  }

  function openLightbox(itemIndex, mode = "auto", photoIndex = 0) {
    const item = state.lnkPreviews[itemIndex];
    if (!item) return;
    const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    const canVideo = !!(item.has_video && item.video_proxy_url);
    const chosenMode = mode === "auto" ? (canVideo ? "video" : "photo") : mode;
    if (chosenMode === "photo" && !photos.length && !item.thumb_proxy_url) {
      toast("Mục này không có ảnh xem trước.");
      return;
    }
    state.fbLightbox = {
      itemIndex,
      photoIndex: Math.max(0, photoIndex),
      mode: chosenMode,
      videoHd: false,
      scale: 1,
      panX: 0,
      panY: 0,
      dragging: false,
      dragMoved: false,
      dragStartX: 0,
      dragStartY: 0,
      origPanX: 0,
      origPanY: 0,
    };
    $("#fbLightbox")?.classList.remove("hidden");
    renderLightbox();
  }

  function closeLightbox() {
    lbSeq += 1;
    if (lbLoaderTimer) {
      clearTimeout(lbLoaderTimer);
      lbLoaderTimer = null;
    }
    const modal = $("#fbLightbox");
    const vid = $("#fbLbVideo");
    const img = $("#fbLbImg");
    const strip = $("#fbLbStrip");
    if (vid && (!vid.classList.contains("hidden") || vid.getAttribute("src"))) {
      try { vid.pause(); } catch {}
      vid.classList.add("hidden");
      vid.removeAttribute("src");
      vid.load();
    }
    if (img) {
      img.classList.add("hidden");
      img.classList.remove("pixel-zoomed", "is-zoomed", "dragging", "is-swapping");
      img.removeAttribute("src");
      img.style.width = "";
      img.style.height = "";
      img.style.transform = "";
    }
    if (strip) {
      strip.dataset.stripKey = "";
    }
    modal?.classList.add("hidden");
    state.fbLightbox = {
      itemIndex: -1,
      photoIndex: 0,
      mode: "photo",
      videoHd: false,
      scale: 1,
      panX: 0,
      panY: 0,
      dragging: false,
      dragMoved: false,
    };
  }

  function stepPhoto(delta) {
    const lb = state.fbLightbox;
    if (!lb || lb.itemIndex < 0 || lb.mode !== "photo") return;
    const item = state.lnkPreviews[lb.itemIndex];
    const photos = item && Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    if (photos.length <= 1) return;
    lb.photoIndex = (lb.photoIndex + delta + photos.length) % photos.length;
    resetLightboxTransform();
    renderLightbox();
  }

  // --- Markdown & AI Summary Modal ---
  async function openMarkdownModal(item, summaryText = null, summaryTitle = null) {
    const modal = $("#lnkMdModal");
    const titleEl = $("#lnkMdTitle");
    const metaEl = $("#lnkMdMeta");
    const preEl = $("#lnkMdContent");
    if (!modal || !preEl) return;

    if (summaryText !== null) {
      if (titleEl) titleEl.textContent = `Tóm tắt AI: ${summaryTitle || item.title || ""}`;
      if (metaEl) metaEl.textContent = `Nguồn: ${item.source_kind || "Web"} · ${item.url}`;
      preEl.textContent = summaryText || "(Không có nội dung tóm tắt)";
      modal.classList.remove("hidden");
      return;
    }

    if (titleEl) titleEl.textContent = item.title || "Xem Markdown";
    if (metaEl) metaEl.textContent = "Đang tải nội dung Markdown...";
    preEl.textContent = "Đang tải...";
    modal.classList.remove("hidden");
    try {
      const data = await reqJson(`/api/lnkscan/article?token=${encodeURIComponent(item.token)}`);
      if (titleEl) titleEl.textContent = data.title || item.title || "Nội dung Markdown";
      const chapNote = data.has_next_chapter ? " · Phát hiện nhiều chương" : "";
      if (metaEl) metaEl.textContent = `${data.site_name || item.source_kind || "Web"} · ${data.word_count || 0} từ${chapNote}`;
      preEl.textContent = data.markdown || "(Trống)";
    } catch (e) {
      if (metaEl) metaEl.textContent = "Lỗi tải nội dung";
      preEl.textContent = e.message;
    }
  }

  function closeMarkdownModal() {
    $("#lnkMdModal")?.classList.add("hidden");
  }

  // --- Interactive 4-Mode Visual Region Picker Modal (#lnkPickerModal) ---
  function pointInPolygonNorm(px, py, poly) {
    if (!Array.isArray(poly) || poly.length < 3) return false;
    let inside = false;
    for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
      const xi = poly[i][0], yi = poly[i][1];
      const xj = poly[j][0], yj = poly[j][1];
      const intersect = (yi > py) !== (yj > py) && px < ((xj - xi) * (py - yi)) / (yj - yi + 1e-12) + xi;
      if (intersect) inside = !inside;
    }
    return inside;
  }

  function segmentsIntersect(ax, ay, bx, by, cx, cy, dx, dy) {
    const ccw = (p1x, p1y, p2x, p2y, p3x, p3y) => (p3y - p1y) * (p2x - p1x) > (p2y - p1y) * (p3x - p1x);
    return ccw(ax, ay, cx, cy, dx, dy) !== ccw(bx, by, cx, cy, dx, dy) &&
      ccw(ax, ay, bx, by, cx, cy) !== ccw(ax, ay, bx, by, dx, dy);
  }

  function blockHitsPolygon(b, poly) {
    if (!poly || poly.length < 3) return false;
    const pw = Math.max(1, picker.pageWidth);
    const ph = Math.max(1, picker.pageHeight);
    const x0 = b.x / pw;
    const y0 = b.y / ph;
    const x1 = (b.x + b.w) / pw;
    const y1 = (b.y + b.h) / ph;
    const cx = (x0 + x1) * 0.5;
    const cy = (y0 + y1) * 0.5;
    // 1. Center or any of 4 corners inside polygon
    const pts = [
      [cx, cy],
      [x0, y0],
      [x1, y0],
      [x0, y1],
      [x1, y1],
    ];
    for (const [px, py] of pts) {
      if (pointInPolygonNorm(px, py, poly)) return true;
    }
    // 2. Any polygon vertex inside block bbox
    for (const [vx, vy] of poly) {
      if (vx >= x0 && vx <= x1 && vy >= y0 && vy <= y1) return true;
    }
    // 3. Any polygon edge intersects any of the 4 block bbox edges (handles thin/curved/partial lasso!)
    const edges = [
      [x0, y0, x1, y0],
      [x1, y0, x1, y1],
      [x1, y1, x0, y1],
      [x0, y1, x0, y0],
    ];
    for (let i = 0; i < poly.length; i++) {
      const [ax, ay] = poly[i];
      const [bx, by] = poly[(i + 1) % poly.length];
      for (const [ex0, ey0, ex1, ey1] of edges) {
        if (segmentsIntersect(ax, ay, bx, by, ex0, ey0, ex1, ey1)) return true;
      }
    }
    return false;
  }

  function blockHitsCropBox(b, box) {
    if (!box) return false;
    const pw = Math.max(1, picker.pageWidth);
    const ph = Math.max(1, picker.pageHeight);
    const bx0 = b.x / pw;
    const by0 = b.y / ph;
    const bx1 = (b.x + b.w) / pw;
    const by1 = (b.y + b.h) / ph;
    return bx0 < box.right && bx1 > box.left && by0 < box.bottom && by1 > box.top;
  }

  function applySelectionWithModifier(hitIds, modifier) {
    if (modifier === "add") {
      picker.selectedBlockIds = new Set(picker.baseSelectedIds);
      for (const id of hitIds) picker.selectedBlockIds.add(id);
    } else if (modifier === "sub") {
      picker.selectedBlockIds = new Set(picker.baseSelectedIds);
      for (const id of hitIds) picker.selectedBlockIds.delete(id);
    } else {
      picker.selectedBlockIds = new Set(hitIds);
    }
  }

  function syncPickerBoxVisual() {
    const dragBoxEl = $("#lnkPickerDragBox");
    if (!dragBoxEl) return;
    const b = picker.cropBox;
    if (!b || picker.mode !== "box") {
      dragBoxEl.classList.add("hidden");
      return;
    }
    const w = Math.max(0, b.right - b.left);
    const h = Math.max(0, b.bottom - b.top);
    if (w < 0.005 || h < 0.005) {
      dragBoxEl.classList.add("hidden");
      return;
    }
    dragBoxEl.style.left = `${(b.left * 100).toFixed(3)}%`;
    dragBoxEl.style.top = `${(b.top * 100).toFixed(3)}%`;
    dragBoxEl.style.width = `${(w * 100).toFixed(3)}%`;
    dragBoxEl.style.height = `${(h * 100).toFixed(3)}%`;
    dragBoxEl.classList.remove("hidden");
  }

  function syncPickerLassoVisual() {
    const svg = $("#lnkPickerLassoSvg");
    const polyEl = $("#lnkPickerLassoPoly");
    const lineEl = $("#lnkPickerLassoLine");
    if (!svg || !polyEl || !lineEl) return;
    if (picker.mode !== "lasso" || !picker.polygon || picker.polygon.length < 2) {
      svg.classList.add("hidden");
      polyEl.setAttribute("points", "");
      lineEl.setAttribute("points", "");
      return;
    }
    const ptsStr = picker.polygon
      .map(([rx, ry]) => `${(rx * 100).toFixed(2)},${(ry * 100).toFixed(2)}`)
      .join(" ");
    lineEl.setAttribute("points", ptsStr);
    polyEl.setAttribute("points", picker.polygon.length >= 3 ? ptsStr : "");
    svg.classList.remove("hidden");
  }

  function updatePickerStatsOnly() {
    const stats = $("#lnkPickerStats");
    const applyBtn = $("#lnkPickerApplyBtn");
    const prevEl = $("#lnkPickerPreview");
    let words = 0;
    const chosen = [];
    for (const b of picker.blocks) {
      if (picker.selectedBlockIds.has(b.id)) {
        chosen.push(b);
        words += Number(b.word_count || 0) || String(b.text || "").trim().split(/\s+/).filter(Boolean).length;
      }
    }
    const count = chosen.length;
    const ready = count > 0 || Boolean(picker.startSelector) || Boolean(picker.cropBox) || picker.polygon.length >= 3;
    if (stats) {
      if (count > 0) {
        stats.textContent = `Đã chọn ${count} đoạn (~${words} từ)`;
      } else if (ready) {
        stats.textContent = "Đã khoanh vùng tùy chọn";
      } else {
        stats.textContent = "Chưa chọn vùng";
      }
      stats.classList.toggle("ok", ready);
    }
    if (prevEl) {
      if (count > 0) {
        const first = String(chosen[0].text || "").trim().slice(0, 68);
        const last = String(chosen[chosen.length - 1].text || "").trim().slice(0, 68);
        prevEl.textContent = count === 1 ? `Nội dung chọn: "${first}"` : `Từ: "${first}"  →  Đến: "${last}"`;
        prevEl.classList.remove("hidden");
      } else {
        prevEl.textContent = "";
        prevEl.classList.add("hidden");
      }
    }
    if (applyBtn) applyBtn.disabled = !ready;
  }

  function syncPickerBlockClasses() {
    const overlay = $("#lnkPickerOverlay");
    if (!overlay) return;
    overlay.querySelectorAll(".lnk-pick-block").forEach((el) => {
      const id = Number(el.dataset.blockId);
      el.classList.toggle("selected", picker.selectedBlockIds.has(id));
      el.classList.toggle("is-start", picker.mode === "range" && picker.startBlockId === id);
      el.classList.toggle("is-end", picker.mode === "range" && picker.endBlockId === id);
    });
    updatePickerStatsOnly();
  }

  function renderPickerOverlay() {
    const overlay = $("#lnkPickerOverlay");
    const canvas = $("#lnkPickerCanvas");
    const hintEl = $("#lnkPickerHint");
    if (!overlay) return;

    if (canvas) canvas.dataset.mode = picker.mode;
    if (hintEl) hintEl.textContent = PICKER_HINTS[picker.mode] || PICKER_HINTS.range;

    const pw = Math.max(1, picker.pageWidth);
    const ph = Math.max(1, picker.pageHeight);

    overlay.innerHTML = picker.blocks
      .map((b) => {
        const leftPct = ((b.x / pw) * 100).toFixed(2);
        const topPct = ((b.y / ph) * 100).toFixed(2);
        const wPct = ((b.w / pw) * 100).toFixed(2);
        const hPct = ((b.h / ph) * 100).toFixed(2);
        const sel = picker.selectedBlockIds.has(b.id) ? "selected" : "";
        const isStart = picker.mode === "range" && picker.startBlockId === b.id ? "is-start" : "";
        const isEnd = picker.mode === "range" && picker.endBlockId === b.id ? "is-end" : "";
        return `<div class="lnk-pick-block ${sel} ${isStart} ${isEnd}" data-block-id="${b.id}" style="left:${leftPct}%;top:${topPct}%;width:${wPct}%;height:${hPct}%;" title="${esc(b.text || b.tag)}"></div>`;
      })
      .join("");

    $$("#lnkPickerModeGroup .lnk-filter-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.pickMode === picker.mode);
    });

    syncPickerBoxVisual();
    syncPickerLassoVisual();
    updatePickerStatsOnly();
  }

  function resetPickerSelection() {
    picker.selectedBlockIds.clear();
    picker.baseSelectedIds.clear();
    picker.startBlockId = null;
    picker.endBlockId = null;
    picker.startSelector = "";
    picker.endSelector = "";
    picker.cropBox = null;
    picker.polygon = [];
    picker.dragging = false;
    picker.dragOp = null;
    renderPickerOverlay();
  }

  async function openVisualPicker(itemIndex) {
    const item = state.lnkPreviews[itemIndex];
    if (!item || !item.token) return;
    const modal = $("#lnkPickerModal");
    const loader = $("#lnkPickerLoader");
    const canvas = $("#lnkPickerCanvas");
    const img = $("#lnkPickerImg");
    if (!modal || !canvas || !img) return;

    picker.itemIndex = itemIndex;
    picker.token = item.token;
    picker.host = item.host || "";
    picker.blocks = [];
    resetPickerSelection();

    const saveLbl = $("#lnkPickerSaveDomainLbl");
    if (saveLbl) {
      saveLbl.textContent = picker.host ? `Nhớ vùng cho ${picker.host}` : "Nhớ vùng cho trang này";
    }
    if ($("#lnkPickerSaveDomainChk")) {
      $("#lnkPickerSaveDomainChk").checked = Boolean(picker.host);
    }

    loader?.classList.remove("hidden");
    canvas.classList.add("hidden");
    modal.classList.remove("hidden");

    try {
      const snap = await reqJson("/api/lnkscan/visual-pick", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: item.token }),
      });
      picker.pageWidth = Math.max(1, Number(snap.width || 1280));
      picker.pageHeight = Math.max(1, Number(snap.height || 1800));
      picker.blocks = Array.isArray(snap.blocks) ? snap.blocks : [];
      img.onload = () => {
        loader?.classList.add("hidden");
        canvas.classList.remove("hidden");
        renderPickerOverlay();
      };
      img.src = snap.image_url;
    } catch (e) {
      closeVisualPicker();
      toast(e.message, "err");
    }
  }

  function closeVisualPicker() {
    $("#lnkPickerModal")?.classList.add("hidden");
    const img = $("#lnkPickerImg");
    if (img) img.removeAttribute("src");
    picker.itemIndex = -1;
    picker.blocks = [];
    resetPickerSelection();
  }

  function findBlockAtRatio(rx, ry) {
    const px = rx * picker.pageWidth;
    const py = ry * picker.pageHeight;
    let best = null;
    let bestArea = Infinity;
    for (const b of picker.blocks) {
      if (px >= b.x && px <= b.x + b.w && py >= b.y && py <= b.y + b.h) {
        const area = b.w * b.h;
        if (area < bestArea) {
          bestArea = area;
          best = b;
        }
      }
    }
    // Nearest-row fallback within 20px vertically if user clicked tiny gap between paragraphs
    if (!best && picker.blocks.length > 0) {
      let bestDist = 24;
      for (const b of picker.blocks) {
        if (px >= b.x - 16 && px <= b.x + b.w + 16) {
          const dy = py < b.y ? b.y - py : py > b.y + b.h ? py - (b.y + b.h) : 0;
          if (dy < bestDist) {
            bestDist = dy;
            best = b;
          }
        }
      }
    }
    return best;
  }

  function selectRangeBlock(block) {
    if (!block) return;
    const startBlk = picker.startBlockId != null ? picker.blocks.find((b) => b.id === picker.startBlockId) : null;
    // 2nd click sets end block if it is below start and no end block yet
    if (startBlk && picker.endBlockId == null && block.id !== startBlk.id && block.y >= startBlk.y - 4) {
      picker.endBlockId = block.id;
      picker.endSelector = block.selector || "";
      const yMin = startBlk.y - 4;
      const yMax = block.y + block.h + 4;
      picker.selectedBlockIds.clear();
      for (const b of picker.blocks) {
        const midY = b.y + b.h * 0.5;
        if (midY >= yMin && midY <= yMax) {
          picker.selectedBlockIds.add(b.id);
        }
      }
      picker.cropBox = {
        left: 0.0,
        top: Math.max(0.0, yMin / picker.pageHeight),
        right: 1.0,
        bottom: Math.min(1.0, yMax / picker.pageHeight),
      };
      syncPickerBlockClasses();
      return;
    }

    // 1st click (or restart): select from clicked block downward
    picker.startBlockId = block.id;
    picker.endBlockId = null;
    picker.startSelector = block.selector || "";
    picker.endSelector = "";
    picker.selectedBlockIds.clear();
    for (const b of picker.blocks) {
      if (b.y >= block.y - 4) {
        picker.selectedBlockIds.add(b.id);
      }
    }
    picker.cropBox = {
      left: 0.0,
      top: Math.max(0.0, (block.y - 8) / picker.pageHeight),
      right: 1.0,
      bottom: 1.0,
    };
    syncPickerBlockClasses();
  }

  function toggleSingleBlock(block) {
    if (!block) return;
    if (picker.selectedBlockIds.has(block.id)) {
      picker.selectedBlockIds.delete(block.id);
    } else {
      picker.selectedBlockIds.add(block.id);
    }
    syncPickerBlockClasses();
  }

  async function applyPickedRegion() {
    const item = state.lnkPreviews[picker.itemIndex];
    if (!item) return;
    const applyBtn = $("#lnkPickerApplyBtn");
    if (applyBtn) {
      applyBtn.disabled = true;
      applyBtn.textContent = "Đang lọc...";
    }
    try {
      const selectedIds = Array.from(picker.selectedBlockIds);
      const selectors = [];
      for (const b of picker.blocks) {
        if (picker.selectedBlockIds.has(b.id) && b.selector && !selectors.includes(b.selector)) {
          selectors.push(b.selector);
        }
      }
      let effCropBox = picker.cropBox;
      if (!effCropBox && picker.mode === "lasso" && picker.polygon.length >= 3) {
        let l = 1, t = 1, r = 0, b = 0;
        for (const [px, py] of picker.polygon) {
          l = Math.min(l, px);
          t = Math.min(t, py);
          r = Math.max(r, px);
          b = Math.max(b, py);
        }
        effCropBox = { left: l, top: t, right: r, bottom: b };
      }
      const res = await reqJson("/api/lnkscan/apply-region", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: picker.token,
          selected_block_ids: selectedIds,
          selectors,
          start_selector: picker.mode === "range" ? picker.startSelector : "",
          end_selector: picker.mode === "range" ? picker.endSelector : "",
          crop_box: effCropBox,
          polygon: picker.mode === "lasso" ? picker.polygon : [],
          page_width: picker.pageWidth,
          page_height: picker.pageHeight,
          save_for_domain: !!$("#lnkPickerSaveDomainChk")?.checked,
        }),
      });
      item.article = item.article || {};
      item.article.word_count = res.word_count || 0;
      item.article.char_count = res.char_count || 0;
      item.article.excerpt = res.excerpt || "";
      item.article.region_applied = Boolean(res.region_applied);
      item.domain_rule_active = Boolean(res.domain_rule_active);
      if (res.excerpt) item.description = res.excerpt;
      renderResults();
      closeVisualPicker();
      toast(`Đã lọc lại nội dung: ${res.word_count || 0} từ.`, "ok");
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (applyBtn) {
        applyBtn.disabled = false;
        applyBtn.textContent = "Áp dụng vùng chọn";
      }
    }
  }

  // --- Settings Modal & Config ---
  async function loadSettings() {
    try {
      const s = await reqJson("/api/lnkscan/settings");
      state.lnkSettings = s;
      if ($("#lnkDirInput")) $("#lnkDirInput").value = s.download_dir || "";
      if ($("#lnkCookiesInput")) $("#lnkCookiesInput").value = s.cookies_file || "";
      if ($("#lnkQualitySelect")) {
        $("#lnkQualitySelect").value = _toUnifiedSelectValue(s.quality || "best", s.image_quality || "original");
      }
      if ($("#lnkDefaultImgQuality")) $("#lnkDefaultImgQuality").value = s.image_quality || "original";
      if ($("#lnkDefaultImgFormat")) $("#lnkDefaultImgFormat").value = s.image_format || "original";
      if ($("#lnkDefaultRenderMode")) $("#lnkDefaultRenderMode").value = s.render_mode || "reader";
      if ($("#lnkSliceHeightInput")) $("#lnkSliceHeightInput").value = String(s.slice_height || 1650);
      if ($("#lnkDefaultMdAssetsChk")) $("#lnkDefaultMdAssetsChk").checked = !!s.md_download_assets;
      if ($("#lnkUseAuthProfileChk")) $("#lnkUseAuthProfileChk").checked = s.use_auth_profile !== false;
      settingsLoaded = true;
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function saveSettings(silent = false) {
    const sliceH = Math.max(900, Math.min(3000, parseInt($("#lnkSliceHeightInput")?.value || "1650", 10) || 1650));
    const mapped = _mapUnifiedQuality($("#lnkQualitySelect")?.value || "original");
    const payload = {
      download_dir: $("#lnkDirInput")?.value.trim() || "",
      cookies_file: $("#lnkCookiesInput")?.value.trim() || "",
      quality: mapped.video,
      image_quality: $("#lnkDefaultImgQuality")?.value || mapped.image || state.lnkSettings?.image_quality || "original",
      image_format: $("#lnkDefaultImgFormat")?.value || state.lnkSettings?.image_format || "original",
      render_mode: $("#lnkDefaultRenderMode")?.value || "reader",
      md_download_assets: !!$("#lnkDefaultMdAssetsChk")?.checked,
      slice_height: sliceH,
      viewport_width: state.lnkSettings?.viewport_width || 1080,
      use_auth_profile: $("#lnkUseAuthProfileChk") ? !!$("#lnkUseAuthProfileChk").checked : true,
      auth_browser: state.lnkSettings?.auth_browser || "auto",
    };
    const saved = await reqJson("/api/lnkscan/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.lnkSettings = saved;
    settingsLoaded = true;
    if (!silent) toast("Đã lưu cài đặt LnkScan.", "ok");
  }

  async function openSettingsModal() {
    if (!settingsLoaded) await loadSettings();
    $("#lnkSettingsModal")?.classList.remove("hidden");
  }

  function closeSettingsModal() {
    $("#lnkSettingsModal")?.classList.add("hidden");
  }

  function _shortBrowserName(bId, fullName) {
    if (bId === "chrome") return "Chrome";
    if (bId === "edge") return "Edge";
    if (bId === "brave") return "Brave";
    if (bId === "coccoc") return "Cốc Cốc";
    return fullName || "trình duyệt";
  }

  // --- Auth Browser Profile Modal (#lnkAuthModal) ---
  function renderAuthStatus(st) {
    const dot = $("#lnkAuthDot");
    const btnLbl = $("#lnkAuthBtnLabel");
    const badge = $("#lnkAuthStatusBadge");
    const pathHint = $("#lnkAuthPathHint");
    const openBtn = $("#lnkAuthOpenBtn");
    const clearBtn = $("#lnkAuthClearBtn");
    const bList = $("#lnkAuthBrowserList");

    const hasProf = Boolean(st?.has_profile);
    const loginOpen = Boolean(st?.login_open);
    const sizeMb = Number(st?.size_mb || 0);
    const selId = String(st?.selected_browser || "chrome");
    const selName = String(st?.selected_browser_name || "trình duyệt");
    const shortName = _shortBrowserName(selId, selName);
    const avail = Array.isArray(st?.available_browsers) ? st.available_browsers : [];

    if (state.lnkSettings && st?.configured_browser) {
      state.lnkSettings.auth_browser = st.configured_browser;
    }

    if (dot) {
      dot.className = `dot ${loginOpen ? "dot-warn" : hasProf ? "dot-ok" : ""}`;
    }
    if (btnLbl) {
      btnLbl.textContent = hasProf ? `Phiên ${shortName}` : "Phiên đăng nhập";
    }
    if (badge) {
      badge.className = `badge ${loginOpen ? "run" : hasProf ? "ok" : ""}`;
      badge.textContent = loginOpen
        ? `Đang mở ${shortName}`
        : hasProf
          ? `${shortName} · ${sizeMb} MB`
          : "Chưa lưu";
    }
    if (pathHint) {
      pathHint.textContent = `Hồ sơ ${selName} · 0 MB RAM khi nghỉ`;
      pathHint.title = st?.path ? String(st.path) : "";
    }
    if (openBtn) {
      openBtn.textContent = loginOpen ? `Mở thêm tab ${shortName}` : `Mở ${shortName} để đăng nhập`;
      openBtn.disabled = st?.browser_available === false;
    }
    if (clearBtn) {
      clearBtn.textContent = `Xóa hồ sơ ${shortName}`;
      clearBtn.disabled = loginOpen || !hasProf;
    }

    if (bList) {
      if (!avail.length) {
        bList.innerHTML = `<div class="fb-preview-status">Chưa tìm thấy Chrome, Edge, Brave hoặc Cốc Cốc trên máy.</div>`;
      } else {
        bList.innerHTML = avail
          .map((b) => {
            const active = b.id === selId ? "active" : "";
            const dotCls = b.login_open ? "dot-warn" : b.has_profile ? "dot-ok" : "";
            const metaCls = b.login_open ? "open" : b.has_profile ? "saved" : "";
            const meta = b.login_open ? "Đang mở" : b.has_profile ? `Đã lưu · ${b.size_mb} MB` : "Chưa lưu";
            return `
              <button type="button" class="lnk-browser-pill ${active}" data-auth-browser="${esc(b.id)}">
                <span class="lnk-browser-main">
                  <span class="dot ${dotCls}"></span>
                  <span class="lnk-browser-name">${esc(b.name)}</span>
                </span>
                <span class="lnk-browser-meta ${metaCls}">${esc(meta)}</span>
              </button>`;
          })
          .join("");
      }
    }

    if (loginOpen || !$("#lnkAuthModal")?.classList.contains("hidden")) {
      if (!authPollTimer) {
        authPollTimer = setInterval(() => {
          refreshAuthStatus().catch(() => {});
        }, 2000);
      }
    } else if (authPollTimer) {
      clearInterval(authPollTimer);
      authPollTimer = null;
    }
  }

  async function refreshAuthStatus(browserOverride = null) {
    try {
      const targetB = browserOverride || state.lnkSettings?.auth_browser || "";
      const q = targetB && targetB !== "auto" ? `?browser=${encodeURIComponent(targetB)}` : "";
      const st = await reqJson(`/api/lnkscan/auth-profile${q}`);
      renderAuthStatus(st);
      return st;
    } catch {
      return null;
    }
  }

  function openAuthModal() {
    $("#lnkAuthModal")?.classList.remove("hidden");
    refreshAuthStatus();
  }

  function closeAuthModal() {
    $("#lnkAuthModal")?.classList.add("hidden");
    refreshAuthStatus();
  }

  // --- Shared Asset Section Builders (reused cleanly across Detail Widget & Focused Filter Tabs) ---
  function ensureItemSelection(item) {
    const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    if (!Array.isArray(item.selectedPhotoIndices)) {
      item.selectedPhotoIndices = photos.map((_, i) => i);
    }
    if (typeof item.visiblePhotoLimit !== "number" || item.visiblePhotoLimit < 40) {
      item.visiblePhotoLimit = 40;
    }
    if (!item.prefetch) {
      item.prefetch = { running: false, total: photos.length, done: 0, failed: 0, cached: [] };
    }
  }

  function formatPrefetchBtnState(item) {
    const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    const pf = item.prefetch || { running: false, total: photos.length, done: 0, failed: 0, cached: [] };
    const selected = Array.isArray(item.selectedPhotoIndices) ? item.selectedPhotoIndices : photos.map((_, i) => i);
    const cachedSet = new Set(Array.isArray(pf.cached) ? pf.cached : []);
    const targetTotal = pf.running ? (pf.total || selected.length || photos.length) : (selected.length || photos.length);
    const cachedInTarget = selected.length
      ? selected.filter((i) => cachedSet.has(i)).length
      : cachedSet.size;
    const isAllCached = targetTotal > 0 && cachedInTarget >= targetTotal;

    if (pf.running) {
      return {
        cls: "is-running",
        label: `Đang lấy ${pf.done || cachedSet.size}/${targetTotal} · Dừng`,
        pct: targetTotal > 0 ? Math.min(100, Math.round(((pf.done || cachedSet.size) / targetTotal) * 100)) : 0,
        showBar: true,
        isAllCached: false,
      };
    }
    if (isAllCached) {
      return {
        cls: "is-done",
        label: `Đã lấy sẵn (${cachedInTarget}/${targetTotal})`,
        pct: 100,
        showBar: false,
        isAllCached: true,
      };
    }
    if (cachedInTarget > 0) {
      return {
        cls: "",
        label: `Lấy sẵn (${cachedInTarget}/${targetTotal})`,
        pct: targetTotal > 0 ? Math.round((cachedInTarget / targetTotal) * 100) : 0,
        showBar: true,
        isAllCached: false,
      };
    }
    return {
      cls: "",
      label: "Lấy sẵn",
      pct: 0,
      showBar: false,
      isAllCached: false,
    };
  }

  function syncPrefetchItemDom(idx) {
    const item = state.lnkPreviews[idx];
    if (!item) return;
    const sec = document.querySelector(`[data-lnk-img-sec="${idx}"]`);
    if (!sec) return;
    const btn = sec.querySelector(`[data-lnk-prefetch="${idx}"]`);
    const bar = sec.querySelector(`[data-lnk-prefetch-bar="${idx}"]`);
    const fill = sec.querySelector(`[data-lnk-prefetch-fill="${idx}"]`);
    const st = formatPrefetchBtnState(item);
    if (btn) {
      btn.textContent = st.label;
      btn.classList.toggle("is-running", st.cls === "is-running");
      btn.classList.toggle("is-done", st.cls === "is-done");
    }
    if (bar && fill) {
      bar.classList.toggle("hidden", !st.showBar);
      fill.style.width = `${st.pct}%`;
    }
    const cachedSet = new Set(Array.isArray(item.prefetch?.cached) ? item.prefetch.cached : []);
    sec.querySelectorAll(".lnk-photo-chip[data-photo-idx]").forEach((chip) => {
      const pIdx = Number(chip.dataset.photoIdx);
      chip.classList.toggle("is-cached", cachedSet.has(pIdx));
    });
  }

  function ensurePrefetchPolling() {
    if (prefetchPollTimer) return;
    prefetchPollTimer = setInterval(async () => {
      const runningIdxs = [];
      (state.lnkPreviews || []).forEach((it, idx) => {
        if (it?.token && it?.prefetch?.running) runningIdxs.push(idx);
      });
      if (!runningIdxs.length) {
        clearInterval(prefetchPollTimer);
        prefetchPollTimer = null;
        return;
      }
      for (const idx of runningIdxs) {
        const it = state.lnkPreviews[idx];
        if (!it?.token) continue;
        try {
          const st = await reqJson(`/api/lnkscan/prefetch/status?token=${encodeURIComponent(it.token)}`);
          const wasRunning = !!it.prefetch?.running;
          it.prefetch = {
            running: Boolean(st.running),
            total: Number(st.total || it.photo_count || 0),
            done: Number(st.done || 0),
            failed: Number(st.failed || 0),
            cached: Array.isArray(st.cached_indices) ? st.cached_indices : [],
          };
          syncPrefetchItemDom(idx);
          if (wasRunning && !it.prefetch.running) {
            toast(`Đã lấy sẵn xong ${it.prefetch.done}/${it.prefetch.total} ảnh gốc.`, "ok");
          }
        } catch {}
      }
    }, 550);
  }

  async function togglePrefetchPhotos(idx) {
    const item = state.lnkPreviews[idx];
    if (!item || !item.token) return;
    ensureItemSelection(item);
    if (item.prefetch.running) {
      try {
        const st = await reqJson("/api/lnkscan/prefetch/cancel", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: item.token }),
        });
        item.prefetch = {
          running: false,
          total: Number(st.total || 0),
          done: Number(st.done || 0),
          failed: Number(st.failed || 0),
          cached: Array.isArray(st.cached_indices) ? st.cached_indices : [],
        };
        syncPrefetchItemDom(idx);
        toast(`Đã dừng lấy sẵn (${item.prefetch.done}/${item.prefetch.total} ảnh đã đệm).`, "ok");
      } catch (e) {
        toast(e.message, "err");
      }
      return;
    }

    const photoIndices = Array.isArray(item.selectedPhotoIndices) && item.selectedPhotoIndices.length > 0
      ? item.selectedPhotoIndices
      : (item.photo_proxy_urls || []).map((_, i) => i);
    if (!photoIndices.length) {
      toast("Hãy chọn ít nhất 1 ảnh để lấy sẵn.", "err");
      return;
    }
    try {
      const st = await reqJson("/api/lnkscan/prefetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: item.token, photo_indices: photoIndices }),
      });
      item.prefetch = {
        running: Boolean(st.running),
        total: Number(st.total || photoIndices.length),
        done: Number(st.done || 0),
        failed: Number(st.failed || 0),
        cached: Array.isArray(st.cached_indices) ? st.cached_indices : [],
      };
      syncPrefetchItemDom(idx);
      if (item.prefetch.running) {
        ensurePrefetchPolling();
        toast(`Đang lấy sẵn ${photoIndices.length} ảnh gốc vào bộ đệm đĩa...`, "ok");
      } else {
        toast(`Toàn bộ ${item.prefetch.done}/${item.prefetch.total} ảnh gốc đã sẵn sàng.`, "ok");
      }
    } catch (e) {
      toast(e.message, "err");
    }
  }

  function buildVideoSectionHtml(item, idx) {
    return `
      <div class="lnk-sec-box sec-video">
        <div class="lnk-sec-head">
          <div class="lnk-sec-title">
            <span class="lnk-sec-dot"></span>
            <span>Video${item.duration ? ` &middot; ${esc(formatDuration(item.duration))}` : ""}</span>
          </div>
          <div class="fb-btn-group">
            ${item.video_proxy_url ? `<button class="btn btn-secondary btn-sm" type="button" data-lnk-view-video="${idx}">Phát thử</button>` : ""}
            <button class="btn btn-primary btn-sm" type="button" data-lnk-dl-video="${idx}">Tải Video</button>
          </div>
        </div>
      </div>`;
  }

  function _imageQualityOptionsHtml(selectedVal) {
    const cur = selectedVal || state.lnkSettings?.image_quality || "original";
    return `
      <option value="original" ${cur === "original" ? "selected" : ""}>Ảnh gốc (4K / Nguyên bản)</option>
      <optgroup label="Giảm phân giải (nhẹ hơn)">
        <option value="2160p" ${cur === "2160p" ? "selected" : ""}>Tối đa 4K (3840px)</option>
        <option value="1440p" ${cur === "1440p" ? "selected" : ""}>2K QHD (2560px)</option>
        <option value="1080p" ${cur === "1080p" ? "selected" : ""}>Full HD (1920px)</option>
        <option value="720p" ${cur === "720p" ? "selected" : ""}>HD 720p (1280px)</option>
      </optgroup>
      <optgroup label="Tăng phân giải (nét hơn)">
        <option value="upscale_2x" ${cur === "upscale_2x" ? "selected" : ""}>Tăng nét 2x (Lanczos+)</option>
        <option value="upscale_4k" ${cur === "upscale_4k" ? "selected" : ""}>Tăng nét lên 4K (3840px)</option>
      </optgroup>`;
  }

  function _imageFormatOptionsHtml(selectedVal) {
    const cur = selectedVal || state.lnkSettings?.image_format || "original";
    return `
      <option value="original" ${cur === "original" ? "selected" : ""}>Định dạng gốc</option>
      <option value="png" ${cur === "png" ? "selected" : ""}>PNG</option>
      <option value="jpg" ${cur === "jpg" ? "selected" : ""}>JPG (92%)</option>
      <option value="webp" ${cur === "webp" ? "selected" : ""}>WebP</option>`;
  }

  function buildImageSectionHtml(item, idx, useGrid = true) {
    ensureItemSelection(item);
    const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
    const thumbs = Array.isArray(item.photo_thumb_proxy_urls) ? item.photo_thumb_proxy_urls : photos;
    const names = Array.isArray(item.photo_names) ? item.photo_names : [];
    const selectedSet = new Set(item.selectedPhotoIndices);
    const selectedCount = photos.length ? photos.filter((_, i) => selectedSet.has(i)).length : 1;
    const total = photos.length || 1;
    const visibleLimit = Math.min(photos.length, item.visiblePhotoLimit || 40);
    const shownPhotos = photos.slice(0, visibleLimit);
    const curImgQual = getEffectiveImageQuality(item);
    const curImgFmt = getEffectiveImageFormat(item);

    const pfSt = formatPrefetchBtnState(item);
    const cachedSet = new Set(Array.isArray(item.prefetch?.cached) ? item.prefetch.cached : []);

    const prefetchBtn = photos.length > 0 && item.token
      ? `<button class="btn btn-secondary btn-xs lnk-prefetch-btn ${pfSt.cls}" type="button" data-lnk-prefetch="${idx}" title="Tải trước toàn bộ ảnh gốc vào bộ đệm đĩa để lướt Lightbox &amp; Tải Ảnh tức thì">${esc(pfSt.label)}</button>`
      : "";
    const bulkBtns = photos.length > 1
      ? `${prefetchBtn}
         <button class="btn btn-ghost btn-xs" type="button" data-lnk-photo-all="${idx}">Chọn tất cả</button>
         <button class="btn btn-ghost btn-xs" type="button" data-lnk-photo-none="${idx}">Bỏ chọn</button>`
      : prefetchBtn;

    const galleryHtml = photos.length
      ? `
        <div class="${useGrid ? "lnk-photo-grid" : "lnk-photo-strip"}">
          ${shownPhotos
            .map(
              (pUrl, pIdx) => `
              <div class="lnk-photo-chip ${selectedSet.has(pIdx) ? "selected" : ""} ${cachedSet.has(pIdx) ? "is-cached" : ""}" data-photo-idx="${pIdx}">
                <input type="checkbox" class="lnk-photo-chk" data-lnk-photo-chk="${idx}:${pIdx}" ${selectedSet.has(pIdx) ? "checked" : ""} title="Chọn ảnh #${pIdx + 1}" />
                <img src="${esc(thumbs[pIdx] || pUrl)}" alt="Ảnh ${pIdx + 1}" title="${esc(names[pIdx] || `Ảnh ${pIdx + 1}`)}" loading="lazy" data-lnk-open-photo="${idx}:${pIdx}" />
              </div>`,
            )
            .join("")}
        </div>
        ${photos.length > visibleLimit
          ? `<div class="lnk-load-more-row">
               <span class="fb-preview-status">Đang hiển thị ${visibleLimit}/${photos.length} ảnh</span>
               <button class="btn btn-secondary btn-xs" type="button" data-lnk-more-photos="${idx}">Hiện thêm ảnh (+40)</button>
             </div>`
          : ""}`
      : "";

    const loginNoteHtml = item.needs_login_hint
      ? `<div class="lnk-login-note">
           <span>Nếu ảnh chưa đủ sâu hãy đăng nhập để duyệt cookie</span>
           <button class="btn btn-secondary btn-xs" type="button" data-lnk-open-auth="${esc(item.url || "")}">Đăng nhập</button>
         </div>`
      : "";

    return `
      <div class="lnk-sec-box sec-image" data-lnk-img-sec="${idx}">
        <div class="lnk-sec-head">
          <div class="lnk-sec-title">
            <span class="lnk-sec-dot"></span>
            <span>Ảnh (${selectedCount}/${total})</span>
            ${item.has_fullres_resolver ? `<span class="badge ok">Ảnh gốc 4K</span>` : ""}
          </div>
          <div class="fb-btn-group">
            ${bulkBtns}
            <button class="btn btn-secondary btn-sm" type="button" data-lnk-view-img="${idx}">Xem ảnh</button>
            <button class="btn btn-primary btn-sm" type="button" data-lnk-dl-img="${idx}">Tải Ảnh (${selectedCount})</button>
          </div>
        </div>
        <div class="lnk-prefetch-bar ${pfSt.showBar ? "" : "hidden"}" data-lnk-prefetch-bar="${idx}">
          <div class="lnk-prefetch-fill" data-lnk-prefetch-fill="${idx}" style="width:${pfSt.pct}%"></div>
        </div>
        ${loginNoteHtml}
        <div class="lnk-img-controls">
          <select class="select lnk-img-qual-sel" data-lnk-img-qual="${idx}" title="Chọn mức phân giải khi tải ảnh">
            ${_imageQualityOptionsHtml(curImgQual)}
          </select>
          <select class="select lnk-img-fmt-sel" data-lnk-img-fmt="${idx}" title="Chọn định dạng ảnh xuất ra">
            ${_imageFormatOptionsHtml(curImgFmt)}
          </select>
        </div>
        ${galleryHtml}
      </div>`;
  }

  function buildArticleSectionHtml(item, idx) {
    const art = item.article || {};
    const defMode = state.lnkSettings?.render_mode || "reader";
    const defAssets = !!state.lnkSettings?.md_download_assets;
    const canPickRegion = item.source_kind !== "Facebook" && !art.is_transcript && Boolean(item.token);

    const ruleBadge = item.domain_rule_active
      ? `<span class="badge ok" title="Đang áp dụng vùng đã lưu cho ${esc(item.host || "")}">Theo vùng ${esc(item.host || "web")}</span>
         <button class="btn btn-ghost btn-xs" type="button" data-lnk-reset-rule="${idx}" title="Xóa quy tắc đã lưu">&times; vùng</button>`
      : art.region_applied
        ? `<span class="badge ok">Đã lọc vùng</span>`
        : "";

    const chapterCtrl = art.has_next_chapter
      ? `
        <label class="lnk-inline-opt">
          <span>Số chương:</span>
          <input type="number" class="input lnk-chap-input" data-lnk-chap="${idx}" min="1" max="30" value="1" />
        </label>`
      : "";

    return `
      <div class="lnk-sec-box sec-article" data-lnk-card="${idx}">
        <div class="lnk-sec-head">
          <div class="lnk-sec-title">
            <span class="lnk-sec-dot"></span>
            <span>Bài viết &middot; ${art.word_count || 0} từ${art.is_transcript ? " (Phụ đề YT)" : ""}${art.is_webnovel ? " &middot; Webnovel" : ""}</span>
            ${ruleBadge}
          </div>
          <div class="fb-btn-group">
            ${canPickRegion ? `<button class="btn btn-secondary btn-sm" type="button" data-lnk-pick-region="${idx}">Chọn vùng trên trang</button>` : ""}
            <button class="btn btn-secondary btn-sm" type="button" data-lnk-view-md="${idx}">Đọc .MD</button>
            <button class="btn btn-secondary btn-sm" type="button" data-lnk-ai="${idx}">Tóm tắt AI</button>
          </div>
        </div>
        <div class="lnk-check-row">
          <label class="lnk-fmt-chk"><input type="checkbox" data-lnk-fmt="${idx}" value="md" checked /> <span>File .MD</span></label>
          <label class="lnk-fmt-chk"><input type="checkbox" data-lnk-fmt="${idx}" value="full_png" checked /> <span>1 ảnh dài (PNG)</span></label>
          <label class="lnk-fmt-chk"><input type="checkbox" data-lnk-fmt="${idx}" value="sliced_png" /> <span>Chuỗi ảnh cắt</span></label>
        </div>
        <div class="lnk-opt-row">
          <select class="select lnk-mode-sel" data-lnk-mode="${idx}" title="Chế độ render trang">
            <option value="reader" ${defMode === "reader" ? "selected" : ""}>Chế độ đọc sạch (Reader)</option>
            <option value="original" ${defMode === "original" ? "selected" : ""}>Web gốc (Original)</option>
          </select>
          <label class="lnk-inline-opt" title="Lưu thêm ảnh minh họa vào thư mục assets/ bên cạnh file .md">
            <input type="checkbox" data-lnk-assets="${idx}" ${defAssets ? "checked" : ""} />
            <span>Kèm ảnh (.md)</span>
          </label>
          ${chapterCtrl}
          <button class="btn btn-primary btn-sm" type="button" data-lnk-export-art="${idx}">Xuất Bài viết</button>
        </div>
      </div>`;
  }

  // --- Main Results Renderer (All-List <-> 3-Section Detail Widget, and Focused Asset Tabs) ---
  function renderResults() {
    const grid = $("#lnkResultGrid");
    const count = $("#lnkResultCount");
    const status = $("#lnkScanStatus");
    if (!grid) return;

    const allItems = state.lnkPreviews || [];
    const activeFilter = state.lnkFilter || "all";
    $$("#lnkFilterGroup .lnk-filter-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.filter === activeFilter);
    });

    if (!allItems.length) {
      state.lnkSelectedIdx = -1;
      if (count) count.textContent = "0";
      if (status) {
        status.textContent = "";
        status.classList.add("hidden");
      }
      grid.innerHTML = `
        <div class="lnk-empty-hero">
          <div class="lnk-empty-title">Dán đường dẫn ở cột trái rồi bấm <strong>Quét Link</strong></div>
          <p class="lnk-empty-sub">Tab <strong>Tất cả</strong> hiển thị danh sách từng đường dẫn — bấm vào để mở widget chi tiết tách rõ <strong>Video</strong>, <strong>Ảnh</strong>, <strong>Bài viết</strong>. Hoặc chọn riêng từng tab để xem gọn theo loại.</p>
        </div>`;
      return;
    }

    // 1. Inside "Tất cả" with a selected URL -> Dedicated 3-Section Detail Widget
    if (activeFilter === "all" && state.lnkSelectedIdx >= 0 && state.lnkSelectedIdx < allItems.length) {
      const idx = state.lnkSelectedIdx;
      const item = allItems[idx];
      if (count) count.textContent = `1 / ${allItems.length}`;
      const avail = Array.isArray(item.available_types) ? item.available_types : [];
      const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
      const hasVideo = !!item.has_video || avail.includes("video");
      const hasImages = photos.length > 0 || avail.includes("image");
      const hasArticle = !!item.has_article || avail.includes("article");
      const canPreviewLb = Boolean(item.thumb_proxy_url || photos.length || (item.has_video && item.video_proxy_url));

      const typePills = avail
        .map((t) => `<span class="lnk-type-pill ${esc(t)}">${esc(_typeBadgeLabel(t))}</span>`)
        .join("");
      const thumbHtml = item.thumb_proxy_url
        ? `<img src="${esc(item.thumb_proxy_url)}" alt="${esc(item.title || "preview")}" />`
        : `<div class="fb-thumb-placeholder">${hasArticle ? "DOC" : item.has_video ? "VID" : "LNK"}</div>`;

      grid.innerHTML = `
        <div class="lnk-detail-widget">
          <div class="lnk-detail-bar">
            <button class="btn btn-secondary btn-sm" type="button" data-lnk-back-list="1">&larr; Tất cả đường dẫn (${allItems.length})</button>
            <div class="fb-btn-group">
              ${item.deep_scanned ? `<span class="badge ok">Đã quét sâu</span>` : ""}
              ${item.used_auth_profile ? `<span class="badge ok">Đã đăng nhập</span>` : ""}
              <button class="btn btn-ghost btn-sm" type="button" data-lnk-remove="${idx}">Bỏ thẻ này</button>
            </div>
          </div>

          <div class="lnk-detail-header">
            <div class="lnk-thumb-mini ${canPreviewLb ? "clickable" : ""}" ${canPreviewLb ? `data-lnk-thumb-open="${idx}"` : ""}>
              ${thumbHtml}
            </div>
            <div class="lnk-card-info">
              <div class="lnk-meta-row">
                <span class="badge">${esc(item.source_kind || "Web")}</span>
                ${typePills}
              </div>
              <h3 class="lnk-card-title">${esc(item.title || item.url)}</h3>
              <a class="lnk-card-url" href="${esc(item.url)}" target="_blank" rel="noopener">${esc(item.url)}</a>
              ${item.error ? `<div class="fb-preview-err">${esc(item.error)}</div>` : item.description ? `<p class="lnk-card-desc">${esc(item.description)}</p>` : ""}
            </div>
          </div>

          ${hasVideo ? buildVideoSectionHtml(item, idx) : ""}
          ${hasImages ? buildImageSectionHtml(item, idx, true) : ""}
          ${hasArticle ? buildArticleSectionHtml(item, idx) : ""}
        </div>`;
      return;
    }

    // 2. Inside "Tất cả" overview list -> Clean list of scanned URLs
    if (activeFilter === "all") {
      if (count) count.textContent = String(allItems.length);
      grid.innerHTML = allItems
        .map((item, idx) => {
          const avail = Array.isArray(item.available_types) ? item.available_types : [];
          const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
          const art = item.article || {};
          const summaryPills = [
            item.has_video ? `<span class="lnk-type-pill video">Video${item.duration ? ` · ${esc(formatDuration(item.duration))}` : ""}</span>` : "",
            photos.length > 0 ? `<span class="lnk-type-pill image">Ảnh (${photos.length})</span>` : "",
            item.has_article ? `<span class="lnk-type-pill article">Bài viết (${art.word_count || 0} từ)</span>` : "",
          ].filter(Boolean).join("");
          const thumbHtml = item.thumb_proxy_url
            ? `<img src="${esc(item.thumb_proxy_url)}" alt="${esc(item.title || "preview")}" loading="lazy" />`
            : `<div class="fb-thumb-placeholder">${item.has_article ? "DOC" : item.has_video ? "VID" : "LNK"}</div>`;

          return `
            <div class="lnk-link-row-card" data-lnk-open-detail="${idx}">
              <div class="lnk-thumb-mini">${thumbHtml}</div>
              <div class="lnk-link-row-body">
                <div class="lnk-meta-row">
                  <span class="badge">${esc(item.source_kind || "Web")}</span>
                  ${item.deep_scanned ? `<span class="badge ok">Quét sâu</span>` : ""}
                  ${item.used_auth_profile ? `<span class="badge ok">Đã đăng nhập</span>` : ""}
                  ${summaryPills}
                </div>
                <h3 class="lnk-card-title" title="${esc(item.title || "")}">${esc(item.title || item.url)}</h3>
                <div class="lnk-card-url">${esc(item.url)}</div>
                ${item.error ? `<div class="fb-preview-err">${esc(item.error)}</div>` : ""}
              </div>
              <div class="lnk-link-row-actions">
                <button class="btn btn-secondary btn-sm" type="button" data-lnk-open-detail="${idx}">Mở chi tiết &rarr;</button>
                <button class="btn btn-ghost btn-sm" type="button" data-lnk-remove="${idx}" title="Bỏ">&times;</button>
              </div>
            </div>`;
        })
        .join("");
      return;
    }

    // 3. Dedicated Focused Filter Tabs: "video" | "image" | "article" -> ONLY that asset per URL
    const filtered = allItems
      .map((item, idx) => ({ item, idx }))
      .filter(({ item }) => {
        const avail = Array.isArray(item.available_types) ? item.available_types : [];
        if (activeFilter === "video") return !!item.has_video || avail.includes("video");
        if (activeFilter === "image") return (item.photo_proxy_urls || []).length > 0 || avail.includes("image");
        if (activeFilter === "article") return !!item.has_article || avail.includes("article");
        return false;
      });

    if (count) count.textContent = String(filtered.length);
    if (!filtered.length) {
      grid.innerHTML = `<div class="empty-msg">Không có đường dẫn nào chứa <strong>${esc(_typeBadgeLabel(activeFilter))}</strong>.</div>`;
      return;
    }

    grid.innerHTML = filtered
      .map(({ item, idx }) => {
        const thumbHtml = item.thumb_proxy_url
          ? `<img src="${esc(item.thumb_proxy_url)}" alt="${esc(item.title || "")}" loading="lazy" />`
          : `<span class="badge">${esc(item.source_kind || "Web")}</span>`;
        let onlySection = "";
        if (activeFilter === "video") onlySection = buildVideoSectionHtml(item, idx);
        else if (activeFilter === "image") onlySection = buildImageSectionHtml(item, idx, true);
        else if (activeFilter === "article") onlySection = buildArticleSectionHtml(item, idx);

        return `
          <article class="lnk-focused-card" data-lnk-card="${idx}">
            <div class="lnk-focused-head">
              <div class="lnk-focused-thumb">${thumbHtml}</div>
              <div class="lnk-card-info">
                <h3 class="lnk-card-title" title="${esc(item.title || "")}">${esc(item.title || item.url)}</h3>
                <a class="lnk-card-url" href="${esc(item.url)}" target="_blank" rel="noopener">${esc(item.url)}</a>
              </div>
              <button class="btn btn-ghost btn-xs" type="button" data-lnk-open-detail="${idx}" title="Mở đủ 3 mục của link này">Chi tiết</button>
            </div>
            ${onlySection}
          </article>`;
      })
      .join("");
  }

  // --- Scan & Export Actions ---
  async function handleScan() {
    const input = $("#lnkUrlInput");
    const rawText = input ? input.value.trim() : "";
    if (!rawText) {
      toast("Hãy dán ít nhất 1 đường dẫn để quét.", "err");
      return;
    }
    const maxImages = Math.max(20, Math.min(1500, parseInt($("#lnkMaxImagesInput")?.value || "600", 10) || 600));
    const useAuth = $("#lnkUseAuthProfileChk") ? !!$("#lnkUseAuthProfileChk").checked : true;

    const btn = $("#lnkScanBtn");
    const status = $("#lnkScanStatus");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "Đang quét...";
    }
    if (status) {
      status.classList.remove("hidden");
      status.textContent = "Đang phân tích Video, Ảnh gốc và nội dung Bài viết...";
    }
    try {
      const data = await reqJson("/api/lnkscan/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: rawText,
          deep_scan: false,
          drill_down: true,
          max_images: maxImages,
          use_auth_profile: useAuth,
        }),
      });
      state.lnkPreviews = data.items || [];
      state.lnkSelectedIdx = -1;
      if (status) {
        status.textContent = `Đã quét xong ${state.lnkPreviews.length} đường dẫn.`;
      }
      renderResults();
    } catch (e) {
      if (status) {
        status.textContent = "";
        status.classList.add("hidden");
      }
      toast(e.message, "err");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "Quét Link";
      }
    }
  }

  async function enqueueExport(payload, triggerBtn = null) {
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const res = await reqJson("/api/lnkscan/export", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      toast(`Đã thêm tác vụ xuất ${_targetBadgeLabel(res.task?.target || payload.target)}.`, "ok");
      await refreshTasks();
    } catch (e) {
      toast(e.message, "err");
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  // --- Tasks Polling ---
  async function refreshTasks() {
    try {
      const data = await reqJson("/api/lnkscan/tasks");
      const items = data.items || [];
      const sig = JSON.stringify(
        items.map((t) => [t.id, t.status, t.progress, t.detail, t.output_path]),
      );
      if (sig === state.lastLnkTasksSig) return;
      state.lastLnkTasksSig = sig;
      const list = $("#lnkTasksList");
      if (!list) return;
      if (!items.length) {
        list.innerHTML = `<div class="empty-msg">Chưa có tác vụ xuất hay tải nào.</div>`;
        return;
      }
      list.innerHTML = items
        .map((t) => {
          const badgeClass =
            t.status === "completed" ? "ok" : t.status === "failed" ? "err" : "run";
          const stLabel =
            t.status === "completed"
              ? "Xong"
              : t.status === "failed"
                ? "Lỗi"
                : t.status === "running"
                  ? "Đang chạy"
                  : "Chờ";
          const openBtn = t.output_path
            ? `<button class="btn btn-secondary btn-xs" type="button" data-lnk-open="${esc(t.output_path)}">Mở</button>`
            : "";
          return `
            <div class="task-row">
              <div class="task-info">
                <div class="task-title" title="${esc(t.url)}">
                  <span class="badge">${esc(_targetBadgeLabel(t.target))}</span>
                  ${esc(t.title || t.url)}
                </div>
                <div class="task-sub">${t.progress || 0}% &middot; ${esc(t.detail || "")}</div>
              </div>
              <div class="task-actions">
                <span class="badge ${badgeClass}">${stLabel}</span>
                ${openBtn}
              </div>
            </div>`;
        })
        .join("");
    } catch {}
  }

  // --- Bind Events ---
  $("#lnkToggleSettingsBtn")?.addEventListener("click", openSettingsModal);
  $("#lnkSettingsCloseBtn")?.addEventListener("click", closeSettingsModal);
  $("#lnkSettingsCancelBtn")?.addEventListener("click", closeSettingsModal);
  $("#lnkSettingsModal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "lnkSettingsModal") closeSettingsModal();
  });

  $("#lnkOpenFolderBtn")?.addEventListener("click", async () => {
    await reqJson("/api/lnkscan/open-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: $("#lnkDirInput")?.value.trim() || null }),
    }).catch((e) => toast(e.message, "err"));
  });

  $("#lnkPickDirBtn")?.addEventListener("click", async () => {
    const nat = nativeApi();
    if (!nat || !nat.pick_folder) return;
    const p = await nat.pick_folder($("#lnkDirInput")?.value || "");
    if (p && $("#lnkDirInput")) $("#lnkDirInput").value = p;
  });

  $("#lnkPickCookiesBtn")?.addEventListener("click", async () => {
    const nat = nativeApi();
    if (!nat || !nat.pick_files) return;
    const picked = await nat.pick_files(false, ["Tệp Cookies (*.txt)|*.txt"]);
    if (picked && picked.length && $("#lnkCookiesInput")) {
      $("#lnkCookiesInput").value = picked[0];
    }
  });

  $("#lnkPasteBtn")?.addEventListener("click", async () => {
    try {
      const txt = await navigator.clipboard.readText();
      if ($("#lnkUrlInput") && txt) $("#lnkUrlInput").value = txt;
    } catch {
      toast("Hãy nhấn Ctrl+V trực tiếp vào ô nhập link.", "err");
    }
  });

  $("#lnkScanBtn")?.addEventListener("click", handleScan);
  $("#lnkQualitySelect")?.addEventListener("change", () => {
    const mapped = _mapUnifiedQuality($("#lnkQualitySelect")?.value || "original");
    if (!state.lnkSettings) state.lnkSettings = {};
    state.lnkSettings.quality = mapped.video;
    state.lnkSettings.image_quality = mapped.image;
    if ($("#lnkDefaultImgQuality")) $("#lnkDefaultImgQuality").value = mapped.image;
    for (const it of state.lnkPreviews || []) {
      it.selectedImgQuality = mapped.image;
    }
    renderResults();
    const lbModal = $("#fbLightbox");
    if (lbModal && !lbModal.classList.contains("hidden") && state.fbLightbox?.mode === "photo") {
      renderLightbox();
    }
  });
  $("#lnkSaveSettingsBtn")?.addEventListener("click", async () => {
    try {
      await saveSettings();
      closeSettingsModal();
      renderResults();
    } catch (e) {
      toast(e.message, "err");
    }
  });

  $("#lnkClearResultsBtn")?.addEventListener("click", () => {
    state.lnkPreviews = [];
    state.lnkSelectedIdx = -1;
    reqJson("/api/lnkscan/cache", { method: "DELETE" }).catch(() => {});
    renderResults();
  });

  $("#lnkClearDoneBtn")?.addEventListener("click", async () => {
    await reqJson("/api/lnkscan/tasks/clear", { method: "POST" }).catch(() => {});
    state.lastLnkTasksSig = "";
    refreshTasks();
  });

  $("#lnkFilterGroup")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-filter]");
    if (!btn) return;
    state.lnkFilter = btn.dataset.filter || "all";
    state.lnkSelectedIdx = -1;
    renderResults();
  });

  $("#lnkResultGrid")?.addEventListener("change", (ev) => {
    const qualSel = ev.target.closest("[data-lnk-img-qual]");
    if (qualSel) {
      const item = state.lnkPreviews[Number(qualSel.dataset.lnkImgQual)];
      if (item) {
        item.selectedImgQuality = qualSel.value;
        const lbModal = $("#fbLightbox");
        if (lbModal && !lbModal.classList.contains("hidden") && state.fbLightbox?.mode === "photo") {
          const curItem = state.lnkPreviews[state.fbLightbox.itemIndex];
          if (curItem === item) renderLightbox();
        }
      }
      return;
    }
    const fmtSel = ev.target.closest("[data-lnk-img-fmt]");
    if (fmtSel) {
      const item = state.lnkPreviews[Number(fmtSel.dataset.lnkImgFmt)];
      if (item) item.selectedImgFormat = fmtSel.value;
      return;
    }
    const chk = ev.target.closest("[data-lnk-photo-chk]");
    if (!chk) return;
    const [idxStr, pIdxStr] = String(chk.dataset.lnkPhotoChk || "").split(":");
    const item = state.lnkPreviews[Number(idxStr)];
    const pIdx = Number(pIdxStr);
    if (!item || Number.isNaN(pIdx)) return;
    const set = new Set(Array.isArray(item.selectedPhotoIndices) ? item.selectedPhotoIndices : []);
    if (chk.checked) set.add(pIdx);
    else set.delete(pIdx);
    item.selectedPhotoIndices = Array.from(set).sort((a, b) => a - b);
    renderResults();
  });

  $("#lnkResultGrid")?.addEventListener("click", async (ev) => {
    // Do not intercept checkbox clicks as row/thumb navigation
    if (ev.target && ev.target.matches("[data-lnk-photo-chk]")) return;

    const backBtn = ev.target.closest("[data-lnk-back-list]");
    if (backBtn) {
      state.lnkSelectedIdx = -1;
      renderResults();
      return;
    }

    const rm = ev.target.closest("[data-lnk-remove]");
    if (rm) {
      const rIdx = Number(rm.dataset.lnkRemove);
      const removed = state.lnkPreviews[rIdx];
      if (removed?.token) {
        reqJson(`/api/lnkscan/cache?token=${encodeURIComponent(removed.token)}`, { method: "DELETE" }).catch(() => {});
      }
      state.lnkPreviews.splice(rIdx, 1);
      if (state.lnkSelectedIdx === rIdx) state.lnkSelectedIdx = -1;
      else if (state.lnkSelectedIdx > rIdx) state.lnkSelectedIdx -= 1;
      renderResults();
      return;
    }

    const pfBtn = ev.target.closest("[data-lnk-prefetch]");
    if (pfBtn) {
      togglePrefetchPhotos(Number(pfBtn.dataset.lnkPrefetch));
      return;
    }

    const morePh = ev.target.closest("[data-lnk-more-photos]");
    if (morePh) {
      const item = state.lnkPreviews[Number(morePh.dataset.lnkMorePhotos)];
      if (item) {
        item.visiblePhotoLimit = (item.visiblePhotoLimit || 40) + 40;
        renderResults();
      }
      return;
    }

    const selAll = ev.target.closest("[data-lnk-photo-all]");
    if (selAll) {
      const item = state.lnkPreviews[Number(selAll.dataset.lnkPhotoAll)];
      if (item) {
        item.selectedPhotoIndices = (item.photo_proxy_urls || []).map((_, i) => i);
        renderResults();
      }
      return;
    }

    const selNone = ev.target.closest("[data-lnk-photo-none]");
    if (selNone) {
      const item = state.lnkPreviews[Number(selNone.dataset.lnkPhotoNone)];
      if (item) {
        item.selectedPhotoIndices = [];
        renderResults();
      }
      return;
    }

    const openPh = ev.target.closest("[data-lnk-open-photo]");
    if (openPh) {
      const [iStr, pStr] = String(openPh.dataset.lnkOpenPhoto || "").split(":");
      openLightbox(Number(iStr), "photo", Number(pStr) || 0);
      return;
    }

    const resetRule = ev.target.closest("[data-lnk-reset-rule]");
    if (resetRule) {
      const item = state.lnkPreviews[Number(resetRule.dataset.lnkResetRule)];
      if (item?.host) {
        await reqJson(`/api/lnkscan/domain-rule?host=${encodeURIComponent(item.host)}`, { method: "DELETE" }).catch(() => {});
        item.domain_rule_active = false;
        renderResults();
        toast(`Đã xóa quy tắc vùng cho ${item.host}.`, "ok");
      }
      return;
    }

    const openAuthBtn = ev.target.closest("[data-lnk-open-auth]");
    if (openAuthBtn) {
      const rawUrl = String(openAuthBtn.dataset.lnkOpenAuth || "").trim();
      if (rawUrl && $("#lnkAuthUrlInput")) {
        try {
          const u = new URL(rawUrl);
          $("#lnkAuthUrlInput").value = `${u.protocol}//${u.host}`;
        } catch {
          $("#lnkAuthUrlInput").value = rawUrl;
        }
      }
      openAuthModal();
      return;
    }

    const pickBtn = ev.target.closest("[data-lnk-pick-region]");
    if (pickBtn) {
      openVisualPicker(Number(pickBtn.dataset.lnkPickRegion));
      return;
    }

    const thumbOpen = ev.target.closest("[data-lnk-thumb-open]");
    if (thumbOpen) {
      openLightbox(Number(thumbOpen.dataset.lnkThumbOpen), "auto", 0);
      return;
    }

    const viewVid = ev.target.closest("[data-lnk-view-video]");
    if (viewVid) {
      openLightbox(Number(viewVid.dataset.lnkViewVideo), "video", 0);
      return;
    }

    const viewImg = ev.target.closest("[data-lnk-view-img]");
    if (viewImg) {
      openLightbox(Number(viewImg.dataset.lnkViewImg), "photo", 0);
      return;
    }

    const dlVid = ev.target.closest("[data-lnk-dl-video]");
    if (dlVid) {
      const item = state.lnkPreviews[Number(dlVid.dataset.lnkDlVideo)];
      if (!item) return;
      enqueueExport(
        {
          token: item.token || "",
          url: item.url,
          target: "video",
          quality: _mapUnifiedQuality($("#lnkQualitySelect")?.value || "original").video,
        },
        dlVid,
      );
      return;
    }

    const dlImg = ev.target.closest("[data-lnk-dl-img]");
    if (dlImg) {
      const idx = Number(dlImg.dataset.lnkDlImg);
      const item = state.lnkPreviews[idx];
      if (!item) return;
      const photos = Array.isArray(item.photo_proxy_urls) ? item.photo_proxy_urls : [];
      const chosen = Array.isArray(item.selectedPhotoIndices) ? item.selectedPhotoIndices : null;
      if (photos.length > 0 && chosen && chosen.length === 0) {
        toast("Hãy chọn ít nhất 1 ảnh để tải.", "err");
        return;
      }
      const secEl = dlImg.closest(`[data-lnk-img-sec="${idx}"]`) || dlImg.closest(".sec-image");
      const qVal = secEl?.querySelector(`[data-lnk-img-qual="${idx}"]`)?.value || getEffectiveImageQuality(item);
      const fVal = secEl?.querySelector(`[data-lnk-img-fmt="${idx}"]`)?.value || getEffectiveImageFormat(item);
      enqueueExport(
        {
          token: item.token || "",
          url: item.url,
          target: "images",
          photo_indices: chosen,
          image_quality: qVal,
          image_format: fVal,
        },
        dlImg,
      );
      return;
    }

    const viewMd = ev.target.closest("[data-lnk-view-md]");
    if (viewMd) {
      const item = state.lnkPreviews[Number(viewMd.dataset.lnkViewMd)];
      if (item) openMarkdownModal(item);
      return;
    }

    const aiBtn = ev.target.closest("[data-lnk-ai]");
    if (aiBtn) {
      const item = state.lnkPreviews[Number(aiBtn.dataset.lnkAi)];
      if (!item) return;
      aiBtn.disabled = true;
      const oldTxt = aiBtn.textContent;
      aiBtn.textContent = "Đang tóm tắt...";
      try {
        const res = await reqJson("/api/lnkscan/summarize", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token: item.token }),
        });
        openMarkdownModal(item, res.summary, res.title);
      } catch (e) {
        toast(e.message, "err");
      } finally {
        aiBtn.disabled = false;
        aiBtn.textContent = oldTxt;
      }
      return;
    }

    const expArt = ev.target.closest("[data-lnk-export-art]");
    if (expArt) {
      const idx = Number(expArt.dataset.lnkExportArt);
      const item = state.lnkPreviews[idx];
      if (!item) return;
      const cardEl = expArt.closest(`[data-lnk-card="${idx}"]`);
      const formats = [];
      cardEl?.querySelectorAll(`input[data-lnk-fmt="${idx}"]:checked`).forEach((chk) => {
        formats.push(chk.value);
      });
      if (!formats.length) {
        toast("Hãy chọn ít nhất 1 định dạng (File .MD, 1 ảnh dài hoặc Chuỗi ảnh cắt).", "err");
        return;
      }
      const modeSel = cardEl?.querySelector(`[data-lnk-mode="${idx}"]`);
      const assetsChk = cardEl?.querySelector(`[data-lnk-assets="${idx}"]`);
      const chapInput = cardEl?.querySelector(`[data-lnk-chap="${idx}"]`);
      enqueueExport(
        {
          token: item.token || "",
          url: item.url,
          target: "article",
          formats,
          render_mode: modeSel?.value || "reader",
          download_assets: !!assetsChk?.checked,
          chapter_count: Math.max(1, Math.min(30, parseInt(chapInput?.value || "1", 10) || 1)),
        },
        expArt,
      );
      return;
    }

    const openDetail = ev.target.closest("[data-lnk-open-detail]");
    if (openDetail) {
      state.lnkFilter = "all";
      state.lnkSelectedIdx = Number(openDetail.dataset.lnkOpenDetail);
      renderResults();
    }
  });

  $("#lnkTasksList")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-lnk-open]");
    if (!btn) return;
    reqJson("/api/lnkscan/open-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: btn.dataset.lnkOpen }),
    }).catch((e) => toast(e.message, "err"));
  });

  // Visual Picker interactions (4 flexible modes: range, blocks, lasso, box)
  $("#lnkPickerCloseBtn")?.addEventListener("click", closeVisualPicker);
  $("#lnkPickerModal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "lnkPickerModal") closeVisualPicker();
  });
  $("#lnkPickerResetSelBtn")?.addEventListener("click", resetPickerSelection);
  $("#lnkPickerApplyBtn")?.addEventListener("click", applyPickedRegion);
  $("#lnkPickerModeGroup")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-pick-mode]");
    if (!btn) return;
    const nextMode = btn.dataset.pickMode || "range";
    if (nextMode === picker.mode) return;
    picker.mode = nextMode;
    // Keep selectedBlockIds when switching between blocks/lasso/box so user can refine smoothly!
    picker.dragging = false;
    picker.dragOp = null;
    if (nextMode !== "box") picker.cropBox = null;
    if (nextMode !== "lasso") picker.polygon = [];
    if (nextMode !== "range") {
      picker.startBlockId = null;
      picker.endBlockId = null;
    }
    renderPickerOverlay();
  });

  const canvasEl = $("#lnkPickerCanvas");
  const dragBoxEl = $("#lnkPickerDragBox");

  function getCanvasRatio(ev) {
    if (!canvasEl) return null;
    const rect = canvasEl.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    return {
      rx: Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width)),
      ry: Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height)),
    };
  }

  function recomputeBoxSelection() {
    if (!picker.cropBox) return;
    const hit = [];
    for (const b of picker.blocks) {
      if (blockHitsCropBox(b, picker.cropBox)) hit.push(b.id);
    }
    applySelectionWithModifier(hit, picker.dragModifier);
    syncPickerBoxVisual();
    syncPickerBlockClasses();
  }

  function recomputeLassoSelection() {
    if (!picker.polygon || picker.polygon.length < 3) return;
    const hit = [];
    for (const b of picker.blocks) {
      if (blockHitsPolygon(b, picker.polygon)) hit.push(b.id);
    }
    applySelectionWithModifier(hit, picker.dragModifier);
    syncPickerLassoVisual();
    syncPickerBlockClasses();
  }

  canvasEl?.addEventListener("mousemove", (ev) => {
    if (picker.dragging || (picker.mode !== "range" && picker.mode !== "blocks")) return;
    const pos = getCanvasRatio(ev);
    if (!pos) return;
    const hoverBlk = findBlockAtRatio(pos.rx, pos.ry);
    $$("#lnkPickerOverlay .lnk-pick-block.hover").forEach((el) => el.classList.remove("hover"));
    if (hoverBlk) {
      const domBlk = canvasEl.querySelector(`[data-block-id="${hoverBlk.id}"]`);
      domBlk?.classList.add("hover");
    }
  });

  canvasEl?.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0) return;
    const pos = getCanvasRatio(ev);
    if (!pos) return;

    if (picker.mode === "range") {
      selectRangeBlock(findBlockAtRatio(pos.rx, pos.ry));
      return;
    }
    if (picker.mode === "blocks") {
      toggleSingleBlock(findBlockAtRatio(pos.rx, pos.ry));
      return;
    }

    picker.dragModifier = ev.altKey ? "sub" : ev.shiftKey ? "add" : "replace";
    picker.baseSelectedIds = new Set(picker.selectedBlockIds);
    picker.dragStartX = pos.rx;
    picker.dragStartY = pos.ry;

    if (picker.mode === "lasso") {
      ev.preventDefault();
      picker.dragging = true;
      picker.dragOp = "lasso";
      picker.polygon = [[pos.rx, pos.ry]];
      syncPickerLassoVisual();
      return;
    }

    if (picker.mode === "box") {
      ev.preventDefault();
      const handleEl = ev.target.closest?.(".lnk-box-handle");
      if (handleEl && picker.cropBox) {
        picker.dragging = true;
        picker.dragOp = handleEl.dataset.dir || "se";
        picker.dragOrigBox = { ...picker.cropBox };
        return;
      }
      if (dragBoxEl && !dragBoxEl.classList.contains("hidden") && ev.target === dragBoxEl && picker.cropBox) {
        picker.dragging = true;
        picker.dragOp = "move";
        picker.dragOrigBox = { ...picker.cropBox };
        return;
      }
      // Start drawing a brand new resizable box
      picker.dragging = true;
      picker.dragOp = "draw";
      picker.cropBox = { left: pos.rx, top: pos.ry, right: pos.rx, bottom: pos.ry };
      syncPickerBoxVisual();
    }
  });

  window.addEventListener("mousemove", (ev) => {
    if (!picker.dragging || !canvasEl) return;
    const pos = getCanvasRatio(ev);
    if (!pos) return;

    if (picker.dragOp === "lasso") {
      const last = picker.polygon[picker.polygon.length - 1];
      const dx = pos.rx - last[0];
      const dy = pos.ry - last[1];
      if (dx * dx + dy * dy >= 0.000018) {
        picker.polygon.push([pos.rx, pos.ry]);
        if (picker.polygon.length >= 3) {
          recomputeLassoSelection();
        } else {
          syncPickerLassoVisual();
        }
      }
      return;
    }

    if (picker.dragOp === "draw") {
      picker.cropBox = {
        left: Math.min(picker.dragStartX, pos.rx),
        top: Math.min(picker.dragStartY, pos.ry),
        right: Math.max(picker.dragStartX, pos.rx),
        bottom: Math.max(picker.dragStartY, pos.ry),
      };
      recomputeBoxSelection();
      return;
    }

    if (picker.dragOp === "move" && picker.dragOrigBox) {
      const orig = picker.dragOrigBox;
      const bw = orig.right - orig.left;
      const bh = orig.bottom - orig.top;
      const dx = pos.rx - picker.dragStartX;
      const dy = pos.ry - picker.dragStartY;
      const left = Math.max(0, Math.min(1 - bw, orig.left + dx));
      const top = Math.max(0, Math.min(1 - bh, orig.top + dy));
      picker.cropBox = { left, top, right: left + bw, bottom: top + bh };
      recomputeBoxSelection();
      return;
    }

    // 8-handle resize ("nw", "n", "ne", "e", "se", "s", "sw", "w")
    if (picker.dragOrigBox && picker.dragOp) {
      const orig = picker.dragOrigBox;
      const dir = picker.dragOp;
      let { left, top, right, bottom } = orig;
      const minSize = 0.015;
      if (dir.includes("w")) left = Math.max(0, Math.min(right - minSize, pos.rx));
      if (dir.includes("e")) right = Math.min(1, Math.max(left + minSize, pos.rx));
      if (dir.includes("n")) top = Math.max(0, Math.min(bottom - minSize, pos.ry));
      if (dir.includes("s")) bottom = Math.min(1, Math.max(top + minSize, pos.ry));
      picker.cropBox = { left, top, right, bottom };
      recomputeBoxSelection();
    }
  });

  window.addEventListener("mouseup", (ev) => {
    if (!picker.dragging || !canvasEl) return;
    const op = picker.dragOp;
    picker.dragging = false;
    picker.dragOp = null;
    picker.dragOrigBox = null;

    if (op === "lasso") {
      if (picker.polygon.length < 3) {
        picker.polygon = [];
        syncPickerLassoVisual();
        return;
      }
      recomputeLassoSelection();
      return;
    }

    if (op === "draw" && picker.cropBox) {
      const bw = (picker.cropBox.right - picker.cropBox.left) * picker.pageWidth;
      const bh = (picker.cropBox.bottom - picker.cropBox.top) * picker.pageHeight;
      if (bw < 10 || bh < 10) {
        picker.cropBox = null;
        syncPickerBoxVisual();
        return;
      }
      recomputeBoxSelection();
    }
  });

  // Lightbox bindings (smooth pan & zoom)
  $("#fbLbCloseBtn")?.addEventListener("click", closeLightbox);
  $("#fbLbPrevBtn")?.addEventListener("click", () => stepPhoto(-1));
  $("#fbLbNextBtn")?.addEventListener("click", () => stepPhoto(1));
  $("#fbLbZoomOutBtn")?.addEventListener("click", () => {
    const lb = state.fbLightbox;
    if (!lb || lb.mode !== "photo") return;
    zoomAtPoint((lb.scale || 1) / 1.25);
  });
  $("#fbLbZoomInBtn")?.addEventListener("click", () => {
    const lb = state.fbLightbox;
    if (!lb || lb.mode !== "photo") return;
    zoomAtPoint((lb.scale || 1) * 1.25);
  });
  $("#fbLbZoomPctBtn")?.addEventListener("click", () => {
    if (state.fbLightbox?.mode !== "photo") return;
    resetLightboxTransform();
    applyLightboxTransform(true);
  });
  $("#fbLbZoomOneBtn")?.addEventListener("click", zoomToNative1to1);

  const lbWrap = $("#fbLbMediaWrap");
  lbWrap?.addEventListener(
    "wheel",
    (ev) => {
      const lb = state.fbLightbox;
      if (!lb || lb.mode !== "photo") return;
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.15 : 1 / 1.15;
      zoomAtPoint((lb.scale || 1) * factor, ev.clientX, ev.clientY, false);
    },
    { passive: false },
  );
  lbWrap?.addEventListener("mousedown", (ev) => {
    const lb = state.fbLightbox;
    if (ev.button !== 0 || !lb || lb.mode !== "photo" || (lb.scale || 1) <= 1.01) return;
    if (ev.target?.id !== "fbLbImg" && ev.target?.id !== "fbLbMediaWrap") return;
    ev.preventDefault();
    lb.dragging = true;
    lb.dragMoved = false;
    lb.dragStartX = ev.clientX;
    lb.dragStartY = ev.clientY;
    lb.origPanX = lb.panX || 0;
    lb.origPanY = lb.panY || 0;
    applyLightboxTransform(false);
  });
  window.addEventListener("mousemove", (ev) => {
    const lb = state.fbLightbox;
    if (!lb || !lb.dragging) return;
    const dx = ev.clientX - lb.dragStartX;
    const dy = ev.clientY - lb.dragStartY;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) lb.dragMoved = true;
    lb.panX = (lb.origPanX || 0) + dx;
    lb.panY = (lb.origPanY || 0) + dy;
    applyLightboxTransform(false);
  });
  window.addEventListener("mouseup", () => {
    const lb = state.fbLightbox;
    if (!lb || !lb.dragging) return;
    lb.dragging = false;
    applyLightboxTransform(false);
  });
  $("#fbLbImg")?.addEventListener("dblclick", (ev) => {
    const lb = state.fbLightbox;
    if (!lb || lb.mode !== "photo") return;
    if ((lb.scale || 1) > 1.05) {
      resetLightboxTransform();
      applyLightboxTransform(true);
    } else {
      zoomAtPoint(2.2, ev.clientX, ev.clientY, true);
    }
  });

  $("#fbLbImgQualitySel")?.addEventListener("change", (ev) => {
    const lb = state.fbLightbox;
    const item = lb ? state.lnkPreviews[lb.itemIndex] : null;
    if (!item || lb.mode !== "photo") return;
    const val = ev.target.value || "original";
    item.selectedImgQuality = val;
    const qSel = $("#lnkQualitySelect");
    if (qSel && Array.from(qSel.options).some((o) => o.value === val)) {
      qSel.value = val;
    }
    if (state.lnkSettings) state.lnkSettings.image_quality = val;
    if ($("#lnkDefaultImgQuality")) $("#lnkDefaultImgQuality").value = val;
    renderLightbox();
    renderResults();
  });

  $("#fbLbQualityBtn")?.addEventListener("click", () => {
    const lb = state.fbLightbox;
    const item = state.lnkPreviews[lb.itemIndex];
    if (!item || lb.mode !== "video" || !item.video_hd_proxy_url) return;
    setVideoQuality(item, !lb.videoHd);
  });
  $("#fbLbStrip")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-lb-idx]");
    if (!btn) return;
    state.fbLightbox.photoIndex = Number(btn.dataset.lbIdx) || 0;
    resetLightboxTransform();
    renderLightbox();
  });
  $("#fbLbDownloadBtn")?.addEventListener("click", () => {
    const lb = state.fbLightbox;
    const item = state.lnkPreviews[lb.itemIndex];
    if (!item) return;
    const target = lb.mode === "video" ? "video" : "images";
    enqueueExport({
      token: item.token || "",
      url: item.url,
      target,
      quality: _mapUnifiedQuality($("#lnkQualitySelect")?.value || "original").video,
      image_quality: getEffectiveImageQuality(item),
      image_format: getEffectiveImageFormat(item),
    });
  });
  $("#fbLightbox")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "fbLightbox") closeLightbox();
  });

  // Markdown modal bindings
  $("#lnkMdCloseBtn")?.addEventListener("click", closeMarkdownModal);
  $("#lnkMdModal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "lnkMdModal") closeMarkdownModal();
  });
  $("#lnkMdCopyBtn")?.addEventListener("click", async () => {
    const txt = $("#lnkMdContent")?.textContent || "";
    try {
      await navigator.clipboard.writeText(txt);
      toast("Đã sao chép Markdown.", "ok");
    } catch {
      toast("Không thể sao chép tự động.", "err");
    }
  });

  // Auth Profile modal bindings
  $("#lnkAuthProfileBtn")?.addEventListener("click", openAuthModal);
  $("#lnkAuthCloseBtn")?.addEventListener("click", closeAuthModal);
  $("#lnkAuthModal")?.addEventListener("click", (ev) => {
    if (ev.target && ev.target.id === "lnkAuthModal") closeAuthModal();
  });
  $("#lnkAuthQuickSites")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-auth-site]");
    if (!btn) return;
    if ($("#lnkAuthUrlInput")) $("#lnkAuthUrlInput").value = btn.dataset.authSite || "https://mypikpak.com";
  });
  $("#lnkAuthBrowserList")?.addEventListener("click", async (ev) => {
    const pill = ev.target.closest("[data-auth-browser]");
    if (!pill) return;
    const bId = pill.dataset.authBrowser || "auto";
    if (!state.lnkSettings) state.lnkSettings = {};
    state.lnkSettings.auth_browser = bId;
    await saveSettings(true).catch(() => {});
    await refreshAuthStatus(bId);
  });
  $("#lnkAuthRefreshBtn")?.addEventListener("click", async () => {
    await refreshAuthStatus();
    toast("Đã cập nhật trạng thái phiên đăng nhập.", "ok");
  });
  $("#lnkAuthOpenBtn")?.addEventListener("click", async () => {
    const target = $("#lnkAuthUrlInput")?.value.trim() || "https://mypikpak.com";
    const bId = state.lnkSettings?.auth_browser || "auto";
    try {
      const st = await reqJson("/api/lnkscan/auth-profile/open", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: target, browser: bId === "auto" ? null : bId }),
      });
      renderAuthStatus(st);
      toast(`Đã mở ${st.selected_browser_name || "trình duyệt"}. Đăng nhập xong hãy đóng cửa sổ đó lại.`, "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  });
  $("#lnkAuthClearBtn")?.addEventListener("click", async () => {
    const bId = state.lnkSettings?.auth_browser || "";
    const q = bId && bId !== "auto" ? `?browser=${encodeURIComponent(bId)}` : "";
    try {
      const st = await reqJson(`/api/lnkscan/auth-profile${q}`, { method: "DELETE" });
      renderAuthStatus(st);
      toast("Đã xóa hồ sơ đăng nhập đã chọn.", "ok");
    } catch (e) {
      toast(e.message, "err");
    }
  });
  $("#lnkUseAuthProfileChk")?.addEventListener("change", () => {
    saveSettings(true).catch(() => {});
  });

  document.addEventListener("keydown", (ev) => {
    const settingsModal = $("#lnkSettingsModal");
    if (settingsModal && !settingsModal.classList.contains("hidden")) {
      if (ev.key === "Escape") {
        closeSettingsModal();
        return;
      }
    }
    const authModal = $("#lnkAuthModal");
    if (authModal && !authModal.classList.contains("hidden")) {
      if (ev.key === "Escape") {
        closeAuthModal();
        return;
      }
    }
    const pickModal = $("#lnkPickerModal");
    if (pickModal && !pickModal.classList.contains("hidden")) {
      if (ev.key === "Escape") {
        closeVisualPicker();
        return;
      }
    }
    const mdModal = $("#lnkMdModal");
    if (mdModal && !mdModal.classList.contains("hidden")) {
      if (ev.key === "Escape") {
        closeMarkdownModal();
        return;
      }
    }
    const lbModal = $("#fbLightbox");
    if (lbModal && !lbModal.classList.contains("hidden")) {
      if (ev.key === "Escape") closeLightbox();
      else if (ev.key === "ArrowLeft") stepPhoto(-1);
      else if (ev.key === "ArrowRight") stepPhoto(1);
      else if (state.fbLightbox?.mode === "photo") {
        if (ev.key === "+" || ev.key === "=") zoomAtPoint((state.fbLightbox.scale || 1) * 1.25);
        else if (ev.key === "-") zoomAtPoint((state.fbLightbox.scale || 1) / 1.25);
        else if (ev.key === "0") {
          resetLightboxTransform();
          applyLightboxTransform(true);
        }
      }
    }
  });

  function startPoll() {
    if (pollTimer) return;
    pollTimer = setInterval(() => {
      if (state.activeTab === "lnkscan") refreshTasks();
    }, 1500);
  }

  return {
    onEnter() {
      if (!settingsLoaded) loadSettings();
      refreshAuthStatus();
      refreshTasks();
      startPoll();
    },
    refreshTasks,
  };
}
