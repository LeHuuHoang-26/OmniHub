/** Timetable grid, live time indicator, semester date/time modal, AI Q&A, and exports. */

import { $, $$, DAY_NAMES, PALETTE, api, esc, getPastelTheme, reqJson, showToast, state } from "./core.js?v=3";
import {
  buildSemesterPreviewHtml,
  computeAnchorMondayIso,
  computeDateLabel,
  computeSemesterSnapshot,
  computeWeek1MondayIso,
  formatLiveNowBadge,
  getAvailableWeeks,
  getTodayDayNum,
  normalizeToMondayIso,
  parseTimeToMinutes,
  toIsoDate,
} from "./semester_time.js?v=3";

let ctxRef = null;

export function computeFitRowHeight(wrap, maxPeriod, hasWeekDate) {
  const breakCount = (maxPeriod >= 6 ? 1 : 0) + (maxPeriod >= 11 ? 1 : 0);
  const wrapH = wrap && wrap.clientHeight > 120 ? wrap.clientHeight : Math.max(420, window.innerHeight - 135);
  const headerH = hasWeekDate ? 54 : 46;
  const breakH = 22;
  const avail = wrapH - headerH - breakCount * breakH - 6;
  return Math.max(36, Math.min(72, Math.floor(avail / Math.max(1, maxPeriod))));
}

export function updateLiveTimeOverlay(now = new Date()) {
  const ctx = state.ttOverlayCtx;
  if (!ctx) return;
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const hh = String(now.getHours()).padStart(2, "0");
  const mm = String(now.getMinutes()).padStart(2, "0");

  $$(".tt-course-card").forEach((card) => {
    const cardDay = Number(card.dataset.day || 0);
    const sp = Number(card.dataset.sp || 0);
    const ep = Number(card.dataset.ep || 0);
    const st = ctx.pmap[sp];
    const en = ctx.pmap[ep];
    const sMin = st ? parseTimeToMinutes(st.start) : null;
    const eMin = en ? parseTimeToMinutes(en.end) : null;
    const isActive =
      Boolean(ctx.isTodayShown) &&
      card.dataset.weekValid === "1" &&
      cardDay === ctx.todayDayNum &&
      sMin !== null &&
      eMin !== null &&
      nowMin >= sMin &&
      nowMin <= eMin;
    card.classList.toggle("is-now-active", isActive);
    const existingTag = card.querySelector(".tt-live-tag");
    if (isActive && !existingTag) {
      const topBox = card.querySelector(".tt-card-top");
      if (topBox) {
        const tag = document.createElement("span");
        tag.className = "tt-live-tag";
        tag.textContent = "Đang học";
        topBox.appendChild(tag);
      }
    } else if (!isActive && existingTag) {
      existingTag.remove();
    }
  });

  const line = $("#ttNowLine");
  if (!line || !ctx.todayOverlay) return;
  const { maxPeriod, rowHeight, breakH, pmap } = ctx;
  const periodTopPx = (p) => {
    let y = (p - 1) * rowHeight;
    if (p >= 6) y += breakH;
    if (p >= 11) y += breakH;
    return y;
  };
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
    line.style.top = `${Math.round(nowY)}px`;
    line.classList.remove("hidden");
    const tag = line.querySelector(".tt-now-tag");
    if (tag) tag.textContent = `${hh}:${mm}`;
  } else {
    line.classList.add("hidden");
  }
}

