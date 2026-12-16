/** Shared LumiScan state, DOM helpers, REST API bridge, and formatting utilities. */

export const DAY_NAMES = {
  2: "Thứ 2",
  3: "Thứ 3",
  4: "Thứ 4",
  5: "Thứ 5",
  6: "Thứ 6",
  7: "Thứ 7",
  8: "Chủ nhật",
};

export const PALETTE = [
  "#E58B73", "#6FAAD8", "#64B59A", "#9B8AD8",
  "#DFA85A", "#DF85A5", "#5EB5B2", "#7E93DF",
  "#8CB872", "#E49B6B", "#C58AD4", "#D47E8E",
];

export const SCALE_STEPS = [0.85, 0.9, 1.0, 1.1, 1.2];

export const state = {
  app: null,
  activeView: "timetable",
  selectedWeek: 0,
  timetableFit: true,
  lastFitRowHeight: null,
  lastFitCols: 0,
  captureRequestId: 0,
  excelRequestId: 0,
  imgPreviewVisible: true,
  imgZoom: "fit",
  captureBatches: [],
  activeBatchId: null,
  reviewCourses: [],
  excelRows: [],
  excelAllFilteredIds: [],
  excelSelectedMap: new Map(),
  excelMeta: null,
  xlLimit: 250,
  xlOnlySelected: false,
  xlFilteredTotal: 0,
  editingCourseId: null,
  editingSessions: [],
  editingColor: PALETTE[0],
  periodScope: "global",
  liveClockTimer: null,
  lastClockDateIso: "",
  lastOverlayMinute: -1,
  ttOverlayCtx: null,
  renderedTheme: "",
  dragDepth: 0,
};

export const $ = (sel) => document.querySelector(sel);
export const $$ = (sel) => Array.from(document.querySelectorAll(sel));

export function nativeApi() {
  try {
    if (window.pywebview && window.pywebview.api) return window.pywebview.api;
    if (window.parent && window.parent !== window && window.parent.pywebview && window.parent.pywebview.api) {
      return window.parent.pywebview.api;
    }
  } catch (_e) {}
  return null;
}

export async function reqJson(url, options = {}) {
  const resp = await fetch(url, options);
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_e) {
    data = { error: text };
  }
  if (!resp.ok) {
    const msg = data.detail || data.error || `Lỗi máy chủ (${resp.status})`;
    throw new Error(msg);
  }
  return data;
}

