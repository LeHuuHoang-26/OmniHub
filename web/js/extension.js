/** Lazy-loaded Multi-Extension Studio & Contextual Companion module. */

import {
  $,
  copyText,
  esc,
  formatBytesCompact,
  formatUptime,
  hubState as state,
  nativeApi,
  reqJson,
  toast,
} from "./core.js";

function renderExtensionIconHtml(ext, lg = false) {
  const cls = lg ? "ext-icon-box lg" : "ext-icon-box";
  if (ext.has_icon && ext.icon_url) {
    const initial = esc((ext.name || "E").charAt(0).toUpperCase());
    return `<div class="${cls}"><img src="${esc(ext.icon_url)}" alt="" onerror="this.parentElement.textContent='${initial}'" /></div>`;
  }
  return `<div class="${cls}">${esc((ext.name || "E").charAt(0).toUpperCase())}</div>`;
}

function updateExtensionCompanionKpi() {
  const sharedOn = Boolean(state.lastCompStatus?.running);
  const totalRunning = (sharedOn ? 1 : 0) + (Number(state.customRunningCount) || 0);
  const dot = $("#extKpiCompDot");
  const txt = $("#extKpiCompText");
  const jobs = $("#extKpiJobs");
  if (dot) dot.className = `dot ${totalRunning > 0 ? "dot-ok" : ""}`;
  if (txt) txt.textContent = String(totalRunning);
  if (jobs) jobs.textContent = String(state.lastCompStatus?.total_jobs || 0);
}

async function refreshCustomCompanionLogs(extId) {
  const targetId = extId || state.selectedExtId;
  if (!targetId) return;
  try {
    const res = await reqJson(`/api/companion/extensions/${encodeURIComponent(targetId)}/companion/logs?lines=150`);
    if (targetId !== state.selectedExtId) return;
    const box = $("#extCustomLogViewer");
    if (!box) return;
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
    box.textContent = res.text || "(Chưa có output từ Companion riêng)";
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (err) {
    if (targetId !== state.selectedExtId) return;
    const box = $("#extCustomLogViewer");
    if (box) box.textContent = `Không đọc được log: ${err.message}`;
  }
}

function syncSelectedExtensionCompanion(ext, forceHydrate = false) {
  const card = $("#extCompanionCard");
  if (!card) return;
  if (!ext) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const mode = ext.builtin ? "shared" : ext.companion_mode || "none";

  const titleEl = $("#extCompTitle");
  if (titleEl) {
    titleEl.textContent =
      mode === "shared"
        ? "OmniMedia Companion :17892"
        : mode === "custom"
        ? `Companion riêng · ${ext.name}`
        : "Dịch vụ nền (Companion)";
  }

  const modeBar = $("#extCompModeBar");
  const builtinPill = $("#extCompBuiltinPill");
  if (ext.builtin) {
    modeBar?.classList.add("hidden");
    builtinPill?.classList.remove("hidden");
  } else {
    builtinPill?.classList.add("hidden");
    modeBar?.classList.remove("hidden");
    modeBar?.querySelectorAll(".ext-mode-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.compMode === mode);
    });
  }

  $("#extCompNoneNote")?.classList.toggle("hidden", mode !== "none");
  $("#extCompSharedPane")?.classList.toggle("hidden", mode !== "shared");
  $("#extCompCustomPane")?.classList.toggle("hidden", mode !== "custom");

  if (mode === "custom") {
    const needHydrate = forceHydrate || state.hydratedCustomExtId !== ext.id;
    if (needHydrate) {
      const scInp = $("#extCustomScriptInput");
      const arInp = $("#extCustomArgsInput");
      const auChk = $("#extCustomAutoChk");
      if (scInp && (forceHydrate || document.activeElement !== scInp)) scInp.value = ext.companion_script || "";
      if (arInp && (forceHydrate || document.activeElement !== arInp)) arInp.value = ext.companion_args || "";
      if (auChk) auChk.checked = Boolean(ext.companion_auto_start);
      state.hydratedCustomExtId = ext.id;
    }

    const cc = ext.custom_companion || {};
    const running = Boolean(cc.running);
    const dotCls = running ? "dot-ok" : cc.status === "error" ? "dot-err" : "";
    $("#extCustomStatusDot").className = `dot ${dotCls}`;
    $("#extCustomStatusText").textContent = running
      ? `Chạy ngầm · PID ${cc.pid} · ${cc.ram_mb} MB · ${formatUptime(cc.uptime_sec)}`
      : cc.last_error || "Đang nghỉ";

    const stBtn = $("#extCustomStartBtn");
    const spBtn = $("#extCustomStopBtn");
    const rsBtn = $("#extCustomRestartBtn");
    const svBtn = $("#extCustomSaveBtn");
    if (stBtn) {
      stBtn.classList.toggle("hidden", running);
      stBtn.disabled = state.extCustomBusy;
    }
    if (spBtn) {
      spBtn.classList.toggle("hidden", !running);
      spBtn.disabled = state.extCustomBusy;
    }
    if (rsBtn) {
      rsBtn.classList.toggle("hidden", !running);
      rsBtn.disabled = state.extCustomBusy;
    }
    if (svBtn) svBtn.disabled = state.extCustomBusy;
    refreshCustomCompanionLogs(ext.id);
  } else if (state.hydratedCustomExtId === ext.id) {
    state.hydratedCustomExtId = "";
  }
}

