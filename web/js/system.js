/** Lazy-loaded System telemetry, resource governance, Local AI, and log viewer module. */

import { $, esc, hubState as state, reqJson, toast } from "./core.js";

function renderSystemPanel(t, forceConfig = false) {
  if (!t) return;
  if (t.gpu) state.lastGpu = t.gpu;
  const gpu = t.gpu || state.lastGpu || {};
  const gpuVal = gpu.available ? `${gpu.free_mb} / ${gpu.total_mb} MB` : "N/A";
  const gpuSub = gpu.available ? gpu.name : "Chưa đo";

  $("#sysTelemetryCards").innerHTML = `
    <div class="tel-card">
      <div class="tel-label">Core Daemon</div>
      <div class="tel-val">${t.daemon.ram_mb} MB</div>
      <div class="tel-sub">PID ${t.daemon.pid}</div>
    </div>
    <div class="tel-card">
      <div class="tel-label">UI PyWebView</div>
      <div class="tel-val">${t.ui.ram_mb} MB</div>
      <div class="tel-sub">${t.ui.running ? `PID ${t.ui.pid}` : "Đã đóng"}</div>
    </div>
    <div class="tel-card">
      <div class="tel-label">OCR Worker</div>
      <div class="tel-val">${t.ocr.running ? `${t.ocr.ram_mb} MB` : "0 MB"}</div>
      <div class="tel-sub">${t.ocr.running ? `Rảnh ${t.ocr.idle_sec}s` : "Ngủ"}</div>
    </div>
    <div class="tel-card">
      <div class="tel-label">GPU VRAM trống</div>
      <div class="tel-val">${esc(gpuVal)}</div>
      <div class="tel-sub">${esc(gpuSub)}</div>
    </div>
  `;

  const c = t.config || {};
  if (forceConfig || !state.sysConfigHydrated) {
    const cfgFields = [
      ["#cfgMaxDl", c.max_downloads ?? 2],
      ["#cfgMaxFf", c.max_ffmpeg ?? 1],
      ["#cfgOcrTtl", c.ocr_ttl_sec ?? 180],
      ["#cfgAiTtl", c.ai_ttl_sec ?? 180],
      ["#cfgTgIdle", c.tg_idle_sec ?? 480],
      ["#cfgCacheMb", c.thumb_cache_max_mb ?? 100],
      ["#cfgVramGuard", c.ai_vram_guard_mb ?? 2200],
      ["#cfgCpuThreads", c.ai_cpu_threads ?? 4],
    ];
    cfgFields.forEach(([sel, val]) => {
      const el = $(sel);
      if (el && document.activeElement !== el) el.value = val;
    });
    state.sysConfigHydrated = true;
  }

  const ai = t.ai || {};
  const modelName = ai.model_path ? ai.model_path.split(/[\\/]/).pop() : "Chưa có";
  $("#aiSetupStatus").innerHTML = `
    <div class="kv-row"><span>Trạng thái</span><span>${ai.running ? `${ai.mode?.toUpperCase()} · ${ai.ram_mb} MB` : "Ngủ"}</span></div>
    <div class="kv-row"><span>llama-server</span><span>${ai.binary_found ? "Sẵn sàng" : "Chưa có"}</span></div>
    <div class="kv-row"><span>Model</span><span>${esc(modelName)}</span></div>
    <div class="kv-row"><span>Cache Telegram</span><span>${t.storage.tg_cache_mb} / ${t.storage.tg_cache_max_mb} MB</span></div>
  `;
}

async function refreshLogs() {
  try {
    const res = await reqJson("/api/hub/logs?lines=80");
    $("#sysLogViewer").textContent = res.text || "(Chưa có log)";
  } catch (err) {
    $("#sysLogViewer").textContent = `Lỗi tải log: ${err.message}`;
  }
}

export function initSystem(ctx) {
  const sysPanel = $("#panel-system");
  if (sysPanel) {
    sysPanel.addEventListener("click", (e) => {
      const btn = e.target.closest(".num-step");
      if (!btn) return;
      const wrap = btn.closest(".num-control");
      const inp = wrap ? wrap.querySelector("input.num-input") : null;
      if (!inp) return;
      const step = Number(inp.step) || 1;
      const min = inp.min !== "" ? Number(inp.min) : -Infinity;
      const max = inp.max !== "" ? Number(inp.max) : Infinity;
      const cur = Number(inp.value) || 0;
      const dir = Number(btn.dataset.stepDir) || 0;
      const next = Math.min(max, Math.max(min, cur + dir * step));
      inp.value = String(next);
      inp.focus({ preventScroll: true });
    });
  }

  $("#sysReleaseRamBtn").addEventListener("click", ctx.handleReleaseRam);
  $("#sysRefreshBtn").addEventListener("click", () => ctx.refreshTelemetry(true, true));
  $("#sysRefreshLogsBtn").addEventListener("click", refreshLogs);
  $("#sysSaveConfigBtn").addEventListener("click", async () => {
    try {
      await reqJson("/api/hub/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          max_downloads: Number($("#cfgMaxDl").value),
          max_ffmpeg: Number($("#cfgMaxFf").value),
          ocr_ttl_sec: Number($("#cfgOcrTtl").value),
          ai_ttl_sec: Number($("#cfgAiTtl").value),
          tg_idle_sec: Number($("#cfgTgIdle").value),
          thumb_cache_max_mb: Number($("#cfgCacheMb").value),
          ai_vram_guard_mb: Number($("#cfgVramGuard").value),
          ai_cpu_threads: Number($("#cfgCpuThreads").value),
        }),
      });
      toast("Đã lưu cấu hình quản trị tài nguyên.", "ok");
      ctx.refreshTelemetry(false, true);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  $("#sysPruneCacheBtn").addEventListener("click", async () => {
    const res = await reqJson("/api/hub/prune-cache", { method: "POST" });
    toast(`Đã dọn ${res.deleted} tệp cache (${res.freed_mb} MB).`, "ok");
    ctx.refreshTelemetry(false);
  });
  $("#sysUnloadOcrBtn").addEventListener("click", async () => {
    await reqJson("/api/hub/ocr/unload", { method: "POST" });
    toast("Đã tắt OCR Worker.", "ok");
    ctx.refreshTelemetry(false);
  });
  $("#sysUnloadAiBtn").addEventListener("click", async () => {
    await reqJson("/api/ai/unload", { method: "POST" });
    toast("Đã tắt AI Worker.", "ok");
    ctx.refreshTelemetry(false);
  });
  $("#sysDiagnoseBtn").addEventListener("click", async () => {
    const box = $("#aiDiagnosisBox");
    box.classList.remove("hidden");
    box.textContent = "Đang gọi AI Local đọc log & chẩn đoán...";
    try {
      const res = await reqJson("/api/ai/diagnose-logs", { method: "POST" });
      box.textContent = res.diagnosis || "Không có kết quả.";
      ctx.refreshTelemetry(false);
    } catch (err) {
      box.textContent = `Chưa thể chạy chẩn đoán AI:\n${err.message}`;
    }
  });

  return {
    render: renderSystemPanel,
    onEnter() {
      ctx.refreshTelemetry(true, true);
      refreshLogs();
    },
  };
}