export const REST_API = {
  get_app_state: () => reqJson("/api/lumiscan/state"),
  switch_profile: (profileId) =>
    reqJson(`/api/lumiscan/profiles/${encodeURIComponent(profileId)}/switch`, { method: "POST" }),
  create_profile: (name, week1Monday, anchorWeek = 1, anchorDate = "", periodTimes = undefined) =>
    reqJson("/api/lumiscan/profiles", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name,
        week1_monday: week1Monday || "",
        anchor_week: Math.max(1, Number(anchorWeek) || 1),
        anchor_date: anchorDate || "",
        ...(periodTimes !== undefined ? { period_times: periodTimes } : {}),
      }),
    }),
  update_profile_meta: (profileId, name, week1Monday, extra = {}) =>
    reqJson(`/api/lumiscan/profiles/${encodeURIComponent(profileId)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name,
        week1_monday: week1Monday || "",
        ...(extra && typeof extra === "object" ? extra : {}),
      }),
    }),
  delete_profile: async (profileId) => {
    try {
      return await reqJson(`/api/lumiscan/profiles/${encodeURIComponent(profileId)}`, { method: "DELETE" });
    } catch (err) {
      return { error: err.message };
    }
  },
  update_settings: (settingsDict) =>
    reqJson("/api/lumiscan/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settingsDict),
    }),
  reset_period_times: () => reqJson("/api/lumiscan/settings/reset-periods", { method: "POST" }),
  test_notify: () => reqJson("/api/lumiscan/notify/test", { method: "POST" }),
  save_courses: (profileId, courses, mode) =>
    reqJson("/api/lumiscan/courses/save", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ profile_id: profileId, courses, mode }),
    }),
  upsert_course: (profileId, course) =>
    reqJson("/api/lumiscan/courses/upsert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ profile_id: profileId, course }),
    }),
  delete_course: (profileId, courseId) =>
    reqJson(`/api/lumiscan/courses/${encodeURIComponent(profileId)}/${encodeURIComponent(courseId)}`, {
      method: "DELETE",
    }),
  parse_schedule_preview: (scheduleText, weeksText) =>
    reqJson("/api/lumiscan/schedule/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ schedule_text: scheduleText || "", weeks_text: weeksText || "" }),
    }),
  upload_excel_file: (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return reqJson("/api/lumiscan/excel/upload", { method: "POST", body: fd });
  },
  scan_excel_path: (filePath) =>
    reqJson("/api/lumiscan/excel/path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_path: filePath }),
    }),
  switch_excel_sheet: (sheetName) =>
    reqJson("/api/lumiscan/excel/sheet", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sheet_name: sheetName }),
    }),
  filter_excel_catalog: (query, classGroup, day, limit) => {
    const qs = new URLSearchParams({
      query: query || "",
      class_group: classGroup || "",
      day: String(day || 0),
      limit: String(limit || 250),
    });
    return reqJson(`/api/lumiscan/excel/filter?${qs.toString()}`);
  },
  get_excel_courses_by_ids: async (ids) => {
    const res = await reqJson("/api/lumiscan/excel/by-ids", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });
    return res.courses || [];
  },
  upload_capture_file: (file) => {
    const fd = new FormData();
    fd.append("file", file);
    return reqJson("/api/lumiscan/capture/upload", { method: "POST", body: fd });
  },
  scan_capture_path: (filePath, deleteAfter = false) =>
    reqJson("/api/lumiscan/capture/path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_path: filePath, delete_after: deleteAfter }),
    }),
  export_file: async (profileId, fmt) => {
    const resp = await fetch(`/api/lumiscan/export/${encodeURIComponent(profileId)}/${encodeURIComponent(fmt)}`);
    if (!resp.ok) {
      const txt = await resp.text();
      return { cancelled: false, error: txt || "Lỗi xuất file" };
    }
    const content = await resp.text();
    const suggested = resp.headers.get("X-Suggested-Filename") || `LumiScan_Export.${fmt}`;
    const nat = nativeApi();
    if (nat && nat.save_text_file) {
      const labelMap = {
        ics: "iCalendar (*.ics)",
        csv: "CSV Excel (*.csv)",
        json: "JSON (*.json)",
      };
      return await nat.save_text_file(content, suggested, labelMap[fmt] || "All (*.*)");
    }
    const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = suggested;
    a.click();
    URL.revokeObjectURL(url);
    return { cancelled: false };
  },
  save_png_data_url: async (dataUrl, defaultName) => {
    const nat = nativeApi();
    if (nat && nat.save_binary_base64) {
      return await nat.save_binary_base64(dataUrl, defaultName, "PNG Image (*.png)");
    }
    const a = document.createElement("a");
    a.href = dataUrl;
    a.download = defaultName;
    a.click();
    return { cancelled: false };
  },
};

export function api() {
  return REST_API;
}

export function showToast(msg, type = "info") {
  const box = $("#toastContainer");
  if (!box) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

export function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export function formatCredits(val) {
  if (val === null || val === undefined || val === "") return "";
  const n = Number(val);
  return Number.isNaN(n) ? "" : String(Number(n.toFixed(2)));
}

export function formatSessionsHtml(sessions) {
  if (!sessions || !sessions.length) {
    return '<span class="mini-badge warn">Chưa có lịch</span>';
  }
  return sessions
    .map((s) => {
      const d = DAY_NAMES[s.day] || `Thứ ${s.day}`;
      const p = s.start_period === s.end_period ? `T${s.start_period}` : `T${s.start_period}-${s.end_period}`;
      const r = s.room ? ` · ${esc(s.room)}` : "";
      return `<span class="mini-badge">${esc(d)} ${p}${r}</span>`;
    })
    .join(" ");
}

export function hexToHsl(hex) {
  let raw = String(hex || "").trim().replace(/^#/, "");
  if (raw.length === 3) raw = raw.split("").map((c) => c + c).join("");
  if (!/^[0-9a-fA-F]{6}$/.test(raw)) raw = "E58B73";
  const r = parseInt(raw.slice(0, 2), 16) / 255;
  const g = parseInt(raw.slice(2, 4), 16) / 255;
  const b = parseInt(raw.slice(4, 6), 16) / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  let h = 0;
  let s = 0;
  const l = (max + min) / 2;
  if (max !== min) {
    const d = max - min;
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    switch (max) {
      case r: h = (g - b) / d + (g < b ? 6 : 0); break;
      case g: h = (b - r) / d + 2; break;
      case b: h = (r - g) / d + 4; break;
    }
    h /= 6;
  }
  return { h: Math.round(h * 360), s: Math.round(s * 100), l: Math.round(l * 100) };
}

export function getPastelTheme(hex, isDark) {
  const { h, s } = hexToHsl(hex);
  if (isDark) {
    const sat = Math.min(46, Math.max(26, s));
    return {
      bg: `hsl(${h}, ${sat}%, 23%)`,
      border: `hsl(${h}, ${Math.min(50, sat + 4)}%, 33%)`,
      accent: `hsl(${h}, ${Math.min(72, Math.max(46, s))}%, 65%)`,
      title: `hsl(${h}, ${Math.min(55, Math.max(28, s))}%, 92%)`,
      meta: `hsl(${h}, ${Math.min(42, Math.max(22, s))}%, 78%)`,
      roomBg: `hsl(${h}, ${sat}%, 31%)`,
      roomText: `hsl(${h}, ${Math.min(68, Math.max(38, s))}%, 87%)`,
    };
  }
  const sat = Math.min(72, Math.max(42, s));
  return {
    bg: `hsl(${h}, ${sat}%, 93%)`,
    border: `hsl(${h}, ${Math.min(68, sat)}%, 81%)`,
    accent: `hsl(${h}, ${Math.min(68, Math.max(45, s))}%, 56%)`,
    title: `hsl(${h}, ${Math.min(54, Math.max(30, s))}%, 24%)`,
    meta: `hsl(${h}, ${Math.min(45, Math.max(25, s))}%, 37%)`,
    roomBg: `hsl(${h}, ${sat}%, 84%)`,
    roomText: `hsl(${h}, ${Math.min(60, Math.max(32, s))}%, 24%)`,
  };
}

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export async function importCoursesList(coursesList, mode, ctx) {
  if (!coursesList.length) {
    showToast("Chưa có môn học nào để lưu.", "error");
    return;
  }
  const cleanList = coursesList.map((c) => {
    const copy = { ...c };
    delete copy._batchId;
    delete copy._batchIndex;
    return copy;
  });
  const profileId = state.app.active_profile.id;
  state.app = await api().save_courses(profileId, cleanList, mode);
  ctx.renderAll();
  ctx.switchView("timetable");
  const msg =
    mode === "replace"
      ? `Đã thay thế thời khóa biểu bằng ${cleanList.length} học phần!`
      : mode === "smart_merge"
      ? `Đã cộng dồn & gộp thông minh ${cleanList.length} học phần!`
      : `Đã cộng dồn ${cleanList.length} học phần vào thời khóa biểu!`;
  showToast(msg, "success");
}
