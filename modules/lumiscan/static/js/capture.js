import {
  state,
  $,
  nativeApi,
  reqJson,
  api,
  showToast,
  esc,
  formatCredits,
  formatSessionsHtml,
  formatBytes,
  importCoursesList,
} from "./core.js?v=3";

let initialized = false;
let ctxRef = null;

export function syncCaptureView() {
  const hasData = state.captureBatches.length > 0 || state.reviewCourses.length > 0;
  $("#captureLoading").classList.add("hidden");
  $("#captureDropzone").classList.toggle("hidden", hasData);
  $("#imageReviewPane").classList.toggle("hidden", !hasData);
  $("#btnClearCaptureAll").classList.toggle("hidden", !hasData);
}

export function closeImageLightbox() {
  $("#imageLightbox")?.classList.add("hidden");
}

function openImageLightbox() {
  const src = $("#imgPreviewEl")?.getAttribute("src");
  if (!src) return;
  $("#lightboxImg").src = src;
  $("#imageLightbox").classList.remove("hidden");
}

function applyImageZoom(mode) {
  state.imgZoom = mode;
  const stage = $("#imagePreviewStage");
  const img = $("#imgPreviewEl");
  if (!stage || !img) return;
  const isFit = mode === "fit";
  stage.classList.toggle("fit-mode", isFit);
  if (isFit) {
    img.style.width = "";
  } else {
    const scale = Math.max(0.5, Math.min(2.5, Number(mode) || 1));
    state.imgZoom = scale;
    const natW = img.naturalWidth || stage.clientWidth || 720;
    img.style.width = `${Math.round(natW * scale)}px`;
  }
  $("#btnZoomFit").classList.toggle("active", state.imgZoom === "fit");
  $("#btnZoom100").classList.toggle("active", state.imgZoom === 1);
  $("#btnZoom150").classList.toggle("active", state.imgZoom === 1.5);
}

function updateImagePreviewVisibility() {
  $("#imagePreviewBox").classList.toggle("hidden", !state.imgPreviewVisible);
  $("#btnTogglePreview").textContent = state.imgPreviewVisible ? "Ẩn ảnh gốc" : "Hiện ảnh gốc";
}

function setCaptureLoading(isLoading, label = "Đang khởi động OCR Worker và nhận diện ảnh...") {
  if (isLoading) {
    $("#captureDropzone").classList.add("hidden");
    $("#imageReviewPane").classList.add("hidden");
    $("#captureLoading").classList.remove("hidden");
    $("#captureLoadingText").textContent = label;
  } else {
    syncCaptureView();
  }
}

function clearImageState() {
  state.captureBatches = [];
  state.activeBatchId = null;
  state.reviewCourses = [];
  state.imgPreviewVisible = true;
  state.imgZoom = "fit";
  const imgEl = $("#imgPreviewEl");
  if (imgEl) {
    imgEl.onload = null;
    imgEl.removeAttribute("src");
    imgEl.style.width = "";
  }
  const metaEl = $("#imgMetaDims");
  if (metaEl) metaEl.textContent = "";
  const chips = $("#captureBatchChips");
  if (chips) chips.innerHTML = "";
  const tb = $("#reviewTableBody");
  if (tb) tb.innerHTML = "";
  closeImageLightbox();
  syncCaptureView();
}

function renderCaptureBatchChips() {
  const box = $("#captureBatchChips");
  if (!box) return;
  box.innerHTML = state.captureBatches
    .map((b) => {
      const active = b.batchId === state.activeBatchId ? "active" : "";
      return `
        <div class="batch-chip ${active}" data-batch-id="${esc(b.batchId)}">
          <span>Ảnh #${b.index}: ${esc(b.filename)}</span>
          <button type="button" class="batch-chip-close" data-remove-batch="${esc(b.batchId)}" title="Gỡ ảnh này">&times;</button>
        </div>
      `;
    })
    .join("");

  box.querySelectorAll(".batch-chip").forEach((chip) => {
    chip.addEventListener("click", (e) => {
      if (e.target.closest(".batch-chip-close")) return;
      selectCaptureBatch(chip.dataset.batchId);
    });
  });
  box.querySelectorAll(".batch-chip-close").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      removeCaptureBatch(btn.dataset.removeBatch);
    });
  });
}

