import {
  DAY_NAMES,
  state,
  $,
  nativeApi,
  api,
  showToast,
  esc,
  formatSessionsHtml,
  formatBytes,
  importCoursesList,
} from "./core.js?v=3";

let initialized = false;
let ctxRef = null;

export function syncExcelView() {
  const hasExcel = Boolean(state.excelMeta);
  $("#excelLoading").classList.add("hidden");
  $("#excelDropzone").classList.toggle("hidden", hasExcel);
  $("#excelPickerPane").classList.toggle("hidden", !hasExcel);
  $("#btnCloseExcelFile").classList.toggle("hidden", !hasExcel);
}

function clearExcelState() {
  state.excelMeta = null;
  state.excelRows = [];
  state.excelAllFilteredIds = [];
  state.excelSelectedMap.clear();
  state.xlLimit = 250;
  state.xlOnlySelected = false;
  state.xlFilteredTotal = 0;
  const tb = $("#xlTableBody");
  if (tb) tb.innerHTML = "";
  const chkAll = $("#xlCheckVisibleAll");
  if (chkAll) {
    chkAll.checked = false;
    chkAll.indeterminate = false;
  }
  $("#xlConflictHint")?.classList.add("hidden");
  const searchInp = $("#xlSearchInput");
  if (searchInp) searchInp.value = "";
  const grpInp = $("#xlGroupInput");
  if (grpInp) grpInp.value = "";
  const daySel = $("#xlDaySelect");
  if (daySel) daySel.value = "0";
  $("#btnXlOnlySelected")?.classList.remove("active");
  $("#btnXlLoadMore")?.classList.add("hidden");
  syncExcelView();
}

function setExcelLoading(isLoading, label = "Đang đọc bảng Excel...") {
  if (isLoading) {
    $("#excelDropzone").classList.add("hidden");
    $("#excelPickerPane").classList.add("hidden");
    $("#excelLoading").classList.remove("hidden");
    $("#excelLoadingText").textContent = label;
  } else {
    syncExcelView();
  }
}

function checkExcelConflicts() {
  const selected = Array.from(state.excelSelectedMap.values());
  const existing = state.app?.active_profile?.courses || [];
  const combined = [...existing, ...selected];
  const msgs = [];
  for (let i = 0; i < combined.length; i++) {
    for (let j = i + 1; j < combined.length; j++) {
      const a = combined[i];
      const b = combined[j];
      if (!state.excelSelectedMap.has(a.id) && !state.excelSelectedMap.has(b.id)) continue;
      const w1 = new Set(a.weeks || []);
      const w2 = new Set(b.weeks || []);
      if (w1.size && w2.size && ![...w1].some((w) => w2.has(w))) continue;
      for (const s1 of a.sessions || []) {
        for (const s2 of b.sessions || []) {
          if (s1.day === s2.day && Math.max(s1.start_period, s2.start_period) <= Math.min(s1.end_period, s2.end_period)) {
            msgs.push(`${a.name} ↔ ${b.name} (${DAY_NAMES[s1.day]})`);
          }
        }
      }
    }
  }
  const hint = $("#xlConflictHint");
  if (msgs.length) {
    hint.classList.remove("hidden");
    hint.innerHTML = `<strong>Phát hiện ${msgs.length} cặp trùng lịch với các môn đã chọn:</strong> ${esc(msgs.slice(0, 4).join(" | "))}${msgs.length > 4 ? " ..." : ""}`;
  } else {
    hint.classList.add("hidden");
  }
}