function renderSelectedExtension(forceHydrateCompanion = false) {
  const box = $("#extDetailBox");
  if (!box) return;
  const ext = (state.extensions || []).find((x) => x.id === state.selectedExtId);
  if (!ext) {
    box.innerHTML = '<div class="empty-msg">Chọn một extension để xem vị trí file và thông tin chi tiết.</div>';
    syncSelectedExtensionCompanion(null);
    return;
  }
  syncSelectedExtensionCompanion(ext, forceHydrateCompanion);

  const mvBadge = ext.manifest_version ? `<span class="badge">MV${ext.manifest_version}</span>` : "";
  const verBadge = ext.version ? `<span class="badge">v${esc(ext.version)}</span>` : "";
  const statusBadge = `<span class="badge ${ext.valid ? "ok" : "err"}">${esc(ext.status_text || (ext.valid ? "Sẵn sàng" : "Lỗi"))}</span>`;
  const tagBadge = ext.builtin
    ? '<span class="badge run">Tích hợp</span>'
    : ext.managed_copy
    ? '<span class="badge">Bản sao</span>'
    : "";

  const allPerms = [...(ext.permissions || []), ...(ext.host_permissions || [])];
  const shownPerms = allPerms.slice(0, 14);
  const extraPerms = allPerms.length - shownPerms.length;
  const permsHtml = allPerms.length
    ? `<div>
        <div class="ext-section-label">Quyền khai báo (${allPerms.length})</div>
        <div class="ext-perm-list">
          ${shownPerms.map((p) => `<span class="ext-perm-chip">${esc(p)}</span>`).join("")}
          ${extraPerms > 0 ? `<span class="ext-perm-chip">+${extraPerms}</span>` : ""}
        </div>
      </div>`
    : "";

  const files = ext.files || [];
  const filesHtml = files.length
    ? `<div>
        <div class="ext-section-label">Vị trí tệp nguồn (${ext.file_count} tệp · ${ext.size_kb} KB — bấm để mở trong Explorer)</div>
        <div class="ext-files-grid">
          ${files
            .map(
              (f) =>
                `<button type="button" class="ext-file-chip" data-rel="${esc(f.rel_path)}" title="${esc(f.rel_path)}">${esc(f.rel_path)}<span class="sz">${f.is_dir ? "dir" : formatBytesCompact(f.size_bytes)}</span></button>`
            )
            .join("")}
        </div>
      </div>`
    : "";

  box.innerHTML = `
    <div class="ext-detail-head">
      ${renderExtensionIconHtml(ext, true)}
      <div class="ext-detail-title-wrap">
        <div class="ext-detail-title-row">
          <h3>${esc(ext.name)}</h3>
          <div class="ext-badges-inline">${tagBadge}${mvBadge}${verBadge}${statusBadge}</div>
        </div>
        <div class="ext-detail-desc">${esc(ext.error || ext.description || ext.note || "Extension giải nén sẵn sàng cài vào trình duyệt Chromium.")}</div>
      </div>
    </div>

    <div class="ext-path-panel">
      <div class="ext-path-panel-head">
        <span>Vị trí file để đưa vào trình duyệt (Load unpacked)</span>
        <span class="badge ${ext.valid ? "ok" : "err"}">${ext.valid ? "manifest.json hợp lệ" : "Kiểm tra lại"}</span>
      </div>
      <div class="ext-path-box">
        <div class="ext-path-code" title="${esc(ext.path)}">${esc(ext.path)}</div>
        <button id="extDetailCopyPathBtn" class="btn btn-primary btn-sm" type="button">Copy đường dẫn</button>
      </div>
      <div class="ext-path-actions">
        <button id="extDetailOpenDirBtn" class="btn btn-secondary btn-sm" type="button">Mở thư mục</button>
        <button id="extDetailSelectManifestBtn" class="btn btn-secondary btn-sm" type="button" ${ext.valid ? "" : "disabled"}>Chọn manifest.json</button>
        <button id="extDetailExportZipBtn" class="btn btn-secondary btn-sm" type="button" ${ext.valid ? "" : "disabled"}>Đóng gói .zip</button>
        <button id="extDetailCopyChromeUrlBtn" class="btn btn-ghost btn-sm" type="button">Copy chrome://extensions</button>
      </div>
      <div class="ext-load-hint">
        Mở <code>chrome://extensions</code> hoặc <code>edge://extensions</code> &rarr; bật <strong>Chế độ nhà phát triển</strong> &rarr; <strong>Tải tiện ích đã giải nén</strong> &rarr; dán đường dẫn ở trên.
      </div>
    </div>

    ${permsHtml}
    ${filesHtml}
  `;

  $("#extDetailCopyPathBtn")?.addEventListener("click", () =>
    copyText(ext.path, "Đã sao chép đường dẫn thư mục extension!")
  );
  $("#extDetailCopyChromeUrlBtn")?.addEventListener("click", () =>
    copyText("chrome://extensions", "Đã sao chép chrome://extensions — hãy dán vào thanh địa chỉ trình duyệt!")
  );
  $("#extDetailOpenDirBtn")?.addEventListener("click", async () => {
    try {
      await reqJson(`/api/companion/extensions/${encodeURIComponent(ext.id)}/open-folder`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("#extDetailSelectManifestBtn")?.addEventListener("click", async () => {
    try {
      await reqJson(`/api/companion/extensions/${encodeURIComponent(ext.id)}/open-folder`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ select_manifest: true }),
      });
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("#extDetailExportZipBtn")?.addEventListener("click", async () => {
    const btn = $("#extDetailExportZipBtn");
    if (btn) btn.disabled = true;
    try {
      const res = await reqJson(`/api/companion/extensions/${encodeURIComponent(ext.id)}/export-zip`, {
        method: "POST",
      });
      toast(`Đã đóng gói ZIP: ${res.zip_path}`, "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      if (btn) btn.disabled = !ext.valid;
    }
  });
  box.querySelectorAll(".ext-file-chip").forEach((chip) =>
    chip.addEventListener("click", async () => {
      try {
        await reqJson(`/api/companion/extensions/${encodeURIComponent(ext.id)}/open-folder`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ rel_path: chip.dataset.rel || "" }),
        });
      } catch (err) {
        toast(err.message, "err");
      }
    })
  );
}

async function refreshExtensions(forceRender = false, forceHydrateCompanion = false) {
  try {
    const res = await reqJson("/api/companion/extensions");
    const items = res.items || [];
    state.extensions = items;
    state.customRunningCount = Number(res.custom_running_count || 0);
    $("#extKpiCount").textContent = String(items.length);
    $("#extListBadge").textContent = String(items.length);
    updateExtensionCompanionKpi();

    if (!state.selectedExtId || !items.some((x) => x.id === state.selectedExtId)) {
      state.selectedExtId = (items.find((x) => x.builtin) || items[0] || {}).id || "";
    }

    const sig = JSON.stringify({
      items,
      selected: state.selectedExtId,
      sharedOn: Boolean(state.lastCompStatus?.running),
    });
    if (!forceRender && sig === state.lastExtSig) return;
    state.lastExtSig = sig;

    const listEl = $("#extList");
    if (!items.length) {
      listEl.innerHTML = '<div class="empty-msg">Chưa có extension nào.</div>';
      renderSelectedExtension(forceHydrateCompanion);
      return;
    }

    listEl.innerHTML = items
      .map((ext) => {
        const selCls = ext.id === state.selectedExtId ? "selected" : "";
        const invCls = ext.valid ? "" : "is-invalid";
        const verTag = ext.version ? `<span class="badge">v${esc(ext.version)}</span>` : "";
        const kindTag = ext.builtin
          ? '<span class="badge run">Tích hợp</span>'
          : ext.managed_copy
          ? '<span class="badge">Bản sao</span>'
          : "";
        let compTag = "";
        if (ext.companion_mode === "shared") {
          const on = Boolean(state.lastCompStatus?.running);
          compTag = `<span class="ext-comp-tag ${on ? "on" : ""}">:17892</span>`;
        } else if (ext.companion_mode === "custom") {
          const cc = ext.custom_companion || {};
          compTag = `<span class="ext-comp-tag ${cc.running ? "on" : ""}">${cc.running ? `${cc.ram_mb} MB` : "Riêng"}</span>`;
        }
        return `
          <div class="ext-tile ${selCls} ${invCls}" data-id="${esc(ext.id)}">
            ${renderExtensionIconHtml(ext, false)}
            <div class="ext-tile-body">
              <div class="ext-tile-top">
                <span class="ext-tile-name">${esc(ext.name)}</span>
                <div class="ext-badges-inline">${compTag}${kindTag}${verTag}</div>
              </div>
              <div class="ext-tile-path" title="${esc(ext.path)}">${esc(ext.path)}</div>
              <div class="ext-tile-bottom">
                <span class="ext-tile-meta">${ext.valid ? `${ext.file_count} tệp · ${ext.size_kb} KB` : esc(ext.status_text)}</span>
                <div class="ext-tile-actions">
                  <button type="button" class="btn btn-secondary btn-xs ext-copy-path" data-id="${esc(ext.id)}">Copy</button>
                  <button type="button" class="btn btn-ghost btn-xs ext-open-dir" data-id="${esc(ext.id)}">Mở</button>
                  ${ext.builtin ? "" : `<button type="button" class="btn btn-ghost btn-xs ext-del" data-id="${esc(ext.id)}" title="Xóa extension">&times;</button>`}
                </div>
              </div>
            </div>
          </div>
        `;
      })
      .join("");

    listEl.querySelectorAll(".ext-tile").forEach((tile) =>
      tile.addEventListener("click", () => {
        state.selectedExtId = tile.dataset.id;
        listEl.querySelectorAll(".ext-tile").forEach((t) =>
          t.classList.toggle("selected", t.dataset.id === state.selectedExtId)
        );
        renderSelectedExtension(true);
      })
    );
    listEl.querySelectorAll(".ext-copy-path").forEach((btn) =>
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        const target = items.find((x) => x.id === btn.dataset.id);
        if (target) copyText(target.path, `Đã sao chép đường dẫn ${target.name}!`);
      })
    );
    listEl.querySelectorAll(".ext-open-dir").forEach((btn) =>
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          await reqJson(`/api/companion/extensions/${encodeURIComponent(btn.dataset.id)}/open-folder`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
        } catch (err) {
          toast(err.message, "err");
        }
      })
    );
    listEl.querySelectorAll(".ext-del").forEach((btn) =>
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const extId = btn.dataset.id;
        btn.disabled = true;
        try {
          await reqJson(`/api/companion/extensions/${encodeURIComponent(extId)}`, { method: "DELETE" });
          if (state.selectedExtId === extId) state.selectedExtId = "";
          await refreshExtensions(true);
          toast("Đã xóa extension khỏi danh sách.", "info");
        } catch (err) {
          toast(err.message, "err");
          btn.disabled = false;
        }
      })
    );

    renderSelectedExtension(forceHydrateCompanion);
  } catch (_e) {}
}

