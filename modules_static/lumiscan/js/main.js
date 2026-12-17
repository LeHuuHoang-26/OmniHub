import { SCALE_STEPS, state, $, $$, api, showToast, esc } from "./core.js?v=3";
import { computeWeek1MondayIso, computeSemesterSnapshot, enhanceVietnameseDateInputs } from "./semester_time.js?v=4";
import { computeFitRowHeight, startLiveClock, renderTimetable, initTimetable } from "./timetable.js?v=5";

const viewModules = {};
const viewPromises = {};

const VIEW_LOADERS = {
  capture: async () => {
    const mod = await import("./capture.js?v=3");
    return mod.initCapture(ctx);
  },
  excel: async () => {
    const mod = await import("./excel.js?v=3");
    return mod.initExcel(ctx);
  },
  courses: async () => {
    const mod = await import("./courses.js?v=3");
    return mod.initCourses(ctx);
  },
  settings: async () => {
    const mod = await import("./settings.js?v=5");
    return mod.initSettings(ctx);
  },
};

export async function ensureViewModule(viewName) {
  if (viewModules[viewName]) return viewModules[viewName];
  const loader = VIEW_LOADERS[viewName];
  if (!loader) return null;
  if (!viewPromises[viewName]) {
    viewPromises[viewName] = loader()
      .then((apiObj) => {
        viewModules[viewName] = apiObj;
        return apiObj;
      })
      .catch((err) => {
        delete viewPromises[viewName];
        showToast(`Không tải được module ${viewName}: ${(err && err.message) || err}`, "error");
        return null;
      });
  }
  return viewPromises[viewName];
}

export function applyScale(scale) {
  const num = Number(scale);
  const clamped = Number.isFinite(num)
    ? Math.max(0.85, Math.min(1.2, Math.round(num * 100) / 100))
    : 1.0;
  document.documentElement.style.zoom = String(clamped);
  document.documentElement.style.setProperty("--ui-scale", String(clamped));
  $$(".scale-btn").forEach((btn) => {
    const btnVal = Number(btn.dataset.scale || 1);
    btn.classList.toggle("active", Math.abs(btnVal - clamped) < 0.01);
  });
  return clamped;
}

export function applyTheme(theme, rerender = false, notifyParent = true) {
  const t = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", t);
  if (notifyParent && window.parent && window.parent !== window) {
    try {
      window.parent.postMessage({ type: "omnihub-theme", theme: t }, "*");
    } catch (_e) {}
  }
  if (rerender && state.app) {
    renderTimetable();
  }
}

