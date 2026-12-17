import { state, $, $$, api, showToast, esc } from "./core.js?v=3";
import {
  toIsoDate,
  normalizeToMondayIso,
  computeWeek1MondayIso,
  computeAnchorMondayIso,
  computeSemesterSnapshot,
  buildSemesterPreviewHtml,
} from "./semester_time.js?v=3";
import { renderTimetable } from "./timetable.js?v=3";

let initialized = false;

export function renderPeriodSlotsGrid() {
  if (!state.app) return;
  const settings = state.app.settings;
  const profile = state.app.active_profile;
  const hasCustom = Array.isArray(profile.period_times) && profile.period_times.length > 0;
  const scopeSel = $("#periodScopeSelect");
  if (scopeSel) scopeSel.value = state.periodScope;

  const badge = $("#periodScopeBadge");
  if (badge) {
    badge.textContent = hasCustom ? "Học kỳ có giờ riêng" : "Đang dùng giờ chung";
  }

  const resetBtn = $("#btnResetPeriods");
  if (resetBtn) {
    resetBtn.textContent =
      state.periodScope === "profile" ? "Dùng lại giờ chung" : "Khôi phục giờ chuẩn";
  }

  const slots =
    state.periodScope === "profile" && hasCustom
      ? profile.period_times
      : settings.period_times || [];
  const grid = $("#periodSlotsGrid");
  grid.innerHTML = slots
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

function updateSettingsSemesterPreview() {
  const prevEl = $("#setSemesterPreview");
  if (!prevEl || !state.app) return;
  const anchorWeek = Math.max(1, Number($("#setAnchorWeek")?.value) || 1);
  const w1 = $("#setWeek1Monday")?.value || "";
  const courses = state.app.active_profile?.courses || [];
  prevEl.innerHTML = buildSemesterPreviewHtml(w1, anchorWeek, courses);
}

export function renderSettings(keepPeriodScope = false) {
  if (!state.app) return;
  const settings = state.app.settings;
  const profile = state.app.active_profile;
  const snap = computeSemesterSnapshot(profile);

  $("#chkShowSunday").checked = Boolean(settings.show_sunday);
  const chkFit = $("#chkFitTimetable");
  if (chkFit) chkFit.checked = Boolean(state.timetableFit);
  const chkNotify = $("#chkNotifyEnabled");
  if (chkNotify) chkNotify.checked = settings.notify_enabled !== false;
  const selLead = $("#selNotifyLead");
  if (selLead) {
    const leadVal = String(settings.notify_lead_minutes || 15);
    selLead.value = ["5", "10", "15", "30"].includes(leadVal) ? leadVal : "15";
    selLead.disabled = settings.notify_enabled === false;
  }
  $("#setProfileName").value = profile.name || "";

  const anchorWeek = snap.anchorWeek || 1;
  const w1 = snap.week1Monday || "";
  const anchorMon = w1 ? computeAnchorMondayIso(w1, anchorWeek) : "";
  if ($("#setAnchorWeek")) $("#setAnchorWeek").value = String(anchorWeek);
  if ($("#setAnchorDate")) $("#setAnchorDate").value = anchorMon;
  $("#setWeek1Monday").value = w1;
  updateSettingsSemesterPreview();

  if (!keepPeriodScope) {
    state.periodScope = snap.usesCustomPeriods ? "profile" : "global";
  }
  renderPeriodSlotsGrid();
}

export function initSettings(ctx) {
  if (initialized) {
    renderSettings(false);
    return { render: renderSettings, renderPeriodSlotsGrid };
  }
  initialized = true;

  $$(".scale-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const val = Number(btn.dataset.scale || 1);
      const applied = ctx.applyScale(val);
      requestAnimationFrame(() => renderTimetable());
      try {
        state.app = await api().update_settings({ ui_scale: applied });
      } catch (err) {
        showToast(`Lỗi lưu tỷ lệ: ${(err && err.message) || err}`, "error");
      }
    });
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

  $("#chkNotifyEnabled")?.addEventListener("change", async (e) => {
    const enabled = Boolean(e.target.checked);
    const selLead = $("#selNotifyLead");
    if (selLead) selLead.disabled = !enabled;
    try {
      state.app = await api().update_settings({ notify_enabled: enabled });
      showToast(enabled ? "Đã bật thông báo nhắc lịch học." : "Đã tắt thông báo nhắc lịch học.", "info");
    } catch (err) {
      showToast(`Lỗi cập nhật thông báo: ${(err && err.message) || err}`, "error");
    }
  });

  $("#selNotifyLead")?.addEventListener("change", async (e) => {
    try {
      state.app = await api().update_settings({ notify_lead_minutes: Number(e.target.value || 15) });
      showToast(`Sẽ nhắc trước ${e.target.value} phút khi có lịch học.`, "success");
    } catch (err) {
      showToast(`Lỗi cập nhật thời gian nhắc: ${(err && err.message) || err}`, "error");
    }
  });

  $("#btnTestNotify")?.addEventListener("click", async () => {
    try {
      const res = await api().test_notify();
      const sent = res?.sent !== false && Boolean(res?.ok);
      const text = res?.message || (sent ? "Đã gửi thông báo Windows!" : "Không gửi được thông báo Windows.");
      showToast(text, sent ? "success" : "warning");
    } catch (err) {
      showToast(`Lỗi thử thông báo: ${(err && err.message) || err}`, "error");
    }
  });

  const syncSettingsAnchorToW1 = () => {
    const w = Math.max(1, Number($("#setAnchorWeek")?.value) || 1);
    const ad = $("#setAnchorDate")?.value || "";
    $("#setWeek1Monday").value = ad ? computeWeek1MondayIso(ad, w) : "";
    updateSettingsSemesterPreview();
  };
  $("#setAnchorWeek")?.addEventListener("input", syncSettingsAnchorToW1);
  $("#setAnchorDate")?.addEventListener("change", syncSettingsAnchorToW1);
  $("#setWeek1Monday").addEventListener("change", () => {
    const w = Math.max(1, Number($("#setAnchorWeek")?.value) || 1);
    const w1 = $("#setWeek1Monday").value;
    if ($("#setAnchorDate")) $("#setAnchorDate").value = w1 ? computeAnchorMondayIso(w1, w) : "";
    updateSettingsSemesterPreview();
  });
  $("#btnSetAnchorToday")?.addEventListener("click", () => {
    if ($("#setAnchorDate")) $("#setAnchorDate").value = toIsoDate(new Date());
    syncSettingsAnchorToW1();
  });

  $("#btnSaveProfileMeta").addEventListener("click", async () => {
    try {
      const name = $("#setProfileName").value.trim();
      const anchorWeek = Math.max(1, Number($("#setAnchorWeek")?.value) || 1);
      const anchorDate = $("#setAnchorDate")?.value || "";
      const w1Raw = $("#setWeek1Monday").value;
      const resolvedW1 = anchorDate
        ? computeWeek1MondayIso(anchorDate, anchorWeek)
        : normalizeToMondayIso(w1Raw);
      state.app = await api().update_profile_meta(state.app.active_profile.id, name, resolvedW1, {
        anchor_week: anchorWeek,
      });
      ctx.renderAll();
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
      ctx.renderAll();
      showToast("Đã xóa hồ sơ.");
    } catch (err) {
      showToast(`Lỗi xóa hồ sơ: ${(err && err.message) || err}`, "error");
    }
  });

  $("#periodScopeSelect")?.addEventListener("change", (e) => {
    state.periodScope = e.target.value === "profile" ? "profile" : "global";
    renderPeriodSlotsGrid();
  });

  $("#btnResetPeriods").addEventListener("click", async () => {
    try {
      if (state.periodScope === "profile") {
        const p = state.app.active_profile;
        state.app = await api().update_profile_meta(p.id, p.name, p.week1_monday, {
          anchor_week: p.anchor_week || 1,
          period_times: [],
        });
        state.periodScope = "global";
        ctx.renderAll();
        showToast("Đã chuyển học kỳ về dùng khung giờ chung!", "success");
      } else {
        state.app = await api().reset_period_times();
        ctx.renderAll();
        showToast("Đã khôi phục giờ chuẩn Bách khoa ĐN!", "success");
      }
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
      if (state.periodScope === "profile") {
        const p = state.app.active_profile;
        state.app = await api().update_profile_meta(p.id, p.name, p.week1_monday, {
          anchor_week: p.anchor_week || 1,
          period_times: slots,
        });
        ctx.renderAll();
        showToast(`Đã lưu khung giờ riêng cho "${p.name}"!`, "success");
      } else {
        state.app = await api().update_settings({ period_times: slots });
        ctx.renderAll();
        showToast("Đã lưu khung giờ tiết học chung!", "success");
      }
    } catch (err) {
      showToast(`Lỗi lưu khung giờ: ${(err && err.message) || err}`, "error");
    }
  });

  renderSettings(false);
  return { render: renderSettings, renderPeriodSlotsGrid };
}