function renderExcelTable(filteredTotal) {
  $("#xlSelectedCount").textContent = `Đã chọn: ${state.excelSelectedMap.size}`;
  const tbody = $("#xlTableBody");

  let rowsToShow = state.excelRows;
  if (state.xlOnlySelected) {
    const q = ($("#xlSearchInput").value || "").trim().toLowerCase();
    const cg = ($("#xlGroupInput").value || "").trim().toLowerCase();
    const dayInt = Number($("#xlDaySelect").value || 0);
    rowsToShow = Array.from(state.excelSelectedMap.values()).filter((c) => {
      if (cg && String(c.class_group || "").trim().toLowerCase() !== cg) return false;
      if (dayInt && !(c.sessions || []).some((s) => Number(s.day) === dayInt)) return false;
      if (q) {
        const hay = `${c.code || ""} ${c.name || ""} ${c.lecturer || ""} ${c.class_group || ""} ${c.schedule_raw || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  const syncCheckAll = () => {
    const chkAll = $("#xlCheckVisibleAll");
    if (!chkAll) return;
    if (!rowsToShow.length) {
      chkAll.checked = false;
      chkAll.indeterminate = false;
      return;
    }
    const checkedCount = rowsToShow.filter((r) => state.excelSelectedMap.has(r.id)).length;
    chkAll.checked = checkedCount === rowsToShow.length;
    chkAll.indeterminate = checkedCount > 0 && checkedCount < rowsToShow.length;
  };

  const loadMoreBtn = $("#btnXlLoadMore");
  if (!rowsToShow.length) {
    tbody.innerHTML =
      '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">Không có học phần nào khớp bộ lọc.</td></tr>';
    $("#xlFootNote").textContent = state.xlOnlySelected ? "Chưa có môn nào được chọn khớp bộ lọc" : "Hiển thị 0 kết quả";
    loadMoreBtn?.classList.add("hidden");
    syncCheckAll();
    checkExcelConflicts();
    return;
  }

  tbody.innerHTML = rowsToShow
    .map((c) => {
      const isChecked = state.excelSelectedMap.has(c.id);
      return `
        <tr class="xl-row ${isChecked ? "row-selected" : ""}" data-id="${esc(c.id)}">
          <td><input type="checkbox" class="xl-row-chk" data-id="${esc(c.id)}" ${isChecked ? "checked" : ""} /></td>
          <td><code>${esc(c.code)}</code></td>
          <td><strong>${esc(c.name)}</strong></td>
          <td>${c.class_group ? `<span class="pill">${esc(c.class_group)}</span>` : ""}</td>
          <td>${esc(c.lecturer)}</td>
          <td><div class="parsed-badges">${formatSessionsHtml(c.sessions)}</div></td>
          <td>${esc(c.weeks_raw)}</td>
        </tr>
      `;
    })
    .join("");

  const applyRowSelection = (rowObj, checked, trEl) => {
    if (checked && rowObj) {
      state.excelSelectedMap.set(rowObj.id, rowObj);
      trEl?.classList.add("row-selected");
    } else if (rowObj) {
      state.excelSelectedMap.delete(rowObj.id);
      trEl?.classList.remove("row-selected");
    }
    $("#xlSelectedCount").textContent = `Đã chọn: ${state.excelSelectedMap.size}`;
    syncCheckAll();
    checkExcelConflicts();
  };

  tbody.querySelectorAll("tr.xl-row").forEach((tr) => {
    tr.addEventListener("click", (e) => {
      if (e.target && e.target.tagName === "INPUT") return;
      const chk = tr.querySelector(".xl-row-chk");
      if (!chk) return;
      chk.checked = !chk.checked;
      chk.dispatchEvent(new Event("change"));
    });
  });

  tbody.querySelectorAll(".xl-row-chk").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      const rowObj = rowsToShow.find((r) => r.id === id) || state.excelSelectedMap.get(id);
      applyRowSelection(rowObj, e.target.checked, e.target.closest("tr"));
      if (state.xlOnlySelected && !e.target.checked) {
        renderExcelTable(state.xlFilteredTotal);
      }
    });
  });

  syncCheckAll();

  if (state.xlOnlySelected) {
    $("#xlFootNote").textContent = `Đang xem ${rowsToShow.length} học phần đã chọn`;
    loadMoreBtn?.classList.add("hidden");
  } else if (filteredTotal > state.excelRows.length) {
    const rem = filteredTotal - state.excelRows.length;
    $("#xlFootNote").textContent = `Đang hiển thị ${state.excelRows.length} / ${filteredTotal} kết quả khớp`;
    if (loadMoreBtn) {
      loadMoreBtn.textContent = `Xem thêm (+${Math.min(250, rem)} / còn ${rem})`;
      loadMoreBtn.classList.remove("hidden");
    }
  } else {
    $("#xlFootNote").textContent = `Hiển thị ${state.excelRows.length} học phần`;
    loadMoreBtn?.classList.add("hidden");
  }
  checkExcelConflicts();
}

function applyExcelResult(res) {
  if (!res || res.cancelled) {
    setExcelLoading(false);
    return;
  }
  if (res.error) {
    showToast(res.error, "error");
    setExcelLoading(false);
    return;
  }
  clearExcelState();
  state.excelMeta = res;
  state.excelRows = res.courses || [];
  state.excelAllFilteredIds = res.all_ids || state.excelRows.map((c) => c.id);
  state.xlFilteredTotal = res.total_rows != null ? res.total_rows : state.excelRows.length;

  $("#xlFormatBadge").textContent = res.format_label || "File Excel";
  const sizeStr = formatBytes(res.file_size);
  $("#xlSummaryText").textContent = `${res.filename}${sizeStr ? ` (${sizeStr})` : ""} · Tổng ${state.xlFilteredTotal} lớp học phần`;

  const sheetSel = $("#xlSheetSelect");
  if (res.sheet_names && res.sheet_names.length > 1) {
    sheetSel.classList.remove("hidden");
    sheetSel.innerHTML = res.sheet_names
      .map((s) => `<option value="${esc(s)}" ${s === res.selected_sheet ? "selected" : ""}>Sheet: ${esc(s)}</option>`)
      .join("");
  } else {
    sheetSel.classList.add("hidden");
  }

  $("#xlGroupList").innerHTML = (res.class_groups || []).map((g) => `<option value="${esc(g)}"></option>`).join("");

  const xlWrap = $(".xl-table-wrap");
  if (xlWrap) xlWrap.scrollTop = 0;

  renderExcelTable(state.xlFilteredTotal);
  setExcelLoading(false);
  showToast(`Đã tải ${state.xlFilteredTotal} lớp học phần từ Excel (0 MB OCR)!`, "success");
}

async function runExcelFilter(resetLimit = true) {
  if (resetLimit) state.xlLimit = 250;
  const query = $("#xlSearchInput").value;
  const classGroup = $("#xlGroupInput").value;
  const day = Number($("#xlDaySelect").value || 0);
  if (state.xlOnlySelected) {
    renderExcelTable(state.xlFilteredTotal);
    return;
  }
  const res = await api().filter_excel_catalog(query, classGroup, day, state.xlLimit);
  state.excelRows = res.courses || [];
  state.excelAllFilteredIds = res.all_ids || [];
  state.xlFilteredTotal = res.total || 0;
  renderExcelTable(state.xlFilteredTotal);
}

export async function processExcelFile(file) {
  if (!file) return;
  ctxRef.switchView("excel");
  const reqId = ++state.excelRequestId;
  setExcelLoading(true, `Đang đọc file Excel "${file.name}"...`);
  try {
    const res = await api().upload_excel_file(file);
    if (reqId === state.excelRequestId) {
      applyExcelResult(res);
    }
  } catch (err) {
    if (reqId === state.excelRequestId) {
      setExcelLoading(false);
      showToast(`Lỗi đọc Excel: ${(err && err.message) || err}`, "error");
    }
  }
}

export function initExcel(ctx) {
  ctxRef = ctx;
  if (initialized) return { processExcelFile, syncExcelView };
  initialized = true;

  const triggerPickExcel = async () => {
    const nat = nativeApi();
    if (nat && nat.pick_files) {
      try {
        const paths = await nat.pick_files("excel", false);
        if (!paths || !paths.length) return;
        const reqId = ++state.excelRequestId;
        setExcelLoading(true, "Đang phân tích file Excel...");
        const res = await api().scan_excel_path(paths[0]);
        if (reqId === state.excelRequestId) applyExcelResult(res);
      } catch (err) {
        setExcelLoading(false);
        showToast(`Lỗi đọc Excel: ${(err && err.message) || err}`, "error");
      }
      return;
    }
    $("#excelFileInput").click();
  };

  $("#excelFileInput").addEventListener("change", (e) => {
    if (e.target.files && e.target.files[0]) {
      processExcelFile(e.target.files[0]);
    }
    e.target.value = "";
  });

  $("#btnPickExcel").addEventListener("click", triggerPickExcel);
  $("#btnDropPickExcel").addEventListener("click", (e) => {
    e.stopPropagation();
    triggerPickExcel();
  });
  $("#excelDropzone").addEventListener("click", triggerPickExcel);
  $("#btnCloseExcelFile").addEventListener("click", clearExcelState);

  const xlDz = $("#excelDropzone");
  ["dragenter", "dragover"].forEach((evName) => {
    xlDz.addEventListener(evName, (e) => {
      e.preventDefault();
      xlDz.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach((evName) => {
    xlDz.addEventListener(evName, (e) => {
      e.preventDefault();
      xlDz.classList.remove("dragover");
    });
  });
  xlDz.addEventListener("drop", (e) => {
    e.preventDefault();
    e.stopPropagation();
    $("#globalDropOverlay").classList.add("hidden");
    state.dragDepth = 0;
    if (e.dataTransfer && e.dataTransfer.files) ctx.handleDroppedFiles(e.dataTransfer.files);
  });

  $("#xlSearchInput").addEventListener("input", () => runExcelFilter(true));
  $("#xlGroupInput").addEventListener("input", () => runExcelFilter(true));
  $("#xlDaySelect").addEventListener("change", () => runExcelFilter(true));
  $("#xlSheetSelect").addEventListener("change", async (e) => {
    const reqId = ++state.excelRequestId;
    setExcelLoading(true, `Đang đọc sheet ${e.target.value}...`);
    try {
      const res = await api().switch_excel_sheet(e.target.value);
      if (reqId === state.excelRequestId) applyExcelResult(res);
    } catch (err) {
      if (reqId === state.excelRequestId) {
        setExcelLoading(false);
        showToast(`Lỗi đọc sheet: ${(err && err.message) || err}`, "error");
      }
    }
  });
  $("#xlCheckVisibleAll").addEventListener("change", (e) => {
    const targetRows = state.xlOnlySelected
      ? Array.from(state.excelSelectedMap.values())
      : state.excelRows;
    targetRows.forEach((c) => {
      if (e.target.checked) state.excelSelectedMap.set(c.id, c);
      else state.excelSelectedMap.delete(c.id);
    });
    renderExcelTable(state.xlFilteredTotal || state.excelRows.length);
  });
  $("#btnXlSelectFiltered").addEventListener("click", async () => {
    if (!state.excelAllFilteredIds.length) return;
    const picked = await api().get_excel_courses_by_ids(state.excelAllFilteredIds);
    picked.forEach((c) => state.excelSelectedMap.set(c.id, c));
    renderExcelTable(state.xlFilteredTotal || state.excelAllFilteredIds.length);
    showToast(`Đã chọn ${picked.length} học phần đang lọc.`, "success");
  });
  $("#btnXlClearSelected").addEventListener("click", () => {
    state.excelSelectedMap.clear();
    $("#xlCheckVisibleAll").checked = false;
    renderExcelTable(state.xlFilteredTotal || state.excelRows.length);
  });
  $("#btnXlOnlySelected").addEventListener("click", () => {
    state.xlOnlySelected = !state.xlOnlySelected;
    $("#btnXlOnlySelected").classList.toggle("active", state.xlOnlySelected);
    renderExcelTable(state.xlFilteredTotal || state.excelRows.length);
  });
  $("#btnXlLoadMore").addEventListener("click", async () => {
    state.xlLimit += 250;
    await runExcelFilter(false);
  });
  $("#btnXlImportSmartMerge").addEventListener("click", () =>
    importCoursesList(Array.from(state.excelSelectedMap.values()), "smart_merge", ctx)
  );
  $("#btnXlImportAppend").addEventListener("click", () =>
    importCoursesList(Array.from(state.excelSelectedMap.values()), "append", ctx)
  );
  $("#btnXlImportReplace").addEventListener("click", () =>
    importCoursesList(Array.from(state.excelSelectedMap.values()), "replace", ctx)
  );

  syncExcelView();
  return { processExcelFile, syncExcelView };
}