function selectCaptureBatch(batchId) {
  const batch = state.captureBatches.find((b) => b.batchId === batchId);
  if (!batch) {
    const imgEl = $("#imgPreviewEl");
    if (imgEl) imgEl.removeAttribute("src");
    $("#imgMetaDims").textContent = "";
    renderCaptureBatchChips();
    return;
  }
  state.activeBatchId = batchId;
  $("#imgFormatBadge").textContent = batch.formatLabel || "Ảnh OCR";
  const imgEl = $("#imgPreviewEl");
  const sizeStr = formatBytes(batch.fileSize);
  $("#imgMetaDims").textContent = sizeStr ? `${batch.filename} · ${sizeStr}` : batch.filename;
  if (batch.previewDataUrl) {
    state.imgPreviewVisible = true;
    imgEl.onload = () => {
      const dims = imgEl.naturalWidth && imgEl.naturalHeight
        ? `${imgEl.naturalWidth} × ${imgEl.naturalHeight} px`
        : "";
      $("#imgMetaDims").textContent = [batch.filename, dims, sizeStr].filter(Boolean).join(" · ");
      applyImageZoom(state.imgZoom);
    };
    imgEl.src = batch.previewDataUrl;
    applyImageZoom("fit");
  } else {
    imgEl.removeAttribute("src");
  }
  updateImagePreviewVisibility();
  renderCaptureBatchChips();
}

function removeCaptureBatch(batchId) {
  state.captureBatches = state.captureBatches.filter((b) => b.batchId !== batchId);
  state.reviewCourses = state.reviewCourses.filter((c) => c._batchId !== batchId);
  if (state.activeBatchId === batchId) {
    const last = state.captureBatches[state.captureBatches.length - 1];
    state.activeBatchId = last ? last.batchId : null;
  }
  if (state.activeBatchId) {
    selectCaptureBatch(state.activeBatchId);
  } else {
    renderCaptureBatchChips();
  }
  renderImageReviewTable();
  syncCaptureView();
}

function updateImageReviewSummary() {
  const warnCount = state.reviewCourses.filter(
    (c) => (c.warnings && c.warnings.length > 0) || !c.sessions || c.sessions.length === 0
  ).length;
  const imgCount = state.captureBatches.length;
  const base = `${imgCount} ảnh · Cộng dồn ${state.reviewCourses.length} học phần`;
  $("#imgSummaryText").textContent = warnCount ? `${base} (${warnCount} cần kiểm tra)` : base;
}

function appendCaptureResult(res) {
  if (!res || res.cancelled) return;
  if (res.error) {
    showToast(res.error, "error");
    return;
  }
  const batchId = `bat_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
  const nextIdx = state.captureBatches.reduce((m, b) => Math.max(m, b.index), 0) + 1;
  state.captureBatches.push({
    batchId,
    index: nextIdx,
    filename: res.filename || `capture_${nextIdx}.png`,
    fileSize: res.file_size || 0,
    formatLabel: res.format_label || "Ảnh OCR",
    previewDataUrl: res.preview_data_url || "",
  });

  const incoming = JSON.parse(JSON.stringify(res.courses || []));
  incoming.forEach((c, i) => {
    c._batchId = batchId;
    c._batchIndex = nextIdx;
    c.source = "image_ocr";
    if (!c.id) c.id = `${batchId}_${i}`;
  });
  state.reviewCourses.push(...incoming);

  selectCaptureBatch(batchId);
  renderImageReviewTable();
  syncCaptureView();
  showToast(
    `Ảnh #${nextIdx}: nhận diện thêm ${incoming.length} học phần (Tổng chờ: ${state.reviewCourses.length})!`,
    "success"
  );
}