async function refreshCompanion() {
  try {
    const st = await reqJson("/api/companion/status");
    state.lastCompStatus = st;
    const toggleBtn = $("#compToggleBtn");
    if (toggleBtn) {
      toggleBtn.textContent = st.running ? "Tạm dừng Companion" : "Bật Companion :17892";
      toggleBtn.className = st.running ? "btn btn-danger btn-sm" : "btn btn-primary btn-sm";
    }
    updateExtensionCompanionKpi();

    $("#compStatusDetail").innerHTML = `
      <span class="ext-meta-pill">Cổng <strong>:${st.port}</strong></span>
      <span class="ext-meta-pill">FFmpeg <strong>${st.ffmpeg ? "Sẵn sàng" : "Thiếu"}</strong></span>
      <span class="ext-meta-pill">yt-dlp <strong>${st.ytdlp ? esc(st.ytdlp_version || "Sẵn sàng") : "Thiếu"}</strong></span>
      <span class="ext-meta-pill">Deno <strong>${st.deno ? "Sẵn sàng" : "Thiếu"}</strong></span>
      <span class="ext-meta-pill">Job <strong>${st.active_jobs || 0}/${st.total_jobs || 0}</strong></span>
    `;
    if (!$("#compDirInput").matches(":focus")) {
      $("#compDirInput").value = st.output_dir || "";
    }

    const jobsRes = await reqJson("/api/companion/jobs");
    const jobs = jobsRes.items || [];
    const jobsSig = JSON.stringify(jobs);
    if (jobsSig === state.lastCompJobsSig) return;
    state.lastCompJobsSig = jobsSig;
    const box = $("#compJobsList");
    if (!jobs.length) {
      box.innerHTML = '<div class="empty-msg">Chưa có tác vụ nào từ extension.</div>';
      return;
    }
    box.innerHTML = jobs
      .map((j) => {
        const cls = j.status === "done" ? "ok" : j.status === "error" ? "err" : j.status === "running" ? "run" : "";
        return `
          <div class="task-row">
            <div class="task-info">
              <div class="task-title">${esc(j.filename || j.url || j.id)}</div>
              <div class="task-sub">${esc(j.format || "")} · ${esc(j.progress || 0)}% · ${esc(j.message || "")}${j.error ? ` — ${esc(j.error)}` : ""}</div>
            </div>
            <div class="task-actions">
              <span class="badge ${cls}">${esc(j.status)}</span>
              ${j.status === "running" || j.status === "queued" ? `<button class="btn btn-danger btn-sm comp-cancel" data-id="${esc(j.id)}">Hủy</button>` : ""}
            </div>
          </div>
        `;
      })
      .join("");

    box.querySelectorAll(".comp-cancel").forEach((b) =>
      b.addEventListener("click", async () => {
        await reqJson(`/api/companion/jobs/${encodeURIComponent(b.dataset.id)}/cancel`, { method: "POST" });
        refreshCompanion();
      })
    );
  } catch (_e) {}
}

