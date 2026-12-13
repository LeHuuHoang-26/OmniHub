(() => {
  const DAY_NAMES = {
    2: "Thứ 2",
    3: "Thứ 3",
    4: "Thứ 4",
    5: "Thứ 5",
    6: "Thứ 6",
    7: "Thứ 7",
    8: "Chủ nhật",
  };

  const PALETTE = [
    "#E58B73", "#6FAAD8", "#64B59A", "#9B8AD8",
    "#DFA85A", "#DF85A5", "#5EB5B2", "#7E93DF",
    "#8CB872", "#E49B6B", "#C58AD4", "#D47E8E",
  ];

  const state = {
    app: null,
    activeView: "timetable",
    selectedWeek: 0, // 0 = all weeks
    timetableFit: true,
    lastFitRowHeight: null,
    lastFitCols: 0,
    captureRequestId: 0,
    excelRequestId: 0,
    imgPreviewVisible: true,
    imgZoom: "fit",
    captureBatches: [], // [{ batchId, index, filename, fileSize, formatLabel, previewDataUrl }]
    activeBatchId: null,
    reviewCourses: [],
    excelRows: [],
    excelAllFilteredIds: [],
    excelSelectedMap: new Map(), // id -> course obj
    excelMeta: null,
    xlLimit: 250,
    xlOnlySelected: false,
    xlFilteredTotal: 0,
    editingCourseId: null,
    editingSessions: [],
    editingColor: PALETTE[0],
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function nativeApi() {
    try {
      if (window.pywebview && window.pywebview.api) return window.pywebview.api;
      if (window.parent && window.parent !== window && window.parent.pywebview && window.parent.pywebview.api) {
        return window.parent.pywebview.api;
      }
    } catch (_e) {}
    return null;
  }

  async function reqJson(url, options = {}) {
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

  const REST_API = {
    get_app_state: () => reqJson("/api/lumiscan/state"),
    switch_profile: (profileId) =>
      reqJson(`/api/lumiscan/profiles/${encodeURIComponent(profileId)}/switch`, { method: "POST" }),
    create_profile: (name, week1Monday) =>
      reqJson("/api/lumiscan/profiles", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, week1_monday: week1Monday || "" }),
      }),
    update_profile_meta: (profileId, name, week1Monday) =>
      reqJson(`/api/lumiscan/profiles/${encodeURIComponent(profileId)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, week1_monday: week1Monday || "" }),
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

  function api() {
    return REST_API;
  }

  function showToast(msg, type = "info") {
    const box = $("#toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 3400);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatCredits(val) {
    if (val === null || val === undefined || val === "") return "";
    const n = Number(val);
    return Number.isNaN(n) ? "" : String(Number(n.toFixed(2)));
  }

  function formatSessionsHtml(sessions) {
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

  function switchView(viewName) {
    state.activeView = viewName;
    $$(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    $$(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    if (viewName === "timetable" && state.app) {
      requestAnimationFrame(() => {
        if (typeof renderTimetable === "function") {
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
            const nextH = computeFitRowHeight(wrap, maxPeriod, Boolean(state.selectedWeek));
            if (nextH !== state.lastFitRowHeight) renderTimetable();
          }
        }
      });
    }
  }

  function hexToHsl(hex) {
    let raw = String(hex || "").trim().replace(/^#/, "");
    if (raw.length === 3) {
      raw = raw.split("").map((c) => c + c).join("");
    }
    if (!/^[0-9a-fA-F]{6}$/.test(raw)) {
      raw = "E58B73";
    }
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
    return {
      h: Math.round(h * 360),
      s: Math.round(s * 100),
      l: Math.round(l * 100),
    };
  }

  function getPastelTheme(hex, isDark) {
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

  function parseTimeToMinutes(hhmm) {
    const m = String(hhmm || "").match(/^(\d{1,2}):(\d{2})$/);
    if (!m) return null;
    return Number(m[1]) * 60 + Number(m[2]);
  }

  function getTodayDayNum() {
    const d = new Date().getDay();
    return d === 0 ? 8 : d + 1;
  }

  function formatTodayBadge() {
    const now = new Date();
    const dayNum = getTodayDayNum();
    const dd = String(now.getDate()).padStart(2, "0");
    const mm = String(now.getMonth() + 1).padStart(2, "0");
    return `Hôm nay · ${DAY_NAMES[dayNum] || ""}, ${dd}/${mm}`;
  }

  const SCALE_STEPS = [0.85, 0.9, 1.0, 1.1, 1.2];

  function applyScale(scale) {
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

  function applyTheme(theme, rerender = false, notifyParent = true) {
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

  async function refreshState() {
    state.app = await api().get_app_state();
    renderAll();
  }

  function renderAll() {
    if (!state.app) return;
    const { settings, profiles, active_profile } = state.app;
    state.timetableFit = settings.timetable_fit !== false;
    applyTheme(settings.theme, false, false);
    applyScale(settings.ui_scale ?? 1.0);

    // Sidebar profile dropdown
    const profSel = $("#profileSelect");
    profSel.innerHTML = profiles
      .map(
        (p) =>
          `<option value="${esc(p.id)}" ${p.id === active_profile.id ? "selected" : ""}>${esc(p.name)} (${p.course_count})</option>`
      )
      .join("");

    $("#navCourseBadge").textContent = String(active_profile.courses.length);

    renderTimetable();
    renderCoursesTable();
    renderSettings();
  }

  function getPeriodMap() {
    const map = {};
    const slots = (state.app && state.app.settings && state.app.settings.period_times) || [];
    slots.forEach((s) => {
      map[Number(s.period)] = { start: s.start, end: s.end };
    });
    return map;
  }

  function getAvailableWeeks(courses) {
    const set = new Set();
    courses.forEach((c) => {
      (c.weeks || []).forEach((w) => set.add(Number(w)));
    });
    if (set.size === 0) {
      for (let w = 1; w <= 16; w++) set.add(w);
    }
    return Array.from(set).sort((a, b) => a - b);
  }

  function computeDateLabel(week1Monday, weekNum, dayNum) {
    if (!week1Monday || !weekNum) return "";
    const parts = week1Monday.split("-").map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return "";
    const d = new Date(parts[0], parts[1] - 1, parts[2]);
    d.setDate(d.getDate() + (weekNum - 1) * 7 + (dayNum - 2));
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    return `${dd}/${mm}`;
  }

  function computeFitRowHeight(wrap, maxPeriod, hasWeekDate) {
    const breakCount = (maxPeriod >= 6 ? 1 : 0) + (maxPeriod >= 11 ? 1 : 0);
    const wrapH = (wrap && wrap.clientHeight > 120) ? wrap.clientHeight : Math.max(420, window.innerHeight - 135);
    const headerH = hasWeekDate ? 54 : 46;
    const breakH = 22;
    const avail = wrapH - headerH - breakCount * breakH - 6;
    return Math.max(36, Math.min(72, Math.floor(avail / Math.max(1, maxPeriod))));
  }

  function renderTimetable() {
    const profile = state.app.active_profile;
    const settings = state.app.settings;
    const courses = profile.courses || [];
    const conflicts = state.app.conflicts || [];
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const todayDayNum = getTodayDayNum();

    const conflictIds = new Set();
    conflicts.forEach((cf) => {
      if (cf.course_a_id) conflictIds.add(cf.course_a_id);
      if (cf.course_b_id) conflictIds.add(cf.course_b_id);
    });

    $("#ttProfileTitle").textContent = profile.name || "Thời khóa biểu";
    const todayBadge = $("#todayBadge");
    if (todayBadge) todayBadge.textContent = formatTodayBadge();

    // Week dropdown
    const weeks = getAvailableWeeks(courses);
    if (state.selectedWeek && !weeks.includes(state.selectedWeek)) {
      state.selectedWeek = 0;
    }
    const weekSel = $("#weekSelect");
    weekSel.innerHTML =
      `<option value="0" ${state.selectedWeek === 0 ? "selected" : ""}>Tất cả tuần</option>` +
      weeks.map((w) => `<option value="${w}" ${state.selectedWeek === w ? "selected" : ""}>Tuần ${w}</option>`).join("");

    $("#btnWeekAll").classList.toggle("active", state.selectedWeek === 0);

    // Filter active courses for stats & grid
    const visibleCourses = state.selectedWeek
      ? courses.filter((c) => !c.weeks || c.weeks.length === 0 || c.weeks.includes(state.selectedWeek))
      : courses;

    const totalCredits = visibleCourses.reduce((acc, c) => acc + (Number(c.credits) || 0), 0);
    const totalSessions = visibleCourses.reduce((acc, c) => acc + (c.sessions ? c.sessions.length : 0), 0);

    const statsParts = [
      `<span class="stat-pill"><strong>${visibleCourses.length}</strong> học phần</span>`,
      `<span class="stat-pill"><strong>${Number(totalCredits.toFixed(1))}</strong> tín chỉ</span>`,
      `<span class="stat-pill"><strong>${totalSessions}</strong> buổi/tuần</span>`,
    ];
    if (conflicts.length > 0) {
      statsParts.push(
        `<span id="statConflictPill" class="stat-pill danger">Trùng lịch: <strong>${conflicts.length}</strong></span>`
      );
    }
    $("#ttStatsRow").innerHTML = statsParts.join("");

    const banner = $("#conflictBanner");
    if (conflicts.length > 0) {
      banner.classList.remove("hidden");
      banner.innerHTML =
        `<strong>Cảnh báo trùng lịch (${conflicts.length}):</strong> ` +
        conflicts
          .map(
            (cf) =>
              `${esc(cf.course_a_name)} &harr; ${esc(cf.course_b_name)} (${esc(cf.day_label)}, Tiết ${esc(cf.overlap_periods)}, Tuần ${esc(cf.shared_weeks)})`
          )
          .join(" &nbsp;|&nbsp; ");
    } else {
      banner.classList.add("hidden");
    }

    if (courses.length === 0) {
      $("#view-timetable").classList.remove("is-fit-view");
      $("#timetableEmpty").classList.remove("hidden");
      $("#timetableWrap").classList.add("hidden");
      state.lastFitRowHeight = null;
      return;
    }
    $("#timetableEmpty").classList.add("hidden");
    $("#timetableWrap").classList.remove("hidden");
    $("#view-timetable").classList.toggle("is-fit-view", Boolean(state.timetableFit));

    const hasSunday = Boolean(settings.show_sunday) || courses.some((c) => (c.sessions || []).some((s) => s.day === 8));
    const days = hasSunday ? [2, 3, 4, 5, 6, 7, 8] : [2, 3, 4, 5, 6, 7];

    let maxPeriod = 10;
    courses.forEach((c) => {
      (c.sessions || []).forEach((s) => {
        if (s.end_period > maxPeriod) maxPeriod = Math.min(13, s.end_period);
      });
    });

    const pmap = getPeriodMap();
    const grid = $("#timetableGrid");
    const wrap = $("#timetableWrap");

    const breakCount = (maxPeriod >= 6 ? 1 : 0) + (maxPeriod >= 11 ? 1 : 0);
    let rowHeight = 62;
    let breakH = 28;
    if (state.timetableFit) {
      breakH = 22;
      rowHeight = computeFitRowHeight(wrap, maxPeriod, Boolean(state.selectedWeek));
      state.lastFitRowHeight = rowHeight;
      state.lastFitCols = days.length;
    } else {
      state.lastFitRowHeight = null;
    }
    grid.style.setProperty("--tt-row-h", `${rowHeight}px`);
    grid.classList.toggle("is-fit", state.timetableFit);
    grid.classList.toggle("is-compact", rowHeight < 54);

    const periodTopPx = (p) => {
      let y = (p - 1) * rowHeight;
      if (p >= 6) y += breakH;
      if (p >= 11) y += breakH;
      return y;
    };

    const rowDefs = ["auto"];
    for (let p = 1; p <= maxPeriod; p++) {
      if (p === 6 || p === 11) rowDefs.push(`${breakH}px`);
      rowDefs.push(`${rowHeight}px`);
    }

    grid.style.gridTemplateColumns = state.timetableFit
      ? `84px repeat(${days.length}, minmax(88px, 1fr))`
      : `88px repeat(${days.length}, minmax(108px, 1fr))`;
    grid.style.gridTemplateRows = rowDefs.join(" ");

    let html = '<div class="tt-corner" style="grid-column:1;grid-row:1">Tiết học</div>';
    days.forEach((d, dayIdx) => {
      const isToday = d === todayDayNum;
      const dateStr = state.selectedWeek ? computeDateLabel(profile.week1_monday, state.selectedWeek, d) : "";
      html += `
        <div class="tt-day-head ${isToday ? "is-today" : ""}" style="grid-column:${dayIdx + 2};grid-row:1">
          <div class="tt-day-title-row">
            <span>${esc(DAY_NAMES[d])}</span>
            ${isToday ? '<span class="tt-today-pill">Hôm nay</span>' : ""}
          </div>
          ${dateStr ? `<div class="tt-day-sub">${esc(dateStr)}</div>` : ""}
        </div>`;
    });

    let curRow = 2;
    for (let p = 1; p <= maxPeriod; p++) {
      if (p === 6) {
        html += `<div class="tt-session-break-row" style="grid-column:1 / -1;grid-row:${curRow}">Nghỉ trưa · Buổi chiều (12:30 – 17:20)</div>`;
        curRow++;
      } else if (p === 11) {
        html += `<div class="tt-session-break-row" style="grid-column:1 / -1;grid-row:${curRow}">Nghỉ chiều · Buổi tối (17:30 – 20:20)</div>`;
        curRow++;
      }
      const sessionClass = p <= 5 ? "morning" : p <= 10 ? "afternoon" : "evening";
      const slot = pmap[p];
      const timeStr = slot ? `${slot.start}–${slot.end}` : "";
      html += `
        <div class="tt-period-label is-${sessionClass}" style="grid-column:1;grid-row:${curRow}">
          <div class="tt-period-head">
            <span class="session-dot ${sessionClass}"></span>
            <strong>Tiết ${p}</strong>
          </div>
          <span class="tt-period-time">${esc(timeStr)}</span>
        </div>`;
      days.forEach((d, dayIdx) => {
        html += `<div class="tt-cell ${d === todayDayNum ? "is-today" : ""}" style="grid-column:${dayIdx + 2};grid-row:${curRow}"></div>`;
      });
      curRow++;
    }

    grid.innerHTML = html;

    // Place session blocks inside day overlay columns
    days.forEach((dayNum, dayIdx) => {
      const overlay = document.createElement("div");
      overlay.className = "tt-day-col-overlay";
      overlay.style.gridColumn = String(dayIdx + 2);
      overlay.style.gridRow = `2 / ${curRow}`;

      // Collect sessions for this day
      const dayEvents = [];
      visibleCourses.forEach((course) => {
        (course.sessions || []).forEach((s) => {
          if (s.day === dayNum) {
            dayEvents.push({ course, session: s });
          }
        });
      });
      dayEvents.sort((a, b) => a.session.start_period - b.session.start_period);

      // Compute side-by-side columns for overlapping events
      const lanes = [];
      dayEvents.forEach((ev) => {
        let laneIdx = lanes.findIndex((endP) => endP < ev.session.start_period);
        if (laneIdx === -1) {
          laneIdx = lanes.length;
          lanes.push(ev.session.end_period);
        } else {
          lanes[laneIdx] = ev.session.end_period;
        }
        ev.lane = laneIdx;
      });

      dayEvents.forEach((ev) => {
        // Count max simultaneous lanes overlapping this event
        const concurrent = dayEvents.filter(
          (other) =>
            !(other.session.end_period < ev.session.start_period || other.session.start_period > ev.session.end_period)
        );
        const totalLanes = Math.max(1, ...concurrent.map((x) => x.lane + 1));

        const topPx = periodTopPx(ev.session.start_period) + 3;
        const bottomPx = periodTopPx(ev.session.end_period) + rowHeight - 3;
        const heightPx = Math.max(Math.min(44, rowHeight - 6), bottomPx - topPx);
        const widthPct = 100 / totalLanes;
        const leftPct = ev.lane * widthPct;

        const startSlot = pmap[ev.session.start_period];
        const endSlot = pmap[ev.session.end_period];
        const timeRange = startSlot && endSlot ? `${startSlot.start}–${endSlot.end}` : "";
        const periodLabel =
          ev.session.start_period === ev.session.end_period
            ? `T${ev.session.start_period}`
            : `T${ev.session.start_period}-${ev.session.end_period}`;

        const pastel = getPastelTheme(ev.course.color || PALETTE[0], isDark);
        const isConflict = conflictIds.has(ev.course.id);

        const card = document.createElement("div");
        card.className = `tt-course-card${isConflict ? " has-conflict" : ""}`;
        card.style.top = `${topPx}px`;
        card.style.height = `${heightPx}px`;
        card.style.left = `calc(${leftPct}% + 4px)`;
        card.style.width = `calc(${widthPct}% - 8px)`;
        card.style.background = pastel.bg;
        card.style.borderColor = pastel.border;
        card.style.borderLeftColor = pastel.accent;
        card.style.color = pastel.title;

        card.innerHTML = `
          <div class="tt-card-top" style="color:${pastel.meta}">
            <div class="tt-card-top-left">
              ${ev.session.room ? `<span class="tt-room-tag" style="background:${pastel.roomBg};color:${pastel.roomText}">${esc(ev.session.room)}</span>` : ""}
              <span class="tt-time-tag">${esc(timeRange || periodLabel)}</span>
            </div>
            ${isConflict ? '<span class="tt-conflict-dot" title="Trùng lịch">!</span>' : ""}
          </div>
          <div class="tt-card-title">${esc(ev.course.name)}</div>
          ${heightPx >= 88 && ev.course.lecturer ? `<div class="tt-card-sub" style="color:${pastel.meta}">${esc(ev.course.lecturer)}</div>` : ""}
          ${heightPx >= 112 && ev.course.weeks_raw ? `<div class="tt-card-sub" style="color:${pastel.meta}">Tuần: ${esc(ev.course.weeks_raw)}</div>` : ""}
        `;
        card.title = `${ev.course.code} — ${ev.course.name}\n${periodLabel} (${timeRange})\nPhòng: ${ev.session.room || "-"}\nGV: ${ev.course.lecturer || "-"}\nTuần: ${ev.course.weeks_raw || "-"}`;
        card.addEventListener("click", () => openCourseModal(ev.course.id));
        overlay.appendChild(card);
      });

      // Live current-time indicator on Today's column
      if (dayNum === todayDayNum) {
        const now = new Date();
        const nowMin = now.getHours() * 60 + now.getMinutes();
        let nowY = null;
        for (let p = 1; p <= maxPeriod; p++) {
          const sl = pmap[p];
          if (!sl) continue;
          const sMin = parseTimeToMinutes(sl.start);
          const eMin = parseTimeToMinutes(sl.end);
          if (sMin === null || eMin === null) continue;
          if (nowMin >= sMin && nowMin <= eMin) {
            nowY = periodTopPx(p) + ((nowMin - sMin) / Math.max(1, eMin - sMin)) * rowHeight;
            break;
          }
          const nextSl = p < maxPeriod ? pmap[p + 1] : null;
          if (nextSl) {
            const nsMin = parseTimeToMinutes(nextSl.start);
            if (nsMin !== null && nowMin > eMin && nowMin < nsMin) {
              const yEnd = periodTopPx(p) + rowHeight;
              const yNext = periodTopPx(p + 1);
              nowY = yEnd + ((nowMin - eMin) / Math.max(1, nsMin - eMin)) * (yNext - yEnd);
              break;
            }
          }
        }
        if (nowY !== null) {
          const line = document.createElement("div");
          line.className = "tt-now-line";
          line.style.top = `${Math.round(nowY)}px`;
          overlay.appendChild(line);
        }
      }

      grid.appendChild(overlay);
    });
  }

  // Client-side high-DPI PNG renderer
  async function exportTimetablePng() {
    const profile = state.app.active_profile;
    const settings = state.app.settings;
    const courses = profile.courses || [];
    if (!courses.length) {
      showToast("Chưa có môn học để xuất ảnh.", "error");
      return;
    }

    const visibleCourses = state.selectedWeek
      ? courses.filter((c) => !c.weeks || c.weeks.length === 0 || c.weeks.includes(state.selectedWeek))
      : courses;

    const hasSunday = Boolean(settings.show_sunday) || courses.some((c) => (c.sessions || []).some((s) => s.day === 8));
    const days = hasSunday ? [2, 3, 4, 5, 6, 7, 8] : [2, 3, 4, 5, 6, 7];
    let maxPeriod = 10;
    courses.forEach((c) => (c.sessions || []).forEach((s) => { if (s.end_period > maxPeriod) maxPeriod = Math.min(13, s.end_period); }));
    const pmap = getPeriodMap();

    const dpr = 2;
    const leftW = 100;
    const colW = 175;
    const headH = 54;
    const titleH = 58;
    const rowH = 58;
    const pad = 20;
    const totalW = pad * 2 + leftW + colW * days.length;
    const totalH = pad * 2 + titleH + headH + rowH * maxPeriod;

    const canvas = document.createElement("canvas");
    canvas.width = totalW * dpr;
    canvas.height = totalH * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);

    // Background (Warm Cream)
    ctx.fillStyle = "#FAF6F0";
    ctx.fillRect(0, 0, totalW, totalH);

    // Title
    ctx.fillStyle = "#3A322C";
    ctx.font = "bold 20px 'Segoe UI', sans-serif";
    const weekLabel = state.selectedWeek ? ` · Tuần ${state.selectedWeek}` : " · Tất cả tuần";
    ctx.fillText(`${profile.name || "Thời khóa biểu"}${weekLabel}`, pad, pad + 26);
    ctx.fillStyle = "#84786D";
    ctx.font = "12px 'Segoe UI', sans-serif";
    ctx.fillText(`Xuất từ LumiScan · ${visibleCourses.length} học phần`, pad, pad + 45);

    const gx = pad;
    const gy = pad + titleH;
    const gw = leftW + colW * days.length;
    const gh = headH + rowH * maxPeriod;

    // Grid container (Warm Ivory)
    ctx.fillStyle = "#FFFDFA";
    ctx.fillRect(gx, gy, gw, gh);
    ctx.strokeStyle = "#DCCEB9";
    ctx.lineWidth = 1;
    ctx.strokeRect(gx, gy, gw, gh);

    // Header row
    ctx.fillStyle = "#F3ECE2";
    ctx.fillRect(gx, gy, gw, headH);
    ctx.fillStyle = "#3A322C";
    ctx.font = "bold 13px 'Segoe UI', sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("Tiết học", gx + leftW / 2, gy + 32);

    days.forEach((d, idx) => {
      const cx = gx + leftW + idx * colW;
      ctx.strokeStyle = "#E4D9C8";
      ctx.beginPath();
      ctx.moveTo(cx, gy);
      ctx.lineTo(cx, gy + gh);
      ctx.stroke();
      ctx.fillStyle = "#3A322C";
      ctx.font = "bold 13px 'Segoe UI', sans-serif";
      const dateStr = state.selectedWeek ? computeDateLabel(profile.week1_monday, state.selectedWeek, d) : "";
      ctx.fillText(DAY_NAMES[d], cx + colW / 2, dateStr ? gy + 24 : gy + 32);
      if (dateStr) {
        ctx.fillStyle = "#84786D";
        ctx.font = "11px 'Segoe UI', sans-serif";
        ctx.fillText(dateStr, cx + colW / 2, gy + 41);
      }
    });

    // Horizontal period rows
    for (let p = 1; p <= maxPeriod; p++) {
      const ry = gy + headH + (p - 1) * rowH;
      ctx.strokeStyle = (p === 6 || p === 11) ? "#CBBBA3" : "#EDE3D5";
      ctx.lineWidth = (p === 6 || p === 11) ? 1.5 : 1;
      ctx.beginPath();
      ctx.moveTo(gx, ry);
      ctx.lineTo(gx + gw, ry);
      ctx.stroke();

      ctx.fillStyle = "#3A322C";
      ctx.font = "bold 12px 'Segoe UI', sans-serif";
      ctx.fillText(`Tiết ${p}`, gx + leftW / 2, ry + 25);
      const slot = pmap[p];
      if (slot) {
        ctx.fillStyle = "#84786D";
        ctx.font = "10.5px 'Segoe UI', sans-serif";
        ctx.fillText(`${slot.start}–${slot.end}`, gx + leftW / 2, ry + 41);
      }
    }
    ctx.lineWidth = 1;

    // Pastel Course blocks
    ctx.textAlign = "left";
    days.forEach((dayNum, dayIdx) => {
      const evs = [];
      visibleCourses.forEach((c) => {
        (c.sessions || []).forEach((s) => {
          if (s.day === dayNum) evs.push({ c, s });
        });
      });
      evs.sort((a, b) => a.s.start_period - b.s.start_period);

      evs.forEach(({ c, s }) => {
        const bx = gx + leftW + dayIdx * colW + 4;
        const by = gy + headH + (s.start_period - 1) * rowH + 4;
        const bw = colW - 8;
        const bh = (s.end_period - s.start_period + 1) * rowH - 8;
        const pastel = getPastelTheme(c.color || PALETTE[0], false);

        ctx.fillStyle = pastel.bg;
        ctx.beginPath();
        ctx.roundRect(bx, by, bw, bh, 10);
        ctx.fill();

        ctx.strokeStyle = pastel.border;
        ctx.stroke();

        // Left pastel accent strip
        ctx.save();
        ctx.beginPath();
        ctx.roundRect(bx, by, bw, bh, 10);
        ctx.clip();
        ctx.fillStyle = pastel.accent;
        ctx.fillRect(bx, by, 4, bh);

        ctx.fillStyle = pastel.title;
        ctx.font = "bold 12px 'Segoe UI', sans-serif";
        const words = (c.name || "").split(" ");
        let line1 = "";
        let line2 = "";
        for (const w of words) {
          const test = line1 ? `${line1} ${w}` : w;
          if (ctx.measureText(test).width <= bw - 18) {
            line1 = test;
          } else {
            line2 = line2 ? `${line2} ${w}` : w;
          }
        }
        ctx.fillText(line1, bx + 10, by + 18);
        let textY = by + 33;
        if (line2) {
          ctx.fillText(line2, bx + 10, textY);
          textY += 15;
        }
        ctx.font = "11px 'Segoe UI', sans-serif";
        ctx.fillStyle = pastel.meta;
        const pTxt = s.start_period === s.end_period ? `T${s.start_period}` : `T${s.start_period}-${s.end_period}`;
        ctx.fillText(`${s.room ? s.room + " · " : ""}${pTxt}`, bx + 10, textY);
        if (bh >= 82 && c.lecturer) {
          ctx.fillText(c.lecturer, bx + 10, textY + 15);
        }
        ctx.restore();
      });
    });

    const dataUrl = canvas.toDataURL("image/png");
    try {
      const res = await api().save_png_data_url(dataUrl, "LumiScan_TKB.png");
      if (res && res.error) {
        showToast(res.error, "error");
      } else if (res && !res.cancelled) {
        showToast("Đã lưu ảnh thời khóa biểu!", "success");
      }
    } catch (err) {
      showToast(`Lỗi lưu ảnh PNG: ${(err && err.message) || err}`, "error");
    }
  }

  // ================= CAPTURE (MULTI-IMAGE) & EXCEL (SEPARATED) =================
  function formatBytes(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return "";
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function syncCaptureView() {
    const hasData = state.captureBatches.length > 0 || state.reviewCourses.length > 0;
    $("#captureLoading").classList.add("hidden");
    $("#captureDropzone").classList.toggle("hidden", hasData);
    $("#imageReviewPane").classList.toggle("hidden", !hasData);
    $("#btnClearCaptureAll").classList.toggle("hidden", !hasData);
  }

  function syncExcelView() {
    const hasExcel = Boolean(state.excelMeta);
    $("#excelLoading").classList.add("hidden");
    $("#excelDropzone").classList.toggle("hidden", hasExcel);
    $("#excelPickerPane").classList.toggle("hidden", !hasExcel);
    $("#btnCloseExcelFile").classList.toggle("hidden", !hasExcel);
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
    const hint = $("#xlConflictHint");
    if (hint) hint.classList.add("hidden");
    const searchInp = $("#xlSearchInput");
    if (searchInp) searchInp.value = "";
    const grpInp = $("#xlGroupInput");
    if (grpInp) grpInp.value = "";
    const daySel = $("#xlDaySelect");
    if (daySel) daySel.value = "0";
    const onlyBtn = $("#btnXlOnlySelected");
    if (onlyBtn) onlyBtn.classList.remove("active");
    const loadBtn = $("#btnXlLoadMore");
    if (loadBtn) loadBtn.classList.add("hidden");
    syncExcelView();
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

  function openImageLightbox() {
    const src = $("#imgPreviewEl") && $("#imgPreviewEl").getAttribute("src");
    if (!src) return;
    $("#lightboxImg").src = src;
    $("#imageLightbox").classList.remove("hidden");
  }

  function closeImageLightbox() {
    const lb = $("#imageLightbox");
    if (lb) lb.classList.add("hidden");
  }

  function appendCaptureResult(res) {
    if (!res || res.cancelled) return;
    if (res.error) {
      showToast(res.error, "error");
      return;
    }
    const batchId = `bat_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`;
    const nextIdx = (state.captureBatches.reduce((m, b) => Math.max(m, b.index), 0)) + 1;
    const batch = {
      batchId,
      index: nextIdx,
      filename: res.filename || `capture_${nextIdx}.png`,
      fileSize: res.file_size || 0,
      formatLabel: res.format_label || "Ảnh OCR",
      previewDataUrl: res.preview_data_url || "",
    };
    state.captureBatches.push(batch);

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
    showToast(`Ảnh #${nextIdx}: nhận diện thêm ${incoming.length} học phần (Tổng chờ: ${state.reviewCourses.length})!`, "success");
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

    $("#xlGroupList").innerHTML = (res.class_groups || [])
      .map((g) => `<option value="${esc(g)}"></option>`)
      .join("");

    const xlWrap = $(".xl-table-wrap");
    if (xlWrap) xlWrap.scrollTop = 0;

    renderExcelTable(state.xlFilteredTotal);
    setExcelLoading(false);
    showToast(`Đã tải ${state.xlFilteredTotal} lớp học phần từ Excel (0 MB OCR)!`, "success");
  }

  function renderImageReviewTable() {
    updateImageReviewSummary();
    const tbody = $("#reviewTableBody");
    if (!state.reviewCourses.length) {
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">Chưa tách được dòng nào. Nhấn "+ Thêm dòng" để nhập nhanh hoặc thử ảnh rõ hơn.</td></tr>';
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

  async function runExcelFilter(resetLimit = true) {
    if (resetLimit) {
      state.xlLimit = 250;
    }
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

  function checkExcelConflicts() {
    const selected = Array.from(state.excelSelectedMap.values());
    const existing = (state.app && state.app.active_profile && state.app.active_profile.courses) || [];
    const combined = [...existing, ...selected];
    const msgs = [];
    for (let i = 0; i < combined.length; i++) {
      for (let j = i + 1; j < combined.length; j++) {
        const a = combined[i];
        const b = combined[j];
        // Only highlight if at least one is from selected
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
      tbody.innerHTML = '<tr><td colspan="7" style="text-align:center;color:var(--text-muted);padding:24px;">Không có học phần nào khớp bộ lọc.</td></tr>';
      $("#xlFootNote").textContent = state.xlOnlySelected ? "Chưa có môn nào được chọn khớp bộ lọc" : "Hiển thị 0 kết quả";
      if (loadMoreBtn) loadMoreBtn.classList.add("hidden");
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
        if (trEl) trEl.classList.add("row-selected");
      } else if (rowObj) {
        state.excelSelectedMap.delete(rowObj.id);
        if (trEl) trEl.classList.remove("row-selected");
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
      if (loadMoreBtn) loadMoreBtn.classList.add("hidden");
    } else if (filteredTotal > state.excelRows.length) {
      const rem = filteredTotal - state.excelRows.length;
      $("#xlFootNote").textContent = `Đang hiển thị ${state.excelRows.length} / ${filteredTotal} kết quả khớp`;
      if (loadMoreBtn) {
        loadMoreBtn.textContent = `Xem thêm (+${Math.min(250, rem)} / còn ${rem})`;
        loadMoreBtn.classList.remove("hidden");
      }
    } else {
      $("#xlFootNote").textContent = `Hiển thị ${state.excelRows.length} học phần`;
      if (loadMoreBtn) loadMoreBtn.classList.add("hidden");
    }
    checkExcelConflicts();
  }

  async function importCoursesList(coursesList, mode) {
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
    renderAll();
    switchView("timetable");
    const msg =
      mode === "replace"
        ? `Đã thay thế thời khóa biểu bằng ${cleanList.length} học phần!`
        : mode === "smart_merge"
        ? `Đã cộng dồn & gộp thông minh ${cleanList.length} học phần!`
        : `Đã cộng dồn ${cleanList.length} học phần vào thời khóa biểu!`;
    showToast(msg, "success");
  }

  function isExcelFilename(name) {
    return /\.(xlsx|xlsm|csv)$/i.test(name || "");
  }

  async function processImageFilesList(files) {
    const list = Array.from(files || []).filter(Boolean);
    if (!list.length) return;
    switchView("capture");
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

  async function processExcelFile(file) {
    if (!file) return;
    switchView("excel");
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

  async function handleDroppedFiles(fileList) {
    const files = Array.from(fileList || []).filter(Boolean);
    if (!files.length) return;
    const xlFiles = files.filter((f) => isExcelFilename(f.name));
    const imgFiles = files.filter((f) => !isExcelFilename(f.name));
    if (xlFiles.length) {
      await processExcelFile(xlFiles[0]);
    }
    if (imgFiles.length) {
      await processImageFilesList(imgFiles);
    }
  }

  // ================= COURSES LIST & MODAL =================
  function renderCoursesTable() {
    const tbody = $("#coursesTableBody");
    const q = ($("#courseSearchInput").value || "").trim().toLowerCase();
    const courses = (state.app && state.app.active_profile && state.app.active_profile.courses) || [];
    const filtered = q
      ? courses.filter((c) => `${c.code} ${c.name} ${c.lecturer} ${c.schedule_raw}`.toLowerCase().includes(q))
      : courses;

    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);padding:26px;">Không có học phần nào.</td></tr>';
      return;
    }

    const sourceLabels = {
      excel: "Excel",
      image_ocr: "Ảnh OCR",
      merged: "Gộp",
      manual: "Thủ công",
    };

    tbody.innerHTML = filtered
      .map(
        (c) => `
        <tr>
          <td><span class="color-dot" style="background:${esc(c.color || "#4F6BED")}"></span></td>
          <td><code>${esc(c.code || "-")}</code></td>
          <td>
            <strong>${esc(c.name)}</strong>
            <span class="source-tag ${c.source === "merged" ? "merged" : ""}">${esc(sourceLabels[c.source] || c.source || "Thủ công")}</span>
          </td>
          <td>${esc(formatCredits(c.credits))}</td>
          <td>${esc(c.lecturer || "-")}</td>
          <td><div class="parsed-badges">${formatSessionsHtml(c.sessions)}</div></td>
          <td>${esc(c.weeks_raw || "-")}</td>
          <td>
            <div class="action-group">
              <button class="btn btn-ghost btn-sm btn-edit-crs" data-id="${esc(c.id)}">Sửa</button>
              <button class="btn btn-ghost btn-sm btn-del-crs" data-id="${esc(c.id)}" style="color:var(--danger)">Xóa</button>
            </div>
          </td>
        </tr>
      `
      )
      .join("");

    tbody.querySelectorAll(".btn-edit-crs").forEach((b) =>
      b.addEventListener("click", () => openCourseModal(b.dataset.id))
    );
    tbody.querySelectorAll(".btn-del-crs").forEach((b) =>
      b.addEventListener("click", async () => {
        state.app = await api().delete_course(state.app.active_profile.id, b.dataset.id);
        renderAll();
        showToast("Đã xóa học phần.");
      })
    );
  }

  function openCourseModal(courseId = null) {
    const courses = state.app.active_profile.courses || [];
    const existing = courseId ? courses.find((c) => c.id === courseId) : null;

    state.editingCourseId = existing ? existing.id : null;
    $("#courseModalTitle").textContent = existing ? "Chỉnh sửa học phần" : "Thêm học phần mới";
    $("#editCode").value = existing ? existing.code || "" : "";
    $("#editName").value = existing ? existing.name || "" : "";
    $("#editCredits").value = existing && existing.credits != null ? existing.credits : "";
    $("#editLecturer").value = existing ? existing.lecturer || "" : "";
    $("#editWeeks").value = existing ? existing.weeks_raw || "" : "1-16";

    state.editingSessions = existing && existing.sessions && existing.sessions.length
      ? JSON.parse(JSON.stringify(existing.sessions))
      : [{ day: 2, start_period: 1, end_period: 2, room: "" }];
    state.editingColor = (existing && existing.color) || PALETTE[Math.floor(Math.random() * PALETTE.length)];

    $("#btnModalDeleteCourse").classList.toggle("hidden", !existing);
    renderModalSessions();
    renderColorSwatches();
    $("#courseModal").classList.remove("hidden");
  }

  function renderModalSessions() {
    const box = $("#editSessionsList");
    box.innerHTML = state.editingSessions
      .map(
        (s, idx) => `
        <div class="session-row" data-idx="${idx}">
          <select class="select-input sess-day">
            ${[2, 3, 4, 5, 6, 7, 8]
              .map((d) => `<option value="${d}" ${Number(s.day) === d ? "selected" : ""}>${DAY_NAMES[d]}</option>`)
              .join("")}
          </select>
          <input type="number" min="1" max="15" class="text-input sess-sp" value="${s.start_period}" title="Từ tiết" />
          <input type="number" min="1" max="15" class="text-input sess-ep" value="${s.end_period}" title="Đến tiết" />
          <input type="text" class="text-input sess-room" value="${esc(s.room || "")}" placeholder="Phòng (vd: H302)" />
          <button class="icon-btn btn-rm-sess" data-idx="${idx}">&times;</button>
        </div>
      `
      )
      .join("");

    box.querySelectorAll(".session-row").forEach((row) => {
      const idx = Number(row.dataset.idx);
      row.querySelector(".sess-day").addEventListener("change", (e) => {
        state.editingSessions[idx].day = Number(e.target.value);
      });
      row.querySelector(".sess-sp").addEventListener("input", (e) => {
        state.editingSessions[idx].start_period = Math.max(1, Number(e.target.value) || 1);
      });
      row.querySelector(".sess-ep").addEventListener("input", (e) => {
        state.editingSessions[idx].end_period = Math.max(1, Number(e.target.value) || 1);
      });
      row.querySelector(".sess-room").addEventListener("input", (e) => {
        state.editingSessions[idx].room = e.target.value;
      });
      row.querySelector(".btn-rm-sess").addEventListener("click", () => {
        state.editingSessions.splice(idx, 1);
        renderModalSessions();
      });
    });
  }

  function renderColorSwatches() {
    const row = $("#colorPaletteRow");
    row.innerHTML = PALETTE.map(
      (col) => `<button type="button" class="color-swatch ${col === state.editingColor ? "selected" : ""}" style="background:${col}" data-col="${col}"></button>`
    ).join("");
    row.querySelectorAll(".color-swatch").forEach((b) => {
      b.addEventListener("click", () => {
        state.editingColor = b.dataset.col;
        renderColorSwatches();
      });
    });
  }

  // ================= SETTINGS =================
  function renderSettings() {
    const settings = state.app.settings;
    const profile = state.app.active_profile;
    $("#chkShowSunday").checked = Boolean(settings.show_sunday);
    const chkFit = $("#chkFitTimetable");
    if (chkFit) chkFit.checked = Boolean(state.timetableFit);
    $("#setProfileName").value = profile.name || "";
    $("#setWeek1Monday").value = profile.week1_monday || "";

    const grid = $("#periodSlotsGrid");
    grid.innerHTML = (settings.period_times || [])
      .map(
        (slot) => `
        <div class="period-slot-item" data-period="${slot.period}">
          <span>Tiết ${slot.period}</span>
          <input type="time" class="slot-start" value="${esc(slot.start)}" />
          <em>–</em>
          <input type="time" class="slot-end" value="${esc(slot.end)}" />
        </div>
      `
      )
      .join("");
  }

  // ================= EVENT BINDINGS =================
  function bindEvents() {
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
        const w1 = $("#newProfileWeek1").value;
        state.app = await api().create_profile(name, w1);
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

    // Timetable controls
    $("#btnQuickCapture").addEventListener("click", () => switchView("capture"));
    $("#btnQuickExcel").addEventListener("click", () => switchView("excel"));
    $("#btnEmptyGoCapture").addEventListener("click", () => switchView("capture"));
    $("#btnEmptyGoExcel").addEventListener("click", () => switchView("excel"));
    $("#btnEmptyAddManual").addEventListener("click", () => openCourseModal(null));

    // AI Q&A modal
    $("#btnAskAiModal").addEventListener("click", () => {
      $("#aiAnswerBox").classList.add("hidden");
      $("#aiAnswerBox").textContent = "";
      $("#aiAskModal").classList.remove("hidden");
      $("#aiQuestionInput").focus();
    });
    $("#btnCloseAiModal").addEventListener("click", () => $("#aiAskModal").classList.add("hidden"));
    $("#btnCancelAiModal").addEventListener("click", () => $("#aiAskModal").classList.add("hidden"));
    $("#aiAskModal").addEventListener("click", (e) => {
      if (e.target === $("#aiAskModal")) $("#aiAskModal").classList.add("hidden");
    });
    $("#aiQuestionInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.ctrlKey) {
        e.preventDefault();
        $("#btnSubmitAiAsk").click();
      }
    });
    $("#btnSubmitAiAsk").addEventListener("click", async () => {
      const q = ($("#aiQuestionInput").value || "").trim();
      if (!q) {
        showToast("Hãy nhập câu hỏi về thời khóa biểu.", "error");
        return;
      }
      const box = $("#aiAnswerBox");
      box.classList.remove("hidden");
      box.textContent = "Đang gọi AI local (tự động chọn GPU/CPU)...";
      try {
        const res = await reqJson("/api/ai/lumiscan/ask", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: q, profile_id: state.app.active_profile.id }),
        });
        box.textContent = res.answer || "Không có phản hồi.";
      } catch (err) {
        box.textContent = `Không gọi được AI local:\n${err.message}`;
      }
    });

    $("#btnWeekAll").addEventListener("click", () => {
      state.selectedWeek = 0;
      renderTimetable();
    });
    $("#weekSelect").addEventListener("change", (e) => {
      state.selectedWeek = Number(e.target.value || 0);
      renderTimetable();
    });
    $("#btnWeekPrev").addEventListener("click", () => {
      const weeks = getAvailableWeeks(state.app.active_profile.courses || []);
      if (!weeks.length) return;
      if (state.selectedWeek === 0) {
        state.selectedWeek = weeks[0];
      } else {
        const idx = weeks.indexOf(state.selectedWeek);
        state.selectedWeek = idx > 0 ? weeks[idx - 1] : 0;
      }
      renderTimetable();
    });
    $("#btnWeekNext").addEventListener("click", () => {
      const weeks = getAvailableWeeks(state.app.active_profile.courses || []);
      if (!weeks.length) return;
      if (state.selectedWeek === 0) {
        state.selectedWeek = weeks[0];
      } else {
        const idx = weeks.indexOf(state.selectedWeek);
        if (idx >= 0 && idx < weeks.length - 1) state.selectedWeek = weeks[idx + 1];
      }
      renderTimetable();
    });

    let resizeTimer = null;
    const scheduleFitRerender = () => {
      if (!state.timetableFit || state.activeView !== "timetable" || !state.app || document.hidden) return;
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        const wrap = $("#timetableWrap");
        if (!wrap || wrap.clientHeight < 120 || wrap.clientWidth < 180) return;
        const courses = state.app?.active_profile?.courses || [];
        if (!courses.length) return;
        let maxPeriod = 10;
        courses.forEach((c) => {
          (c.sessions || []).forEach((s) => {
            if (s.end_period > maxPeriod) maxPeriod = Math.min(13, s.end_period);
          });
        });
        const nextH = computeFitRowHeight(wrap, maxPeriod, Boolean(state.selectedWeek));
        if (nextH !== state.lastFitRowHeight) renderTimetable();
      }, 80);
    };
    window.addEventListener("resize", scheduleFitRerender);
    if (typeof ResizeObserver !== "undefined" && $("#timetableWrap")) {
      new ResizeObserver(scheduleFitRerender).observe($("#timetableWrap"));
    }

    $("#btnExportPng").addEventListener("click", exportTimetablePng);
    $("#btnExportIcs").addEventListener("click", async () => {
      try {
        const res = await api().export_file(state.app.active_profile.id, "ics");
        if (res && res.error) showToast(res.error, "error");
        else if (res && !res.cancelled) showToast("Đã xuất file .ICS thành công!", "success");
      } catch (err) {
        showToast(`Lỗi xuất .ICS: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnExportCsv").addEventListener("click", async () => {
      try {
        const res = await api().export_file(state.app.active_profile.id, "csv");
        if (res && res.error) showToast(res.error, "error");
        else if (res && !res.cancelled) showToast("Đã xuất file .CSV thành công!", "success");
      } catch (err) {
        showToast(`Lỗi xuất .CSV: ${(err && err.message) || err}`, "error");
      }
    });

    // Capture & Image OCR events (multi-capture accumulation)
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
        switchView("capture");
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
          switchView("capture");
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
      dragDepth = 0;
      if (e.dataTransfer && e.dataTransfer.files) handleDroppedFiles(e.dataTransfer.files);
    });

    // Separated Excel file picker & dropzone (0 MB OCR)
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
      dragDepth = 0;
      if (e.dataTransfer && e.dataTransfer.files) handleDroppedFiles(e.dataTransfer.files);
    });

    // Global drag-and-drop overlay & navigation guard
    let dragDepth = 0;
    window.addEventListener("dragenter", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
        dragDepth++;
        $("#globalDropOverlay").classList.remove("hidden");
      }
    });
    window.addEventListener("dragover", (e) => {
      e.preventDefault();
    });
    window.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) {
        $("#globalDropOverlay").classList.add("hidden");
      }
    });
    window.addEventListener("drop", (e) => {
      e.preventDefault();
      dragDepth = 0;
      $("#globalDropOverlay").classList.add("hidden");
      if (e.dataTransfer && e.dataTransfer.files) handleDroppedFiles(e.dataTransfer.files);
    });

    // Ctrl+V paste screenshot anywhere -> accumulates in Capture tab
    window.addEventListener("paste", (e) => {
      const items = e.clipboardData && e.clipboardData.items;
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
        processImageFilesList(pastedImages);
      }
    });

    // Image review actions & zoom / lightbox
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
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeImageLightbox();
        $("#courseModal").classList.add("hidden");
        $("#profileModal").classList.add("hidden");
        $("#aiAskModal").classList.add("hidden");
      }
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
          state.reviewCourses = res.courses.map((c) => {
            const orig = byId.get(c.id) || {};
            return { ...orig, ...c };
          });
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
    $("#btnImportSmartMerge").addEventListener("click", () => importCoursesList(state.reviewCourses, "smart_merge"));
    $("#btnImportAppend").addEventListener("click", () => importCoursesList(state.reviewCourses, "append"));
    $("#btnImportReplace").addEventListener("click", () => importCoursesList(state.reviewCourses, "replace"));

    // Excel picker actions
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
      importCoursesList(Array.from(state.excelSelectedMap.values()), "smart_merge")
    );
    $("#btnXlImportAppend").addEventListener("click", () =>
      importCoursesList(Array.from(state.excelSelectedMap.values()), "append")
    );
    $("#btnXlImportReplace").addEventListener("click", () =>
      importCoursesList(Array.from(state.excelSelectedMap.values()), "replace")
    );

    // Courses list & Modal
    $("#courseSearchInput").addEventListener("input", renderCoursesTable);
    $("#btnAddManualCourse").addEventListener("click", () => openCourseModal(null));
    $("#btnCloseCourseModal").addEventListener("click", () => $("#courseModal").classList.add("hidden"));
    $("#btnCancelCourseModal").addEventListener("click", () => $("#courseModal").classList.add("hidden"));
    $("#courseModal").addEventListener("click", (e) => {
      if (e.target === $("#courseModal")) $("#courseModal").classList.add("hidden");
    });
    $("#btnAddSessionRow").addEventListener("click", () => {
      state.editingSessions.push({ day: 2, start_period: 1, end_period: 2, room: "" });
      renderModalSessions();
    });
    $("#btnSaveCourseModal").addEventListener("click", async () => {
      const name = $("#editName").value.trim();
      if (!name) {
        showToast("Vui lòng nhập tên học phần.", "error");
        return;
      }
      const creditsVal = $("#editCredits").value.trim();
      const payload = {
        id: state.editingCourseId || "",
        code: $("#editCode").value.trim(),
        name,
        credits: creditsVal === "" ? null : Number(creditsVal),
        lecturer: $("#editLecturer").value.trim(),
        weeks_raw: $("#editWeeks").value.trim(),
        sessions: state.editingSessions,
        color: state.editingColor,
      };
      try {
        state.app = await api().upsert_course(state.app.active_profile.id, payload);
        $("#courseModal").classList.add("hidden");
        renderAll();
        showToast("Đã lưu học phần!", "success");
      } catch (err) {
        showToast(`Lỗi lưu học phần: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnModalDeleteCourse").addEventListener("click", async () => {
      if (!state.editingCourseId) return;
      try {
        state.app = await api().delete_course(state.app.active_profile.id, state.editingCourseId);
        $("#courseModal").classList.add("hidden");
        renderAll();
        showToast("Đã xóa học phần.");
      } catch (err) {
        showToast(`Lỗi xóa học phần: ${(err && err.message) || err}`, "error");
      }
    });

    // Display scale & Sunday settings (theme is controlled centrally by OmniHub main rail)
    $$(".scale-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const val = Number(btn.dataset.scale || 1);
        const applied = applyScale(val);
        requestAnimationFrame(() => renderTimetable());
        try {
          state.app = await api().update_settings({ ui_scale: applied });
        } catch (err) {
          showToast(`Lỗi lưu tỷ lệ: ${(err && err.message) || err}`, "error");
        }
      });
    });
    window.addEventListener("keydown", async (e) => {
      if (!e.ctrlKey || e.altKey || e.metaKey) return;
      let nextScale = null;
      const curScale = Number((state.app && state.app.settings && state.app.settings.ui_scale) || 1.0);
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
    $("#chkShowSunday").addEventListener("change", async (e) => {
      try {
        state.app = await api().update_settings({ show_sunday: e.target.checked });
        renderTimetable();
      } catch (err) {
        showToast(`Lỗi cập nhật cài đặt: ${(err && err.message) || err}`, "error");
      }
    });
    const chkFit = $("#chkFitTimetable");
    if (chkFit) {
      chkFit.addEventListener("change", async (e) => {
        state.timetableFit = Boolean(e.target.checked);
        try {
          state.app = await api().update_settings({ timetable_fit: state.timetableFit });
          renderTimetable();
        } catch (err) {
          showToast(`Lỗi cập nhật cài đặt: ${(err && err.message) || err}`, "error");
        }
      });
    }
    $("#btnSaveProfileMeta").addEventListener("click", async () => {
      try {
        const name = $("#setProfileName").value.trim();
        const w1 = $("#setWeek1Monday").value;
        state.app = await api().update_profile_meta(state.app.active_profile.id, name, w1);
        renderAll();
        showToast("Đã lưu thông tin học kỳ!", "success");
      } catch (err) {
        showToast(`Lỗi lưu học kỳ: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnExportJsonBackup").addEventListener("click", async () => {
      try {
        const res = await api().export_file(state.app.active_profile.id, "json");
        if (res && !res.cancelled) showToast("Đã sao lưu file JSON!", "success");
      } catch (err) {
        showToast(`Lỗi sao lưu JSON: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnDeleteProfile").addEventListener("click", async () => {
      try {
        const res = await api().delete_profile(state.app.active_profile.id);
        if (res.error) {
          showToast(res.error, "error");
          return;
        }
        state.app = res;
        state.selectedWeek = 0;
        renderAll();
        showToast("Đã xóa hồ sơ.");
      } catch (err) {
        showToast(`Lỗi xóa hồ sơ: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnResetPeriods").addEventListener("click", async () => {
      try {
        state.app = await api().reset_period_times();
        renderAll();
        showToast("Đã khôi phục giờ chuẩn Bách khoa ĐN!", "success");
      } catch (err) {
        showToast(`Lỗi khôi phục giờ chuẩn: ${(err && err.message) || err}`, "error");
      }
    });
    $("#btnSavePeriods").addEventListener("click", async () => {
      try {
        const slots = $$(".period-slot-item").map((el) => ({
          period: Number(el.dataset.period),
          start: el.querySelector(".slot-start").value,
          end: el.querySelector(".slot-end").value,
        }));
        state.app = await api().update_settings({ period_times: slots });
        renderTimetable();
        showToast("Đã lưu khung giờ tiết học!", "success");
      } catch (err) {
        showToast(`Lỗi lưu khung giờ: ${(err && err.message) || err}`, "error");
      }
    });
  }

  let initialized = false;
  async function init() {
    if (initialized) return;
    initialized = true;
    bindEvents();
    await refreshState();
  }

  window.addEventListener("message", (e) => {
    if (e.data && e.data.type === "omnihub-theme" && e.data.theme) {
      const incoming = e.data.theme === "dark" ? "dark" : "light";
      const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      if (incoming !== cur) {
        if (state.app && state.app.settings) state.app.settings.theme = incoming;
        applyTheme(incoming, true, false);
      }
    }
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