function renderImageReviewTable() {
  updateImageReviewSummary();
  const tbody = $("#reviewTableBody");
  if (!state.reviewCourses.length) {
    tbody.innerHTML =
      '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">Chưa tách được dòng nào. Nhấn "+ Thêm dòng" để nhập nhanh hoặc thử ảnh rõ hơn.</td></tr>';
    return;
  }

  tbody.innerHTML = state.reviewCourses
    .map((c, idx) => {
      const hasWarn = (c.warnings && c.warnings.length > 0) || !c.sessions || c.sessions.length === 0;
      return `
        <tr class="${hasWarn ? "row-warn" : ""}" data-idx="${idx}">
          <td><input class="cell-input" data-field="code" value="${esc(c.code)}" /></td>
          <td>
            <input class="cell-input" data-field="name" value="${esc(c.name)}" />
            ${c.warnings && c.warnings.length ? `<div class="parsed-badges"><span class="mini-badge warn">${esc(c.warnings.join(" · "))}</span></div>` : ""}
          </td>
          <td><input class="cell-input" data-field="credits" value="${esc(formatCredits(c.credits))}" /></td>
          <td><input class="cell-input" data-field="lecturer" value="${esc(c.lecturer)}" /></td>
          <td>
            <input class="cell-input" data-field="schedule_raw" value="${esc(c.schedule_raw)}" placeholder="Thứ 2: 6-7,B102" />
            <div class="parsed-badges" id="revBadges_${idx}">${formatSessionsHtml(c.sessions)}</div>
          </td>
          <td><input class="cell-input" data-field="weeks_raw" value="${esc(c.weeks_raw)}" placeholder="22-25;29-40" /></td>
          <td><button class="icon-btn btn-del-rev" data-idx="${idx}" title="Xóa dòng">&times;</button></td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("input.cell-input").forEach((inp) => {
    inp.addEventListener("input", async (e) => {
      const tr = e.target.closest("tr");
      const idx = Number(tr.dataset.idx);
      const field = e.target.dataset.field;
      const row = state.reviewCourses[idx];
      if (!row) return;

      if (field === "credits") {
        row.credits = e.target.value === "" ? null : Number(e.target.value);
      } else {
        row[field] = e.target.value;
      }

      if (field === "schedule_raw" || field === "weeks_raw") {
        const prev = await api().parse_schedule_preview(row.schedule_raw || "", row.weeks_raw || "");
        row.sessions = prev.sessions || [];
        row.weeks = prev.weeks || [];
        const badgeBox = $(`#revBadges_${idx}`);
        if (badgeBox) badgeBox.innerHTML = formatSessionsHtml(row.sessions);
        tr.classList.toggle("row-warn", row.sessions.length === 0);
        updateImageReviewSummary();
      }
    });
  });

  tbody.querySelectorAll(".btn-del-rev").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      const idx = Number(e.currentTarget.dataset.idx);
      state.reviewCourses.splice(idx, 1);
      renderImageReviewTable();
    });
  });
}

export async function processImageFilesList(files) {
  const list = Array.from(files || []).filter(Boolean);
  if (!list.length) return;
  ctxRef.switchView("capture");
  const reqId = ++state.captureRequestId;
  for (let i = 0; i < list.length; i++) {
    if (reqId !== state.captureRequestId) return;
    const f = list[i];
    setCaptureLoading(true, `Đang quét ảnh ${i + 1}/${list.length}: "${f.name || "ảnh"}"...`);
    try {
      const res = await api().upload_capture_file(f);
      if (reqId === state.captureRequestId) {
        appendCaptureResult(res);
      }
    } catch (err) {
      showToast(`Lỗi quét "${f.name}": ${(err && err.message) || err}`, "error");
    }
  }
  if (reqId === state.captureRequestId) {
    setCaptureLoading(false);
  }
}

