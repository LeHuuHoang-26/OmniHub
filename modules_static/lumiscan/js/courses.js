/** Lazy-loaded Courses table & Course Edit/Add modal module for LumiScan. */

import {
  $,
  DAY_NAMES,
  PALETTE,
  api,
  esc,
  formatCredits,
  formatSessionsHtml,
  showToast,
  state,
} from "./core.js?v=3";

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

export function openCourseModal(courseId = null) {
  const courses = state.app.active_profile.courses || [];
  const existing = courseId ? courses.find((c) => c.id === courseId) : null;

  state.editingCourseId = existing ? existing.id : null;
  $("#courseModalTitle").textContent = existing ? "Chỉnh sửa học phần" : "Thêm học phần mới";
  $("#editCode").value = existing ? existing.code || "" : "";
  $("#editName").value = existing ? existing.name || "" : "";
  $("#editCredits").value = existing && existing.credits != null ? existing.credits : "";
  $("#editLecturer").value = existing ? existing.lecturer || "" : "";
  $("#editWeeks").value = existing ? existing.weeks_raw || "" : "1-16";

  state.editingSessions =
    existing && existing.sessions && existing.sessions.length
      ? JSON.parse(JSON.stringify(existing.sessions))
      : [{ day: 2, start_period: 1, end_period: 2, room: "" }];
  state.editingColor = (existing && existing.color) || PALETTE[Math.floor(Math.random() * PALETTE.length)];

  $("#btnModalDeleteCourse").classList.toggle("hidden", !existing);
  renderModalSessions();
  renderColorSwatches();
  $("#courseModal").classList.remove("hidden");
}

export function initCourses(ctx) {
  const render = () => {
    const tbody = $("#coursesTableBody");
    const q = ($("#courseSearchInput").value || "").trim().toLowerCase();
    const courses = (state.app && state.app.active_profile && state.app.active_profile.courses) || [];
    const filtered = q
      ? courses.filter((c) => `${c.code} ${c.name} ${c.lecturer} ${c.schedule_raw}`.toLowerCase().includes(q))
      : courses;

    const sumBadge = $("#coursesSummaryBadge");
    if (sumBadge) {
      const totalCred = filtered.reduce((acc, c) => acc + (Number(c.credits) || 0), 0);
      sumBadge.textContent = `${filtered.length} môn · ${Number(totalCred.toFixed(1))} tín chỉ`;
    }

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
        ctx.renderAll();
        showToast("Đã xóa học phần.");
      })
    );
  };

  $("#courseSearchInput").addEventListener("input", render);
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
      ctx.renderAll();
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
      ctx.renderAll();
      showToast("Đã xóa học phần.");
    } catch (err) {
      showToast(`Lỗi xóa học phần: ${(err && err.message) || err}`, "error");
    }
  });

  render();
  return { render, openCourseModal };
}