export async function switchView(viewName) {
  state.activeView = viewName;
  $$(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  $$(".view").forEach((v) => {
    v.classList.toggle("active", v.id === `view-${viewName}`);
  });

  if (viewName === "timetable" && state.app) {
    requestAnimationFrame(() => {
      const wrap = $("#timetableWrap");
      if (wrap && wrap.clientHeight > 120 && state.timetableFit) {
        const profile = state.app.active_profile;
        const courses = profile?.courses || [];
        let maxPeriod = 10;
        courses.forEach((c) => {
          (c.sessions || []).forEach((s) => {
            if (s.end_period > maxPeriod) maxPeriod = Math.min(13, s.end_period);
          });
        });
        const snap = computeSemesterSnapshot(profile);
        const hasDates = Boolean(snap.configured && (state.selectedWeek || snap.currentWeek));
        const nextH = computeFitRowHeight(wrap, maxPeriod, hasDates);
        if (nextH !== state.lastFitRowHeight) renderTimetable();
      }
    });
    return;
  }

  const mod = await ensureViewModule(viewName);
  if (mod && (viewName === "courses" || viewName === "settings")) {
    mod.render?.();
  }
}

export function renderAll() {
  if (!state.app) return;
  const { settings, profiles, active_profile } = state.app;
  state.timetableFit = settings.timetable_fit !== false;
  let targetTheme = settings.theme;
  try {
    if (window.parent && window.parent !== window && window.parent.document?.documentElement) {
      const pt = window.parent.document.documentElement.getAttribute("data-theme");
      if (pt === "dark" || pt === "light") targetTheme = pt;
    }
  } catch (_e) {}
  applyTheme(targetTheme, false, false);
  applyScale(settings.ui_scale ?? 1.0);

  const profSel = $("#profileSelect");
  profSel.innerHTML = profiles
    .map(
      (p) =>
        `<option value="${esc(p.id)}" ${p.id === active_profile.id ? "selected" : ""}>${esc(p.name)} (${p.course_count})</option>`
    )
    .join("");

  $("#navCourseBadge").textContent = String(active_profile.courses.length);

  renderTimetable();
  viewModules.courses?.render?.();
  viewModules.settings?.render?.();
}

export async function refreshState() {
  state.app = await api().get_app_state();
  renderAll();
}

function isExcelFilename(name) {
  return /\.(xlsx|xlsm|csv)$/i.test(name || "");
}

export async function handleDroppedFiles(fileList) {
  const files = Array.from(fileList || []).filter(Boolean);
  if (!files.length) return;
  const xlFiles = files.filter((f) => isExcelFilename(f.name));
  const imgFiles = files.filter((f) => !isExcelFilename(f.name));
  if (xlFiles.length) {
    const xlMod = await ensureViewModule("excel");
    await xlMod?.processExcelFile(xlFiles[0]);
  }
  if (imgFiles.length) {
    const capMod = await ensureViewModule("capture");
    await capMod?.processImageFilesList(imgFiles);
  }
}

async function openCourseModalLazy(courseId = null) {
  const coursesMod = await ensureViewModule("courses");
  coursesMod?.openCourseModal(courseId);
}

const ctx = {
  switchView,
  ensureViewModule,
  renderAll,
  openCourseModal: openCourseModalLazy,
  applyScale,
  handleDroppedFiles,
};

function bindShellEvents() {
  $$(".nav-item").forEach((btn) =>
    btn.addEventListener("click", () => switchView(btn.dataset.view))
  );

  $("#profileSelect").addEventListener("change", async (e) => {
    try {
      state.app = await api().switch_profile(e.target.value);
      state.selectedWeek = 0;
      renderAll();
    } catch (err) {
      showToast(`Lỗi chuyển hồ sơ: ${(err && err.message) || err}`, "error");
    }
  });

  $("#btnNewProfile").addEventListener("click", () => {
    $("#newProfileName").value = "";
    if ($("#newProfileAnchorWeek")) $("#newProfileAnchorWeek").value = "1";
    $("#newProfileWeek1").value = "";
    $("#profileModal").classList.remove("hidden");
    $("#newProfileName").focus();
  });
  $("#btnCloseProfileModal").addEventListener("click", () => $("#profileModal").classList.add("hidden"));
  $("#btnCancelProfileModal").addEventListener("click", () => $("#profileModal").classList.add("hidden"));
  $("#profileModal").addEventListener("click", (e) => {
    if (e.target === $("#profileModal")) $("#profileModal").classList.add("hidden");
  });
  const submitNewProfile = async () => {
    try {
      const name = $("#newProfileName").value.trim() || "Học kỳ mới";
      const anchorWeek = Math.max(1, Number($("#newProfileAnchorWeek")?.value) || 1);
      const anchorDate = $("#newProfileWeek1").value;
      const w1 = anchorDate ? computeWeek1MondayIso(anchorDate, anchorWeek) : "";
      state.app = await api().create_profile(name, w1, anchorWeek, anchorDate);
      state.selectedWeek = 0;
      $("#profileModal").classList.add("hidden");
      renderAll();
      showToast(`Đã tạo lịch "${name}"`, "success");
    } catch (err) {
      showToast(`Lỗi tạo hồ sơ: ${(err && err.message) || err}`, "error");
    }
  };
  $("#btnConfirmNewProfile").addEventListener("click", submitNewProfile);
  $("#newProfileName").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitNewProfile();
    }
  });

  // Global drag-and-drop overlay & navigation guard
  window.addEventListener("dragenter", (e) => {
    if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
      state.dragDepth++;
      $("#globalDropOverlay").classList.remove("hidden");
    }
  });
  window.addEventListener("dragover", (e) => {
    e.preventDefault();
  });
  window.addEventListener("dragleave", () => {
    state.dragDepth = Math.max(0, state.dragDepth - 1);
    if (state.dragDepth === 0) {
      $("#globalDropOverlay").classList.add("hidden");
    }
  });
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    state.dragDepth = 0;
    $("#globalDropOverlay").classList.add("hidden");
    if (e.dataTransfer && e.dataTransfer.files) handleDroppedFiles(e.dataTransfer.files);
  });

  // Ctrl+V paste screenshot anywhere -> lazy-loads Capture module and accumulates
  window.addEventListener("paste", async (e) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const pastedImages = [];
    for (const item of items) {
      if (item.type && item.type.startsWith("image/")) {
        const blob = item.getAsFile();
        if (blob) {
          pastedImages.push(new File([blob], `clipboard_${Date.now()}.png`, { type: blob.type }));
        }
      }
    }
    if (pastedImages.length) {
      const capMod = await ensureViewModule("capture");
      await capMod?.processImageFilesList(pastedImages);
    }
  });

  window.addEventListener("keydown", async (e) => {
    if (e.key === "Escape") {
      $("#imageLightbox")?.classList.add("hidden");
      $("#courseModal")?.classList.add("hidden");
      $("#profileModal")?.classList.add("hidden");
      $("#aiAskModal")?.classList.add("hidden");
      $("#semesterTimeModal")?.classList.add("hidden");
      return;
    }
    if (!e.ctrlKey || e.altKey || e.metaKey) return;
    let nextScale = null;
    const curScale = Number(state.app?.settings?.ui_scale || 1.0);
    if (e.key === "=" || e.key === "+") {
      const bigger = SCALE_STEPS.find((s) => s > curScale + 0.005);
      nextScale = bigger !== undefined ? bigger : SCALE_STEPS[SCALE_STEPS.length - 1];
    } else if (e.key === "-") {
      const smaller = [...SCALE_STEPS].reverse().find((s) => s < curScale - 0.005);
      nextScale = smaller !== undefined ? smaller : SCALE_STEPS[0];
    } else if (e.key === "0") {
      nextScale = 1.0;
    }
    if (nextScale !== null) {
      e.preventDefault();
      const applied = applyScale(nextScale);
      requestAnimationFrame(() => renderTimetable());
      try {
        state.app = await api().update_settings({ ui_scale: applied });
        showToast(`Tỷ lệ hiển thị: ${Math.round(applied * 100)}%`);
      } catch (err) {
        showToast(`Lỗi lưu tỷ lệ: ${(err && err.message) || err}`, "error");
      }
    }
  });
}

window.addEventListener("message", (e) => {
  if (e.data && e.data.type === "omnihub-theme" && e.data.theme) {
    const incoming = e.data.theme === "dark" ? "dark" : "light";
    const curAttr = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    const needAttrUpdate = incoming !== curAttr;
    const needCardRerender = Boolean(state.app && state.renderedTheme !== incoming);
    if (state.app?.settings) state.app.settings.theme = incoming;
    if (needAttrUpdate || needCardRerender) {
      applyTheme(incoming, needCardRerender, false);
    }
  }
});

let mainInitialized = false;
async function init() {
  if (mainInitialized) return;
  mainInitialized = true;
  enhanceVietnameseDateInputs(document);
  initTimetable(ctx);
  bindShellEvents();
  startLiveClock();
  await refreshState();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