export function initCapture(ctx) {
  ctxRef = ctx;
  if (initialized) return { processImageFilesList, syncCaptureView, closeImageLightbox };
  initialized = true;

  const triggerSnipScreen = async () => {
    const nat = nativeApi();
    if (!(nat && nat.capture_screen_region)) {
      showToast("Hãy dùng tổ hợp Win+Shift+S rồi Ctrl+V, hoặc chạy bản OmniHub Desktop để chụp trực tiếp.", "info");
      return;
    }
    const reqId = ++state.captureRequestId;
    try {
      const snipRes = await nat.capture_screen_region();
      if (!snipRes || snipRes.cancelled || !snipRes.ok || !snipRes.path) {
        if (snipRes && snipRes.error) showToast(snipRes.error, "error");
        return;
      }
      ctx.switchView("capture");
      setCaptureLoading(true, "Đang bật OCR Worker để quét vùng vừa chụp...");
      const ocrRes = await api().scan_capture_path(snipRes.path, true);
      if (reqId === state.captureRequestId) {
        appendCaptureResult(ocrRes);
      }
    } catch (err) {
      showToast(`Lỗi chụp/quét màn hình: ${(err && err.message) || err}`, "error");
    } finally {
      if (reqId === state.captureRequestId) {
        setCaptureLoading(false);
      }
    }
  };

  const triggerPickImages = async () => {
    const nat = nativeApi();
    if (nat && nat.pick_files) {
      try {
        const paths = await nat.pick_files("images", true);
        if (!paths || !paths.length) return;
        ctx.switchView("capture");
        const reqId = ++state.captureRequestId;
        for (let i = 0; i < paths.length; i++) {
          if (reqId !== state.captureRequestId) return;
          setCaptureLoading(true, `Đang quét ảnh ${i + 1}/${paths.length}...`);
          const ocrRes = await api().scan_capture_path(paths[i], false);
          if (reqId === state.captureRequestId) appendCaptureResult(ocrRes);
        }
        if (reqId === state.captureRequestId) setCaptureLoading(false);
      } catch (err) {
        setCaptureLoading(false);
        showToast(`Lỗi quét ảnh: ${(err && err.message) || err}`, "error");
      }
      return;
    }
    $("#captureFileInput").click();
  };

  $("#captureFileInput").addEventListener("change", (e) => {
    if (e.target.files && e.target.files.length) {
      processImageFilesList(e.target.files);
    }
    e.target.value = "";
  });

  $("#btnSnipScreen").addEventListener("click", triggerSnipScreen);
  $("#btnDropSnip").addEventListener("click", (e) => {
    e.stopPropagation();
    triggerSnipScreen();
  });
  $("#btnPickImages").addEventListener("click", triggerPickImages);
  $("#btnDropPickImg").addEventListener("click", (e) => {
    e.stopPropagation();
    triggerPickImages();
  });
  $("#btnAddMoreImage").addEventListener("click", triggerPickImages);
  $("#btnClearCaptureAll").addEventListener("click", clearImageState);

  const capDz = $("#captureDropzone");
  ["dragenter", "dragover"].forEach((evName) => {
    capDz.addEventListener(evName, (e) => {
      e.preventDefault();
      capDz.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach((evName) => {
    capDz.addEventListener(evName, (e) => {
      e.preventDefault();
      capDz.classList.remove("dragover");
    });
  });
  capDz.addEventListener("drop", (e) => {
    e.preventDefault();
    e.stopPropagation();
    $("#globalDropOverlay").classList.add("hidden");
    state.dragDepth = 0;
    if (e.dataTransfer && e.dataTransfer.files) ctx.handleDroppedFiles(e.dataTransfer.files);
  });

  $("#btnTogglePreview").addEventListener("click", () => {
    state.imgPreviewVisible = !state.imgPreviewVisible;
    updateImagePreviewVisibility();
  });
  $("#btnZoomFit").addEventListener("click", () => applyImageZoom("fit"));
  $("#btnZoom100").addEventListener("click", () => applyImageZoom(1));
  $("#btnZoom150").addEventListener("click", () => applyImageZoom(1.5));
  $("#btnZoomIn").addEventListener("click", () => {
    const cur = state.imgZoom === "fit" ? 1 : Number(state.imgZoom) || 1;
    applyImageZoom(Math.min(2.5, Math.round((cur + 0.25) * 100) / 100));
  });
  $("#btnZoomOut").addEventListener("click", () => {
    const cur = state.imgZoom === "fit" ? 1 : Number(state.imgZoom) || 1;
    applyImageZoom(Math.max(0.5, Math.round((cur - 0.25) * 100) / 100));
  });
  $("#btnLightboxImg").addEventListener("click", openImageLightbox);
  $("#imgPreviewEl").addEventListener("click", openImageLightbox);
  $("#btnCloseLightbox").addEventListener("click", closeImageLightbox);
  $("#imageLightbox").addEventListener("click", (e) => {
    if (e.target === $("#imageLightbox")) closeImageLightbox();
  });

  $("#btnAiFixCapture").addEventListener("click", async () => {
    if (!state.reviewCourses.length) {
      showToast("Chưa có dữ liệu ảnh để chuẩn hóa.", "error");
      return;
    }
    const btn = $("#btnAiFixCapture");
    btn.disabled = true;
    btn.textContent = "Đang gọi AI...";
    try {
      const res = await reqJson("/api/ai/lumiscan/fix", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ courses: state.reviewCourses }),
      });
      if (Array.isArray(res.courses)) {
        const byId = new Map(state.reviewCourses.map((r) => [r.id, r]));
        state.reviewCourses = res.courses.map((c) => ({ ...(byId.get(c.id) || {}), ...c }));
        renderImageReviewTable();
        showToast(res.notes ? `AI đã chuẩn hóa: ${res.notes}` : "AI đã chuẩn hóa danh sách!", "success");
      }
    } catch (err) {
      showToast(`AI Local chưa sẵn sàng: ${err.message}`, "error");
    } finally {
      btn.disabled = false;
      btn.innerHTML = "&#10024; AI Chuẩn hóa";
    }
  });

  $("#btnAddReviewRow").addEventListener("click", () => {
    state.reviewCourses.push({
      id: `manual_${Date.now()}`,
      code: "",
      name: "",
      credits: 2,
      lecturer: "",
      sessions: [],
      weeks: [],
      weeks_raw: "1-16",
      schedule_raw: "",
      source: "image_ocr",
      warnings: ["Mới thêm"],
    });
    renderImageReviewTable();
    syncCaptureView();
  });

  $("#btnImportSmartMerge").addEventListener("click", () => importCoursesList(state.reviewCourses, "smart_merge", ctx));
  $("#btnImportAppend").addEventListener("click", () => importCoursesList(state.reviewCourses, "append", ctx));
  $("#btnImportReplace").addEventListener("click", () => importCoursesList(state.reviewCourses, "replace", ctx));

  syncCaptureView();
  return { processImageFilesList, syncCaptureView, closeImageLightbox };
}