export function updateLiveClockUi() {
  const now = new Date();
  const todayIso = toIsoDate(now);

  const semClock = $("#semModalLiveClock");
  if (semClock && !$("#semesterTimeModal").classList.contains("hidden")) {
    const snapModal = state.app ? computeSemesterSnapshot(state.app.active_profile, now) : null;
    const periodPart = snapModal && snapModal.currentPeriod ? `Đang trong Tiết ${snapModal.currentPeriod}` : "Ngoài giờ tiết học";
    semClock.innerHTML = `<span>Hiện tại: <strong>${esc(formatLiveNowBadge(now))}</strong></span><span>${esc(periodPart)}</span>`;
  }

  if (!state.app) return;

  if (state.lastClockDateIso && state.lastClockDateIso !== todayIso) {
    state.lastClockDateIso = todayIso;
    renderTimetable();
    return;
  }
  state.lastClockDateIso = todayIso;

  const snap = computeSemesterSnapshot(state.app.active_profile, now);
  const pill = $("#nowStatusPill");
  if (pill) {
    pill.classList.remove("hidden", "is-live", "is-next");
    if (snap.activeSession) {
      const s = snap.activeSession;
      const roomTxt = s.room ? ` · ${s.room}` : "";
      pill.classList.add("is-live");
      pill.textContent = `Đang học: ${s.courseName}${roomTxt} (còn ${s.minutesLeft}p)`;
    } else if (snap.nextSession) {
      const n = snap.nextSession;
      const roomTxt = n.room ? ` · ${n.room}` : "";
      pill.classList.add("is-next");
      pill.textContent = `Sắp tới: ${n.courseName}${roomTxt} lúc ${n.startTime}`;
    } else {
      pill.classList.add("hidden");
      pill.textContent = "";
    }
  }

  const nowMin = now.getHours() * 60 + now.getMinutes();
  if (nowMin !== state.lastOverlayMinute) {
    state.lastOverlayMinute = nowMin;
    updateLiveTimeOverlay(now);
  }
}

export function startLiveClock() {
  if (state.liveClockTimer) return;
  updateLiveClockUi();
  state.liveClockTimer = setInterval(() => {
    if (!document.hidden) updateLiveClockUi();
  }, 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) updateLiveClockUi();
  });
}

function updateSemModalPreview() {
  if (!state.app) return;
  const w = Math.max(1, Number($("#semModalAnchorWeek").value) || 1);
  const w1 = $("#semModalWeek1Monday").value || "";
  const courses = state.app.active_profile?.courses || [];
  const btnToday = $("#btnSemModalTodayIsWeek");
  if (btnToday) btnToday.textContent = `Đặt hôm nay là Tuần ${w}`;
  $("#semModalPreview").innerHTML = buildSemesterPreviewHtml(w1, w, courses);
}

export function openSemesterTimeModal() {
  if (!state.app) return;
  const profile = state.app.active_profile;
  const snap = computeSemesterSnapshot(profile);
  const anchorWeek = snap.anchorWeek || 1;
  const w1 = snap.week1Monday || "";
  const anchorMon = w1 ? computeAnchorMondayIso(w1, anchorWeek) : "";

  $("#semModalAnchorWeek").value = String(anchorWeek);
  $("#semModalAnchorDate").value = anchorMon;
  $("#semModalWeek1Monday").value = w1;
  $("#semModalPeriodSummary").textContent = snap.usesCustomPeriods
    ? "Khung giờ: Đang dùng giờ riêng cho học kỳ này"
    : "Khung giờ: Dùng chung theo Cài đặt";

  $("#semesterTimeModal").classList.remove("hidden");
  updateSemModalPreview();
  updateLiveClockUi();
}