export function initExtension(ctx) {
  $("#compToggleBtn")?.addEventListener("click", async () => {
    try {
      await reqJson("/api/companion/toggle", { method: "POST" });
      await refreshCompanion();
      await refreshExtensions(true);
      ctx.refreshTelemetry(false);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("#compRefreshBtn").addEventListener("click", () => {
    refreshCompanion();
    refreshExtensions(true, true);
  });
  $("#compOpenDirBtn")?.addEventListener("click", () =>
    reqJson("/api/companion/open-output-dir", { method: "POST" })
  );

  $("#extCompModeBar")?.addEventListener("click", async (e) => {
    const btn = e.target.closest(".ext-mode-btn");
    if (!btn || !state.selectedExtId || state.extCustomBusy) return;
    const mode = btn.dataset.compMode || "none";
    const ext = (state.extensions || []).find((x) => x.id === state.selectedExtId);
    if (!ext || ext.builtin || ext.companion_mode === mode) return;
    state.extCustomBusy = true;
    try {
      await reqJson(`/api/companion/extensions/${encodeURIComponent(ext.id)}/companion`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          companion_mode: mode,
          companion_script: ext.companion_script || "",
          companion_args: ext.companion_args || "",
          companion_auto_start: Boolean(ext.companion_auto_start),
        }),
      });
      await refreshExtensions(true, true);
      toast("Đã cập nhật chế độ Companion.", "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.extCustomBusy = false;
    }
  });

  $("#extPickCustomScriptBtn")?.addEventListener("click", async () => {
    const nat = nativeApi();
    if (!(nat && nat.pick_files)) return;
    try {
      const paths = await nat.pick_files("bot", false);
      if (paths && paths[0]) $("#extCustomScriptInput").value = paths[0];
    } catch (err) {
      toast(`Không mở được hộp thoại chọn tệp: ${err.message || err}`, "err");
    }
  });

  const saveCustomCompanionConfig = async (silent = false) => {
    const extId = state.selectedExtId;
    if (!extId) return false;
    const script = ($("#extCustomScriptInput")?.value || "").trim();
    const args = ($("#extCustomArgsInput")?.value || "").trim();
    const autoStart = Boolean($("#extCustomAutoChk")?.checked);
    await reqJson(`/api/companion/extensions/${encodeURIComponent(extId)}/companion`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        companion_mode: "custom",
        companion_script: script,
        companion_args: args,
        companion_auto_start: autoStart,
      }),
    });
    await refreshExtensions(true, true);
    if (!silent) toast("Đã lưu cấu hình Companion riêng.", "ok");
    return true;
  };

  const runCustomCompanionAction = async (action, okMsg) => {
    const extId = state.selectedExtId;
    if (!extId || state.extCustomBusy) return;
    state.extCustomBusy = true;
    try {
      if (action === "start") {
        const ext = (state.extensions || []).find((x) => x.id === extId);
        const inputScript = ($("#extCustomScriptInput")?.value || "").trim();
        const inputArgs = ($("#extCustomArgsInput")?.value || "").trim();
        const inputAuto = Boolean($("#extCustomAutoChk")?.checked);
        if (
          ext &&
          (inputScript !== (ext.companion_script || "") ||
            inputArgs !== (ext.companion_args || "") ||
            inputAuto !== Boolean(ext.companion_auto_start))
        ) {
          await saveCustomCompanionConfig(true);
        }
      }
      await reqJson(`/api/companion/extensions/${encodeURIComponent(extId)}/companion/${action}`, {
        method: "POST",
      });
      await refreshExtensions(true, false);
      toast(okMsg, action === "stop" ? "info" : "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.extCustomBusy = false;
      const ext = (state.extensions || []).find((x) => x.id === state.selectedExtId);
      if (ext) syncSelectedExtensionCompanion(ext, false);
    }
  };

  $("#extCustomSaveBtn")?.addEventListener("click", async () => {
    if (state.extCustomBusy) return;
    state.extCustomBusy = true;
    try {
      await saveCustomCompanionConfig(false);
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.extCustomBusy = false;
      const ext = (state.extensions || []).find((x) => x.id === state.selectedExtId);
      if (ext) syncSelectedExtensionCompanion(ext, false);
    }
  });
  $("#extCustomStartBtn")?.addEventListener("click", () =>
    runCustomCompanionAction("start", "Đã bật Companion riêng!")
  );
  $("#extCustomStopBtn")?.addEventListener("click", () =>
    runCustomCompanionAction("stop", "Đã tắt Companion riêng.")
  );
  $("#extCustomRestartBtn")?.addEventListener("click", () =>
    runCustomCompanionAction("restart", "Đã khởi động lại Companion riêng.")
  );
  $("#extCustomRefreshLogBtn")?.addEventListener("click", () => refreshCustomCompanionLogs(state.selectedExtId));
  $("#extCustomClearLogBtn")?.addEventListener("click", async () => {
    if (!state.selectedExtId) return;
    await reqJson(`/api/companion/extensions/${encodeURIComponent(state.selectedExtId)}/companion/logs/clear`, {
      method: "POST",
    });
    refreshCustomCompanionLogs(state.selectedExtId);
  });

  const submitExtensionForm = async () => {
    if (state.extSubmitting) return;
    const path = ($("#extPathInput").value || "").trim();
    const name = ($("#extNameInput").value || "").trim();
    const copyToVault = Boolean($("#extCopyChk").checked);
    if (!path) {
      toast("Vui lòng nhập hoặc chọn thư mục, manifest.json hoặc file .zip.", "err");
      return;
    }
    state.extSubmitting = true;
    $("#extAddBtn").disabled = true;
    try {
      const res = await reqJson("/api/companion/extensions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path, name, copy_to_vault: copyToVault }),
      });
      $("#extPathInput").value = "";
      $("#extNameInput").value = "";
      $("#extCopyChk").checked = false;
      if (res?.item?.id) state.selectedExtId = res.item.id;
      await refreshExtensions(true);
      toast("Đã thêm extension thành công!", "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      state.extSubmitting = false;
      $("#extAddBtn").disabled = false;
    }
  };

  $("#extPickFolderBtn")?.addEventListener("click", async () => {
    const nat = nativeApi();
    if (!(nat && nat.pick_folder)) return;
    try {
      const p = await nat.pick_folder($("#extPathInput").value);
      if (p) {
        $("#extPathInput").value = p;
        if (!$("#extNameInput").value.trim()) {
          $("#extNameInput").value = p.split(/[\\/]/).pop() || "";
        }
      }
    } catch (err) {
      toast(`Không mở được hộp thoại chọn thư mục: ${err.message || err}`, "err");
    }
  });
  $("#extPickFileBtn")?.addEventListener("click", async () => {
    const nat = nativeApi();
    if (!(nat && nat.pick_files)) return;
    try {
      const paths = await nat.pick_files("extension", false);
      if (paths && paths[0]) $("#extPathInput").value = paths[0];
    } catch (err) {
      toast(`Không mở được hộp thoại chọn tệp: ${err.message || err}`, "err");
    }
  });
  $("#extAddBtn")?.addEventListener("click", submitExtensionForm);
  $("#compSaveDirBtn").addEventListener("click", async () => {
    try {
      await reqJson("/api/companion/output-dir", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ output_dir: $("#compDirInput").value }),
      });
      toast("Đã cập nhật thư mục Extension.", "ok");
      refreshCompanion();
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("#compPickDirBtn").addEventListener("click", async () => {
    const nat = nativeApi();
    if (nat?.pick_folder) {
      const p = await nat.pick_folder($("#compDirInput").value);
      if (p) $("#compDirInput").value = p;
    }
  });

  return {
    onEnter() {
      refreshCompanion();
      refreshExtensions(false);
    },
    poll() {
      refreshCompanion();
      refreshExtensions(false);
      const selExt = (state.extensions || []).find((x) => x.id === state.selectedExtId);
      if (selExt && selExt.companion_mode === "custom" && selExt.custom_companion?.running) {
        refreshCustomCompanionLogs(selExt.id);
      }
    },
  };
}
