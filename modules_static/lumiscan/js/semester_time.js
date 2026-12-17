/** Pure date/time helpers, anchor calculations, and live semester snapshots for LumiScan. */

import { DAY_NAMES, esc, state } from "./core.js?v=3";

export function parseTimeToMinutes(hhmm) {
  const m = String(hhmm || "").match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return null;
  return Number(m[1]) * 60 + Number(m[2]);
}

export function parseIsoDate(str) {
  const m = String(str || "").trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!m) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]) - 1;
  const da = Number(m[3]);
  const d = new Date(y, mo, da);
  if (d.getFullYear() !== y || d.getMonth() !== mo || d.getDate() !== da) return null;
  return d;
}

export function toIsoDate(d) {
  if (!(d instanceof Date) || Number.isNaN(d.getTime())) return "";
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

export function formatDateDMY(d) {
  if (!(d instanceof Date) || Number.isNaN(d.getTime())) return "";
  return `${String(d.getDate()).padStart(2, "0")}/${String(d.getMonth() + 1).padStart(2, "0")}/${d.getFullYear()}`;
}

export function formatDateDM(d) {
  if (!(d instanceof Date) || Number.isNaN(d.getTime())) return "";
  return `${String(d.getDate()).padStart(2, "0")}/${String(d.getMonth() + 1).padStart(2, "0")}`;
}

export function normalizeToMondayIso(dateStr) {
  const d = parseIsoDate(dateStr);
  if (!d) return "";
  const offset = (d.getDay() + 6) % 7;
  d.setDate(d.getDate() - offset);
  return toIsoDate(d);
}

export function computeWeek1MondayIso(anchorDateStr, anchorWeek = 1) {
  const mon = parseIsoDate(normalizeToMondayIso(anchorDateStr));
  if (!mon) return "";
  const w = Math.max(1, Number(anchorWeek) || 1);
  mon.setDate(mon.getDate() - (w - 1) * 7);
  return toIsoDate(mon);
}

export function computeAnchorMondayIso(week1Monday, anchorWeek = 1) {
  const w1 = parseIsoDate(normalizeToMondayIso(week1Monday));
  if (!w1) return "";
  const w = Math.max(1, Number(anchorWeek) || 1);
  w1.setDate(w1.getDate() + (w - 1) * 7);
  return toIsoDate(w1);
}

export function getTodayDayNum(now = new Date()) {
  const d = now.getDay();
  return d === 0 ? 8 : d + 1;
}

export function formatLiveNowBadge(now = new Date()) {
  const dayNum = getTodayDayNum(now);
  const hh = String(now.getHours()).padStart(2, "0");
  const mm = String(now.getMinutes()).padStart(2, "0");
  const ss = String(now.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss} · ${DAY_NAMES[dayNum] || ""}, ${formatDateDMY(now)}`;
}

export function getEffectivePeriodSlots(profile = null) {
  const prof = profile || (state.app && state.app.active_profile);
  if (prof && Array.isArray(prof.period_times) && prof.period_times.length > 0) {
    return prof.period_times;
  }
  return (state.app && state.app.settings && state.app.settings.period_times) || [];
}

export function buildPeriodMap(slots) {
  const map = {};
  (slots || []).forEach((s) => {
    map[Number(s.period)] = { start: s.start, end: s.end };
  });
  return map;
}

export function getPeriodMap() {
  return buildPeriodMap(getEffectivePeriodSlots());
}

export function getAvailableWeeks(courses) {
  const set = new Set();
  courses.forEach((c) => {
    (c.weeks || []).forEach((w) => set.add(Number(w)));
  });
  if (set.size === 0) {
    for (let w = 1; w <= 16; w++) set.add(w);
  }
  return Array.from(set).sort((a, b) => a - b);
}

export function computeDateForWeekDay(week1Monday, weekNum, dayNum) {
  const base = parseIsoDate(normalizeToMondayIso(week1Monday));
  if (!base || !weekNum) return null;
  const d = new Date(base.getTime());
  d.setDate(d.getDate() + (weekNum - 1) * 7 + (dayNum - 2));
  return d;
}

export function computeDateLabel(week1Monday, weekNum, dayNum) {
  return formatDateDM(computeDateForWeekDay(week1Monday, weekNum, dayNum));
}

export function computeSemesterSnapshot(profile, now = new Date()) {
  const courses = (profile && profile.courses) || [];
  const courseWeeksSet = new Set();
  courses.forEach((c) => {
    (c.weeks || []).forEach((w) => {
      const n = Number(w);
      if (n >= 1) courseWeeksSet.add(n);
    });
  });
  const courseWeeks = Array.from(courseWeeksSet).sort((a, b) => a - b);
  const minWeek = courseWeeks.length ? courseWeeks[0] : 1;
  const maxWeek = courseWeeks.length ? courseWeeks[courseWeeks.length - 1] : 16;
  const anchorWeek = Math.max(1, Number((profile && profile.anchor_week) || minWeek || 1));
  const week1Monday = normalizeToMondayIso((profile && profile.week1_monday) || "");
  const configured = Boolean(week1Monday);

  const todayMid = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const todayDayNum = getTodayDayNum(now);
  const nowMin = now.getHours() * 60 + now.getMinutes();

  let startDate = null;
  let endDate = null;
  let currentWeek = null;
  let status = "unconfigured";
  let daysUntilStart = null;
  let daysSinceEnd = null;

  if (configured) {
    const w1 = parseIsoDate(week1Monday);
    startDate = new Date(w1.getTime());
    startDate.setDate(startDate.getDate() + (minWeek - 1) * 7);
    endDate = new Date(w1.getTime());
    endDate.setDate(endDate.getDate() + (maxWeek - 1) * 7 + 6);
    const diffDays = Math.floor((todayMid.getTime() - w1.getTime()) / 86400000);
    currentWeek = Math.floor(diffDays / 7) + 1;
    if (todayMid < startDate) {
      status = "upcoming";
      daysUntilStart = Math.round((startDate.getTime() - todayMid.getTime()) / 86400000);
    } else if (todayMid > endDate) {
      status = "ended";
      daysSinceEnd = Math.round((todayMid.getTime() - endDate.getTime()) / 86400000);
    } else if (courseWeeks.length > 0 && !courseWeeks.includes(currentWeek)) {
      status = "break";
    } else {
      status = "active";
    }
  }

  const effSlots = getEffectivePeriodSlots(profile);
  const pmap = buildPeriodMap(effSlots);
  let currentPeriod = null;
  Object.keys(pmap)
    .map(Number)
    .sort((a, b) => a - b)
    .forEach((p) => {
      if (currentPeriod !== null) return;
      const sMin = parseTimeToMinutes(pmap[p].start);
      const eMin = parseTimeToMinutes(pmap[p].end);
      if (sMin !== null && eMin !== null && nowMin >= sMin && nowMin <= eMin) {
        currentPeriod = p;
      }
    });

  let activeSession = null;
  let nextSession = null;
  const canEvaluateToday = configured ? status === "active" : courseWeeks.length === 0;
  if (canEvaluateToday) {
    const applicable = courses.filter(
      (c) => !configured || !c.weeks || c.weeks.length === 0 || (currentWeek !== null && c.weeks.includes(currentWeek))
    );
    const todaySessions = [];
    applicable.forEach((c) => {
      (c.sessions || []).forEach((s) => {
        if (Number(s.day) !== todayDayNum) return;
        const stSlot = pmap[Number(s.start_period)];
        const enSlot = pmap[Number(s.end_period)];
        if (!stSlot || !enSlot) return;
        const sMin = parseTimeToMinutes(stSlot.start);
        const eMin = parseTimeToMinutes(enSlot.end);
        if (sMin === null || eMin === null) return;
        todaySessions.push({
          course: c,
          session: s,
          sMin,
          eMin,
          startTime: stSlot.start,
          endTime: enSlot.end,
        });
      });
    });
    todaySessions.sort((a, b) => a.sMin - b.sMin || a.eMin - b.eMin);
    for (const item of todaySessions) {
      if (item.sMin <= nowMin && nowMin <= item.eMin && !activeSession) {
        activeSession = {
          courseId: item.course.id,
          courseName: item.course.name,
          room: item.session.room || "",
          startPeriod: item.session.start_period,
          endPeriod: item.session.end_period,
          startTime: item.startTime,
          endTime: item.endTime,
          minutesLeft: item.eMin - nowMin,
        };
      } else if (item.sMin > nowMin && !nextSession) {
        nextSession = {
          courseId: item.course.id,
          courseName: item.course.name,
          room: item.session.room || "",
          startPeriod: item.session.start_period,
          endPeriod: item.session.end_period,
          startTime: item.startTime,
          endTime: item.endTime,
          minutesUntil: item.sMin - nowMin,
        };
      }
    }
  }

  return {
    configured,
    week1Monday,
    anchorWeek,
    courseWeeks,
    minWeek,
    maxWeek,
    startDate,
    endDate,
    startDateDisplay: formatDateDMY(startDate),
    endDateDisplay: formatDateDMY(endDate),
    currentWeek,
    status,
    daysUntilStart,
    daysSinceEnd,
    currentPeriod,
    canEvaluateToday,
    activeSession,
    nextSession,
    usesCustomPeriods: Boolean(profile && Array.isArray(profile.period_times) && profile.period_times.length > 0),
    pmap,
  };
}

export function buildSemesterPreviewHtml(week1Monday, anchorWeek, courses) {
  const w1 = normalizeToMondayIso(week1Monday);
  const weeks = getAvailableWeeks(courses || []);
  const minW = weeks[0] || 1;
  const maxW = weeks[weeks.length - 1] || 16;
  if (!w1) {
    return `Chưa đặt mốc ngày cho học kỳ (dải tuần học: <strong>Tuần ${minW} – ${maxW}</strong>). Chọn ngày ở Tuần ${anchorWeek || minW} hoặc bấm <strong>Hôm nay = Tuần</strong> để tự tính.`;
  }
  const fakeProfile = {
    week1_monday: w1,
    anchor_week: anchorWeek || minW,
    courses: courses || [],
  };
  const snap = computeSemesterSnapshot(fakeProfile);
  const statusMap = {
    upcoming: `Chưa bắt đầu (còn <strong>${snap.daysUntilStart}</strong> ngày)`,
    active: `Đang học · <strong>Tuần ${snap.currentWeek}</strong>`,
    break: `Nghỉ giữa kỳ · lịch đang ở <strong>Tuần ${snap.currentWeek}</strong>`,
    ended: `Đã kết thúc (${snap.daysSinceEnd} ngày trước)`,
  };
  return `
    <div>Học kỳ: <strong>${esc(snap.startDateDisplay)}</strong> &rarr; <strong>${esc(snap.endDateDisplay)}</strong> (Tuần ${snap.minWeek} – ${snap.maxWeek})</div>
    <div>Trạng thái hiện tại: ${statusMap[snap.status] || ""}</div>
  `;
}

/** Parse Vietnamese `dd/mm/yyyy` (or `d/m/yyyy` / `dd-mm-yyyy`) into ISO `YYYY-MM-DD`, validating calendar date. */
export function parseDmyToIso(str) {
  const s = String(str || "").trim();
  if (!s) return "";
  const iso = parseIsoDate(s);
  if (iso) return toIsoDate(iso);
  const m = s.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})$/);
  if (!m) return null;
  const da = Number(m[1]);
  const mo = Number(m[2]) - 1;
  const y = Number(m[3]);
  if (y < 1900 || y > 2199) return null;
  const d = new Date(y, mo, da);
  if (d.getFullYear() !== y || d.getMonth() !== mo || d.getDate() !== da) return null;
  return toIsoDate(d);
}

/**
 * Upgrade every native `<input type="date">` inside `root` into a Vietnamese `dd/mm/yyyy`
 * text input paired with a calendar icon button (native `showPicker()` popup).
 * Preserves the original element's `#id`, ISO `.value` contract, and `"change"` events transparently.
 */
export function enhanceVietnameseDateInputs(root = document) {
  const valDesc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
  const getRaw = (el) => (valDesc && valDesc.get ? valDesc.get.call(el) : el.value);
  const setRaw = (el, v) => {
    if (valDesc && valDesc.set) valDesc.set.call(el, v);
    else el.value = v;
  };
  const isoToDmy = (iso) => {
    const d = parseIsoDate(iso);
    return d ? formatDateDMY(d) : "";
  };

  root.querySelectorAll('input[type="date"]').forEach((native) => {
    if (native.dataset.vnDateEnhanced === "1") return;
    native.dataset.vnDateEnhanced = "1";

    const wrap = document.createElement("div");
    wrap.className = "vn-date-wrap";
    native.parentNode.insertBefore(wrap, native);
    wrap.appendChild(native);

    native.classList.add("vn-date-native");
    native.tabIndex = -1;
    native.setAttribute("aria-hidden", "true");

    const display = document.createElement("input");
    display.type = "text";
    display.className = "text-input vn-date-display";
    display.placeholder = "dd/mm/yyyy";
    display.inputMode = "numeric";
    display.maxLength = 10;
    display.autocomplete = "off";
    display.spellcheck = false;
    display.dataset.vnDateFor = native.id || "";
    display.value = isoToDmy(getRaw(native));

    const calBtn = document.createElement("button");
    calBtn.type = "button";
    calBtn.className = "vn-date-btn";
    calBtn.title = "Chọn ngày từ lịch";
    calBtn.setAttribute("aria-label", "Chọn ngày từ lịch");
    calBtn.innerHTML =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="3"/><path d="M16 2v4M8 2v4M3 10h18"/></svg>';

    wrap.appendChild(display);
    wrap.appendChild(calBtn);

    // Sync any programmatic `el.value = "YYYY-MM-DD"` straight into the visible `dd/mm/yyyy` input
    if (valDesc && valDesc.get && valDesc.set) {
      Object.defineProperty(native, "value", {
        configurable: true,
        get() {
          return valDesc.get.call(this);
        },
        set(v) {
          const next = v == null ? "" : String(v);
          valDesc.set.call(this, next);
          display.value = isoToDmy(next);
          display.classList.remove("vn-date-invalid");
        },
      });
    }

    // Redirect <label for="..."> clicks to the visible dd/mm/yyyy input
    if (native.id) {
      root.querySelectorAll(`label[for="${native.id}"]`).forEach((lbl) => {
        lbl.addEventListener("click", (ev) => {
          ev.preventDefault();
          display.focus();
          display.select();
        });
      });
    }

    // Calendar button opens the native date picker popup
    calBtn.addEventListener("click", () => {
      if (typeof native.showPicker === "function") {
        try {
          native.showPicker();
          return;
        } catch (_e) {}
      }
      native.focus();
      native.click();
    });

    // When user chooses a date from the native calendar popup, mirror to dd/mm/yyyy
    native.addEventListener("change", () => {
      display.value = isoToDmy(getRaw(native));
      display.classList.remove("vn-date-invalid");
    });

    const commitDisplay = (revertOnInvalid = false) => {
      const txt = display.value.trim();
      if (!txt) {
        display.classList.remove("vn-date-invalid");
        if (getRaw(native) !== "") {
          setRaw(native, "");
          native.dispatchEvent(new Event("change", { bubbles: true }));
        }
        return;
      }
      const iso = parseDmyToIso(txt);
      if (iso) {
        display.classList.remove("vn-date-invalid");
        display.value = isoToDmy(iso);
        if (getRaw(native) !== iso) {
          setRaw(native, iso);
          native.dispatchEvent(new Event("change", { bubbles: true }));
        }
      } else if (revertOnInvalid) {
        display.classList.remove("vn-date-invalid");
        display.value = isoToDmy(getRaw(native));
      } else {
        display.classList.add("vn-date-invalid");
      }
    };

    // Auto-insert `/` while typing digits (`04012027` -> `04/01/2027`)
    display.addEventListener("input", () => {
      const digits = display.value.replace(/\D/g, "").slice(0, 8);
      let fmt = digits;
      if (digits.length > 4) {
        fmt = `${digits.slice(0, 2)}/${digits.slice(2, 4)}/${digits.slice(4)}`;
      } else if (digits.length > 2) {
        fmt = `${digits.slice(0, 2)}/${digits.slice(2)}`;
      }
      if (display.value !== fmt) display.value = fmt;
      if (digits.length === 8) {
        commitDisplay(false);
      } else if (digits.length === 0) {
        commitDisplay(false);
      } else {
        display.classList.remove("vn-date-invalid");
      }
    });

    display.addEventListener("blur", () => commitDisplay(true));
    display.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        commitDisplay(true);
      }
    });
  });
}