export function renderTimetable() {
  const profile = state.app.active_profile;
  const settings = state.app.settings;
  const courses = profile.courses || [];
  const conflicts = state.app.conflicts || [];
  const isDark = document.documentElement.getAttribute("data-theme") === "dark";
  state.renderedTheme = isDark ? "dark" : "light";
  const now = new Date();
  const todayDayNum = getTodayDayNum(now);
  const snap = computeSemesterSnapshot(profile, now);

  const conflictIds = new Set();
  conflicts.forEach((cf) => {
    if (cf.course_a_id) conflictIds.add(cf.course_a_id);
    if (cf.course_b_id) conflictIds.add(cf.course_b_id);
  });

  $("#ttProfileTitle").textContent = profile.name || "Thời khóa biểu";

  const weeks = getAvailableWeeks(courses);
  if (
    snap.configured &&
    snap.currentWeek !== null &&
    snap.currentWeek >= snap.minWeek &&
    snap.currentWeek <= snap.maxWeek &&
    !weeks.includes(snap.currentWeek)
  ) {
    weeks.push(snap.currentWeek);
    weeks.sort((a, b) => a - b);
  }
  if (state.selectedWeek && !weeks.includes(state.selectedWeek)) {
    state.selectedWeek = 0;
  }

  const weekSel = $("#weekSelect");
  weekSel.innerHTML =
    `<option value="0" ${state.selectedWeek === 0 ? "selected" : ""}>Chọn tuần...</option>` +
    weeks
      .map((w) => {
        const isBreakWeek = snap.courseWeeks.length > 0 && !snap.courseWeeks.includes(w);
        const monStr = snap.configured ? computeDateLabel(snap.week1Monday, w, 2) : "";
        const sunStr = snap.configured ? computeDateLabel(snap.week1Monday, w, 8) : "";
        const rangeTxt = monStr && sunStr ? ` (${monStr}–${sunStr})` : "";
        const curTxt = snap.configured && snap.currentWeek === w ? " · Tuần này" : "";
        const breakTxt = isBreakWeek ? " · Nghỉ" : "";
        return `<option value="${w}" ${state.selectedWeek === w ? "selected" : ""}>Tuần ${w}${rangeTxt}${breakTxt}${curTxt}</option>`;
      })
      .join("");

  $("#btnWeekAll").classList.toggle("active", state.selectedWeek === 0);
  const btnWeekCurrent = $("#btnWeekCurrent");
  if (btnWeekCurrent) {
    btnWeekCurrent.classList.toggle(
      "active",
      Boolean(snap.configured && snap.currentWeek && state.selectedWeek === snap.currentWeek)
    );
    if (snap.configured && snap.currentWeek >= snap.minWeek && snap.currentWeek <= snap.maxWeek) {
      btnWeekCurrent.textContent = `Tuần ${snap.currentWeek}`;
    } else {
      btnWeekCurrent.textContent = "Tuần này";
    }
  }

  const visibleCourses = state.selectedWeek
    ? courses.filter((c) => !c.weeks || c.weeks.length === 0 || c.weeks.includes(state.selectedWeek))
    : courses;

  const totalCredits = visibleCourses.reduce((acc, c) => acc + (Number(c.credits) || 0), 0);
  const totalSessions = visibleCourses.reduce((acc, c) => acc + (c.sessions ? c.sessions.length : 0), 0);

  let semBtnLabel = "Đặt ngày giờ học kỳ";
  let semBtnClass = "is-unset";
  if (snap.configured) {
    let statusSuffix = "";
    if (snap.status === "upcoming") statusSuffix = ` · Còn ${snap.daysUntilStart} ngày`;
    else if (snap.status === "active") statusSuffix = ` · Đang ở Tuần ${snap.currentWeek}`;
    else if (snap.status === "break") statusSuffix = ` · Nghỉ giữa kỳ (T${snap.currentWeek})`;
    else if (snap.status === "ended") statusSuffix = " · Đã kết thúc";
    const customTimeTag = snap.usesCustomPeriods ? " · Giờ riêng" : "";
    semBtnLabel = `${snap.startDateDisplay} – ${snap.endDateDisplay}${statusSuffix}${customTimeTag}`;
    semBtnClass = snap.status === "active" ? "is-active" : "";
  }

  const statsParts = [
    `<span class="stat-pill"><strong>${visibleCourses.length}</strong> học phần</span>`,
    `<span class="stat-pill"><strong>${Number(totalCredits.toFixed(1))}</strong> tín chỉ</span>`,
    `<span class="stat-pill"><strong>${totalSessions}</strong> buổi/tuần</span>`,
    `<button type="button" id="semesterDateBtn" class="stat-pill semester-date-pill ${semBtnClass}" title="Cấu hình ngày bắt đầu, tuần mốc và khung giờ riêng cho học kỳ này">&#128197; ${esc(semBtnLabel)}</button>`,
  ];
  if (conflicts.length > 0) {
    statsParts.push(
      `<span id="statConflictPill" class="stat-pill danger">Trùng lịch: <strong>${conflicts.length}</strong></span>`
    );
  }
  $("#ttStatsRow").innerHTML = statsParts.join("");
  $("#semesterDateBtn")?.addEventListener("click", openSemesterTimeModal);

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
    state.ttOverlayCtx = null;
    updateLiveClockUi();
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

  const pmap = snap.pmap;
  const grid = $("#timetableGrid");
  const wrap = $("#timetableWrap");

  const displayWeekForDates =
    state.selectedWeek ||
    (snap.configured && snap.currentWeek >= snap.minWeek && snap.currentWeek <= snap.maxWeek ? snap.currentWeek : 0);
  const hasWeekDates = Boolean(snap.configured && displayWeekForDates > 0);
  const isTodayWeekVisible = !snap.configured || !state.selectedWeek || state.selectedWeek === snap.currentWeek;

  let rowHeight = 62;
  let breakH = 28;
  if (state.timetableFit) {
    breakH = 22;
    rowHeight = computeFitRowHeight(wrap, maxPeriod, hasWeekDates);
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
    const isToday = isTodayWeekVisible && d === todayDayNum;
    const dateStr = hasWeekDates ? computeDateLabel(snap.week1Monday, displayWeekForDates, d) : "";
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
      const p6 = pmap[6] ? pmap[6].start : "12:30";
      const p10 = pmap[10] ? pmap[10].end : "17:20";
      html += `<div class="tt-session-break-row" style="grid-column:1 / -1;grid-row:${curRow}">Nghỉ trưa · Buổi chiều (${esc(p6)} – ${esc(p10)})</div>`;
      curRow++;
    } else if (p === 11) {
      const p11 = pmap[11] ? pmap[11].start : "17:30";
      const pLast = pmap[maxPeriod] ? pmap[maxPeriod].end : "20:20";
      html += `<div class="tt-session-break-row" style="grid-column:1 / -1;grid-row:${curRow}">Nghỉ chiều · Buổi tối (${esc(p11)} – ${esc(pLast)})</div>`;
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
      const isTodayCell = isTodayWeekVisible && d === todayDayNum;
      html += `<div class="tt-cell ${isTodayCell ? "is-today" : ""}" style="grid-column:${dayIdx + 2};grid-row:${curRow}"></div>`;
    });
    curRow++;
  }

  grid.innerHTML = html;

  let todayOverlay = null;
  const nowMin = now.getHours() * 60 + now.getMinutes();

  days.forEach((dayNum, dayIdx) => {
    const overlay = document.createElement("div");
    overlay.className = "tt-day-col-overlay";
    overlay.style.gridColumn = String(dayIdx + 2);
    overlay.style.gridRow = `2 / ${curRow}`;

    const dayEvents = [];
    visibleCourses.forEach((course) => {
      (course.sessions || []).forEach((s) => {
        if (s.day === dayNum) dayEvents.push({ course, session: s });
      });
    });
    dayEvents.sort((a, b) => a.session.start_period - b.session.start_period);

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

      const sMin = startSlot ? parseTimeToMinutes(startSlot.start) : null;
      const eMin = endSlot ? parseTimeToMinutes(endSlot.end) : null;
      const isCourseWeekValid =
        snap.canEvaluateToday &&
        (!snap.configured ||
          !ev.course.weeks ||
          ev.course.weeks.length === 0 ||
          (snap.currentWeek !== null && ev.course.weeks.includes(snap.currentWeek)));
      const isNowActive =
        isTodayWeekVisible &&
        dayNum === todayDayNum &&
        isCourseWeekValid &&
        sMin !== null &&
        eMin !== null &&
        nowMin >= sMin &&
        nowMin <= eMin;

      const pastel = getPastelTheme(ev.course.color || PALETTE[0], isDark);
      const isConflict = conflictIds.has(ev.course.id);

      const card = document.createElement("div");
      card.className = `tt-course-card${isConflict ? " has-conflict" : ""}${isNowActive ? " is-now-active" : ""}`;
      card.dataset.courseId = ev.course.id;
      card.dataset.day = String(dayNum);
      card.dataset.sp = String(ev.session.start_period);
      card.dataset.ep = String(ev.session.end_period);
      card.dataset.weekValid = isCourseWeekValid ? "1" : "0";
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
          ${isNowActive ? '<span class="tt-live-tag">Đang học</span>' : ""}
          ${isConflict ? '<span class="tt-conflict-dot" title="Trùng lịch">!</span>' : ""}
        </div>
        <div class="tt-card-title">${esc(ev.course.name)}</div>
        ${heightPx >= 88 && ev.course.lecturer ? `<div class="tt-card-sub" style="color:${pastel.meta}">${esc(ev.course.lecturer)}</div>` : ""}
        ${heightPx >= 112 && ev.course.weeks_raw ? `<div class="tt-card-sub" style="color:${pastel.meta}">Tuần: ${esc(ev.course.weeks_raw)}</div>` : ""}
      `;
      card.title = `${ev.course.code} — ${ev.course.name}\n${periodLabel} (${timeRange})\nPhòng: ${ev.session.room || "-"}\nGV: ${ev.course.lecturer || "-"}\nTuần: ${ev.course.weeks_raw || "-"}`;
      card.addEventListener("click", () => ctxRef?.openCourseModal(ev.course.id));
      overlay.appendChild(card);
    });

    if (snap.canEvaluateToday && isTodayWeekVisible && dayNum === todayDayNum) {
      todayOverlay = overlay;
      const line = document.createElement("div");
      line.id = "ttNowLine";
      line.className = "tt-now-line hidden";
      line.innerHTML = '<span class="tt-now-tag"></span>';
      overlay.appendChild(line);
    }

    grid.appendChild(overlay);
  });

  state.ttOverlayCtx = {
    maxPeriod,
    rowHeight,
    breakH,
    pmap,
    todayDayNum,
    isTodayShown: Boolean(snap.canEvaluateToday && isTodayWeekVisible),
    todayOverlay,
  };
  state.lastOverlayMinute = nowMin;
  updateLiveTimeOverlay(now);
  updateLiveClockUi();
}

export function initTimetable(ctx) {
  ctxRef = ctx;

  $("#btnQuickCapture").addEventListener("click", () => ctx.switchView("capture"));
  $("#btnQuickExcel").addEventListener("click", () => ctx.switchView("excel"));
  $("#btnEmptyGoCapture").addEventListener("click", () => ctx.switchView("capture"));
  $("#btnEmptyGoExcel").addEventListener("click", () => ctx.switchView("excel"));
  $("#btnEmptyAddManual").addEventListener("click", () => ctx.openCourseModal(null));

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

  // Week controls
  $("#btnWeekAll").addEventListener("click", () => {
    state.selectedWeek = 0;
    renderTimetable();
  });
  $("#btnWeekCurrent")?.addEventListener("click", () => {
    if (!state.app) return;
    const snap = computeSemesterSnapshot(state.app.active_profile);
    if (!snap.configured) {
      openSemesterTimeModal();
      showToast("Hãy đặt mốc ngày học kỳ để xác định tuần hiện tại.", "info");
      return;
    }
    if (snap.status === "upcoming") {
      state.selectedWeek = snap.minWeek;
      renderTimetable();
      showToast(`Học kỳ chưa bắt đầu (còn ${snap.daysUntilStart} ngày — bắt đầu Tuần ${snap.minWeek}).`, "info");
      return;
    }
    if (snap.status === "ended") {
      state.selectedWeek = snap.maxWeek;
      renderTimetable();
      showToast(`Học kỳ đã kết thúc (${snap.endDateDisplay}).`, "info");
      return;
    }
    state.selectedWeek = snap.currentWeek;
    renderTimetable();
  });
  $("#weekSelect").addEventListener("change", (e) => {
    state.selectedWeek = Number(e.target.value || 0);
    renderTimetable();
  });
  $("#btnWeekPrev").addEventListener("click", () => {
    const snap = computeSemesterSnapshot(state.app.active_profile);
    const weeks = getAvailableWeeks(state.app.active_profile.courses || []);
    if (
      snap.configured &&
      snap.currentWeek >= snap.minWeek &&
      snap.currentWeek <= snap.maxWeek &&
      !weeks.includes(snap.currentWeek)
    ) {
      weeks.push(snap.currentWeek);
      weeks.sort((a, b) => a - b);
    }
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
    const snap = computeSemesterSnapshot(state.app.active_profile);
    const weeks = getAvailableWeeks(state.app.active_profile.courses || []);
    if (
      snap.configured &&
      snap.currentWeek >= snap.minWeek &&
      snap.currentWeek <= snap.maxWeek &&
      !weeks.includes(snap.currentWeek)
    ) {
      weeks.push(snap.currentWeek);
      weeks.sort((a, b) => a - b);
    }
    if (!weeks.length) return;
    if (state.selectedWeek === 0) {
      state.selectedWeek = weeks[0];
    } else {
      const idx = weeks.indexOf(state.selectedWeek);
      if (idx >= 0 && idx < weeks.length - 1) state.selectedWeek = weeks[idx + 1];
    }
    renderTimetable();
  });

  // Semester Date/Time Modal
  $("#btnCloseSemesterTimeModal").addEventListener("click", () => $("#semesterTimeModal").classList.add("hidden"));
  $("#btnCancelSemesterTimeModal").addEventListener("click", () => $("#semesterTimeModal").classList.add("hidden"));
  $("#semesterTimeModal").addEventListener("click", (e) => {
    if (e.target === $("#semesterTimeModal")) $("#semesterTimeModal").classList.add("hidden");
  });
  const syncSemModalFromAnchor = () => {
    const w = Math.max(1, Number($("#semModalAnchorWeek").value) || 1);
    const ad = $("#semModalAnchorDate").value;
    $("#semModalWeek1Monday").value = ad ? computeWeek1MondayIso(ad, w) : "";
    updateSemModalPreview();
  };
  $("#semModalAnchorWeek").addEventListener("input", syncSemModalFromAnchor);
  $("#semModalAnchorDate").addEventListener("change", syncSemModalFromAnchor);
  $("#semModalWeek1Monday").addEventListener("change", () => {
    const w = Math.max(1, Number($("#semModalAnchorWeek").value) || 1);
    const w1 = $("#semModalWeek1Monday").value;
    $("#semModalAnchorDate").value = w1 ? computeAnchorMondayIso(w1, w) : "";
    updateSemModalPreview();
  });
  $("#btnSemModalTodayIsWeek").addEventListener("click", () => {
    $("#semModalAnchorDate").value = toIsoDate(new Date());
    syncSemModalFromAnchor();
  });
  $("#btnSemModalClearDate").addEventListener("click", () => {
    $("#semModalAnchorDate").value = "";
    $("#semModalWeek1Monday").value = "";
    updateSemModalPreview();
  });
  $("#btnSemModalOpenPeriods").addEventListener("click", async () => {
    $("#semesterTimeModal").classList.add("hidden");
    state.periodScope = "profile";
    await ctx.switchView("settings");
    const settingsMod = await ctx.ensureViewModule("settings");
    settingsMod?.render(true);
    $("#periodSettingsCard")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("#btnSaveSemesterTimeModal").addEventListener("click", async () => {
    try {
      const profile = state.app.active_profile;
      const anchorWeek = Math.max(1, Number($("#semModalAnchorWeek").value) || 1);
      const anchorDate = $("#semModalAnchorDate").value;
      const w1Raw = $("#semModalWeek1Monday").value;
      const resolvedW1 = anchorDate ? computeWeek1MondayIso(anchorDate, anchorWeek) : normalizeToMondayIso(w1Raw);
      state.app = await api().update_profile_meta(profile.id, profile.name, resolvedW1, {
        anchor_week: anchorWeek,
      });
      $("#semesterTimeModal").classList.add("hidden");
      ctx.renderAll();
      showToast(resolvedW1 ? "Đã lưu ngày giờ học kỳ!" : "Đã xóa mốc ngày của học kỳ.", "success");
    } catch (err) {
      showToast(`Lỗi lưu ngày giờ học kỳ: ${(err && err.message) || err}`, "error");
    }
  });

  // Auto fit ResizeObserver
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
      const snap = computeSemesterSnapshot(state.app.active_profile);
      const hasDates = Boolean(snap.configured && (state.selectedWeek || snap.currentWeek));
      const nextH = computeFitRowHeight(wrap, maxPeriod, hasDates);
      if (nextH !== state.lastFitRowHeight) renderTimetable();
    }, 80);
  };
  window.addEventListener("resize", scheduleFitRerender);
  if (typeof ResizeObserver !== "undefined" && $("#timetableWrap")) {
    new ResizeObserver(scheduleFitRerender).observe($("#timetableWrap"));
  }

  // Lazy PNG export + ICS/CSV exports
  $("#btnExportPng").addEventListener("click", async () => {
    try {
      const mod = await import("./export_png.js?v=3");
      await mod.exportTimetablePng();
    } catch (err) {
      showToast(`Lỗi xuất ảnh PNG: ${(err && err.message) || err}`, "error");
    }
  });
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
}
