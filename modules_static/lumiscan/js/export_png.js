/** Lazy-loaded high-DPI PNG timetable renderer for LumiScan. */

import { DAY_NAMES, PALETTE, api, getPastelTheme, showToast, state } from "./core.js?v=3";
import { computeDateLabel, getPeriodMap } from "./semester_time.js?v=4";

export async function exportTimetablePng() {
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
  courses.forEach((c) =>
    (c.sessions || []).forEach((s) => {
      if (s.end_period > maxPeriod) maxPeriod = Math.min(13, s.end_period);
    })
  );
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

  ctx.fillStyle = "#FAF6F0";
  ctx.fillRect(0, 0, totalW, totalH);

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

  ctx.fillStyle = "#FFFDFA";
  ctx.fillRect(gx, gy, gw, gh);
  ctx.strokeStyle = "#DCCEB9";
  ctx.lineWidth = 1;
  ctx.strokeRect(gx, gy, gw, gh);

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

  for (let p = 1; p <= maxPeriod; p++) {
    const ry = gy + headH + (p - 1) * rowH;
    ctx.strokeStyle = p === 6 || p === 11 ? "#CBBBA3" : "#EDE3D5";
    ctx.lineWidth = p === 6 || p === 11 ? 1.5 : 1;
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
