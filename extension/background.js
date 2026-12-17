import {
  DEFAULT_SETTINGS,
  buildRelativePath,
  deriveBaseName,
  extractDomain,
  guessExtensionFromUrl,
  guessKindFromMimeOrUrl,
  normalizeExt,
  sanitizeFilename,
} from './shared/utils.js';
import { decideEngine } from './shared/router.js';

const MAX_NET_ITEMS_PER_TAB = 150;
const OFFSCREEN_IDLE_MS = 60_000;
const COMPANION_CACHE_MS = 5_000;
const MAX_JOBS_HISTORY = 100;

/** @type {Map<number, map<string, object>>} */
const tabNetMedia = new Map();
/** @type {Map<number, string>} */
const downloadBlobMap = new Map();
/** @type {Map<number, { resolve: Function, reject: Function }>} */
const pendingDownloads = new Map();

let cachedSettings = null;
let companionCache = { ts: 0, status: { online: false, ffmpeg: false, ytdlp: false } };

let offscreenCreating = null;
let offscreenIdleTimer = null;
let activeOffscreenOps = 0;

// -------------------- Settings --------------------

async function getSettings() {
  if (cachedSettings) return cachedSettings;
  const res = await chrome.storage.local.get('settings');
  cachedSettings = { ...DEFAULT_SETTINGS, ...(res.settings || {}) };
  return cachedSettings;
}

async function saveSettings(partial) {
  const current = await getSettings();
  const next = { ...current, ...(partial || {}) };

  if (typeof partial?.customOutputDir === 'string' && partial.customOutputDir.trim()) {
    const baseUrl = (next.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
    try {
      const res = await fetch(`${baseUrl}/api/set-output-dir`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ output_dir: partial.customOutputDir.trim() }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 400 || (res.ok && data.ok === false)) {
        throw new Error(data.error || 'Đường dẫn thư mục không hợp lệ');
      }
      if (res.ok && data.output_dir) {
        next.customOutputDir = data.output_dir;
      }
    } catch (err) {
      if (err?.message && /Đường dẫn|hệ thống|ổ đĩa|tuyệt đối|thư mục/i.test(err.message)) {
        throw err;
      }
      // Companion offline: keep saved locally best-effort
    }
  }

  cachedSettings = next;
  await chrome.storage.local.set({ settings: next });
  companionCache.ts = 0;
  return next;
}

// -------------------- Companion Health --------------------

async function checkCompanionStatus(force = false) {
  const now = Date.now();
  if (!force && now - companionCache.ts < COMPANION_CACHE_MS) {
    return companionCache.status;
  }
  const settings = await getSettings();
  const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 1500);
  try {
    const res = await fetch(`${baseUrl}/api/health`, {
      method: 'GET',
      signal: controller.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const status = {
      online: Boolean(data?.ok),
      ffmpeg: Boolean(data?.ffmpeg),
      ytdlp: Boolean(data?.ytdlp),
      deno: Boolean(data?.deno),
      ytdlpVersion: data?.ytdlp_version || '',
      outputDir: data?.output_dir || '',
      companionUrl: baseUrl,
    };
    companionCache = { ts: Date.now(), status };
    return status;
  } catch {
    const status = { online: false, ffmpeg: false, ytdlp: false, companionUrl: baseUrl };
    companionCache = { ts: Date.now(), status };
    return status;
  } finally {
    clearTimeout(timer);
  }
}

// -------------------- Warm Offscreen Manager --------------------

async function hasOffscreenContext() {
  if (typeof chrome.runtime.getContexts === 'function') {
    const contexts = await chrome.runtime.getContexts({
      contextTypes: ['OFFSCREEN_DOCUMENT'],
    });
    return contexts.length > 0;
  }
  return false;
}

async function ensureOffscreen() {
  clearTimeout(offscreenIdleTimer);
  if (await hasOffscreenContext()) return;
  if (offscreenCreating) {
    await offscreenCreating;
    return;
  }
  offscreenCreating = chrome.offscreen
    .createDocument({
      url: 'offscreen.html',
      reasons: ['BLOBS', 'AUDIO_PLAYBACK'],
      justification: 'Chuyển đổi ảnh/frame bằng Canvas, trích xuất WAV và đóng gói ZIP.',
    })
    .finally(() => {
      offscreenCreating = null;
    });
  await offscreenCreating;
}

function scheduleOffscreenIdleClose() {
  clearTimeout(offscreenIdleTimer);
  offscreenIdleTimer = setTimeout(async () => {
    try {
      if (activeOffscreenOps > 0 || downloadBlobMap.size > 0) {
        scheduleOffscreenIdleClose();
        return;
      }
      if (!(await hasOffscreenContext())) return;
      const res = await chrome.runtime
        .sendMessage({ target: 'offscreen', action: 'GET_ACTIVE_BLOBS' })
        .catch(() => null);
      if (res && res.count > 0) {
        scheduleOffscreenIdleClose();
        return;
      }
      await chrome.offscreen.closeDocument();
    } catch {
      // Ignore if already closed
    }
  }, OFFSCREEN_IDLE_MS);
}

async function sendToOffscreen(action, payload) {
  await ensureOffscreen();
  activeOffscreenOps++;
  try {
    const res = await chrome.runtime.sendMessage({
      target: 'offscreen',
      action,
      payload,
    });
    if (!res || !res.ok) {
      throw new Error(res?.error || `Offscreen action ${action} thất bại`);
    }
    return res;
  } finally {
    activeOffscreenOps = Math.max(0, activeOffscreenOps - 1);
    scheduleOffscreenIdleClose();
  }
}

// -------------------- Chrome Downloads Wrapper --------------------

function startChromeDownload({ url, filename, blobUrlToTrack = null, saveAs = false }) {
  return new Promise((resolve, reject) => {
    chrome.downloads.download(
      {
        url,
        filename,
        saveAs: Boolean(saveAs),
        conflictAction: 'uniquify',
      },
      (downloadId) => {
        if (chrome.runtime.lastError || !downloadId) {
          if (blobUrlToTrack) {
            chrome.runtime
              .sendMessage({
                target: 'offscreen',
                action: 'REVOKE_BLOB_URL',
                payload: { blobUrl: blobUrlToTrack },
              })
              .catch(() => {});
          }
          reject(new Error(chrome.runtime.lastError?.message || 'Không thể khởi tạo tải xuống'));
          return;
        }
        if (blobUrlToTrack) {
          downloadBlobMap.set(downloadId, blobUrlToTrack);
        }
        // Wait for real completion/interruption so 403/network failures are caught
        pendingDownloads.set(downloadId, { resolve, reject });
      }
    );
  });
}

chrome.downloads.onChanged.addListener((delta) => {
  if (!delta || !delta.id) return;
  const state = delta.state?.current;
  if (state === 'complete' || state === 'interrupted') {
    const pending = pendingDownloads.get(delta.id);
    if (pending) {
      pendingDownloads.delete(delta.id);
      if (state === 'complete') {
        pending.resolve(delta.id);
      } else {
        pending.reject(new Error(delta.error?.current || 'DOWNLOAD_INTERRUPTED'));
      }
    }

    const blobUrl = downloadBlobMap.get(delta.id);
    if (blobUrl) {
      downloadBlobMap.delete(delta.id);
      chrome.runtime
        .sendMessage({
          target: 'offscreen',
          action: 'REVOKE_BLOB_URL',
          payload: { blobUrl },
        })
        .catch(() => {});
      scheduleOffscreenIdleClose();
    }
  }
});

// -------------------- Network Media Sniffer --------------------

function getHeaderValue(headers, name) {
  if (!Array.isArray(headers)) return '';
  const target = name.toLowerCase();
  for (const h of headers) {
    if (h.name && h.name.toLowerCase() === target) {
      return h.value || '';
    }
  }
  return '';
}

chrome.webRequest.onResponseStarted.addListener(
  (details) => {
    if (details.tabId < 0) return;
    if (!details.url || !details.url.startsWith('http')) return;
    if (details.url.startsWith('http://127.0.0.1:17892') || details.url.startsWith('http://localhost:17892')) {
      return;
    }

    const mime = getHeaderValue(details.responseHeaders, 'content-type');
    const lenRaw = getHeaderValue(details.responseHeaders, 'content-length');
    const size = lenRaw ? parseInt(lenRaw, 10) : 0;

    const kind = guessKindFromMimeOrUrl(mime, details.url);
    const isMediaType =
      kind === 'image' ||
      kind === 'gif' ||
      kind === 'video' ||
      kind === 'audio' ||
      kind === 'stream';

    if (!isMediaType) return;

    // Ignore tiny tracking pixels (< 2 KB) for images & GIFs, and analytics beacons
    if ((kind === 'image' || kind === 'gif') && size > 0 && size < 2048) return;
    if (
      /(?:^|\/)(?:__utm|pixel|beacon|spacer|blank|1x1)\.(?:gif|png)(?:\?|#|$)/i.test(details.url) ||
      /(?:google-analytics\.com|doubleclick\.net|googletagmanager\.com|facebook\.com\/tr)/i.test(details.url)
    ) {
      return;
    }

    let map = tabNetMedia.get(details.tabId);
    if (!map) {
      map = new Map();
      tabNetMedia.set(details.tabId, map);
    }

    if (!map.has(details.url) && map.size >= MAX_NET_ITEMS_PER_TAB) {
      const oldestKey = map.keys().next().value;
      if (oldestKey) map.delete(oldestKey);
    }

    map.set(details.url, {
      url: details.url,
      kind,
      mime: mime.split(';')[0].trim(),
      size: Number.isFinite(size) ? size : 0,
      source: 'NET',
      ext: guessExtensionFromUrl(details.url),
      timestamp: Date.now(),
    });
  },
  { urls: ['<all_urls>'] },
  ['responseHeaders']
);

chrome.tabs.onRemoved.addListener((tabId) => {
  tabNetMedia.delete(tabId);
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === 'loading' && changeInfo.url) {
    tabNetMedia.delete(tabId);
  }
});

// -------------------- Toast & Broadcast --------------------

function broadcastJobs() {
  chrome.runtime.sendMessage({ type: 'JOBS_UPDATED', jobs: getJobsSnapshot() }).catch(() => {});
}

async function showToastOnTab(tabId, message, variant = 'info') {
  if (!tabId || tabId < 0) return;
  chrome.tabs.sendMessage(tabId, { type: 'SHOW_TOAST', message, variant }).catch(() => {});
}

// -------------------- Independent Isolated Job Queue --------------------

const jobs = [];
const jobMap = new Map();
let activeDownloadSlots = 0;
let activeConvertSlots = 0;
let jobCounter = 0;

function getJobsSnapshot() {
  return jobs.slice(0, 50).map((j) => ({ ...j }));
}

function trimJobHistory() {
  while (jobs.length > MAX_JOBS_HISTORY) {
    const removed = jobs.pop();
    if (removed) jobMap.delete(removed.id);
  }
}

function updateJob(job, patch) {
  Object.assign(job, patch, { updatedAt: Date.now() });
  broadcastJobs();
}

function hasActiveDuplicate(url, targetFormat) {
  const fmt = normalizeExt(targetFormat || 'original');
  return jobs.some(
    (j) =>
      j.url === url &&
      j.targetFormat === fmt &&
      (j.status === 'queued' || j.status === 'running')
  );
}

async function enqueueJob(req) {
  const settings = await getSettings();
  const targetFormat = normalizeExt(req.targetFormat || 'original') || 'original';
  const url = req.url || req.pageUrl || '';

  if (!url) {
    throw new Error('Không có URL media hợp lệ');
  }

  if (hasActiveDuplicate(url, targetFormat)) {
    return { duplicate: true, message: 'Tác vụ này đang trong hàng đợi' };
  }

  const companionStatus = await checkCompanionStatus();
  const preferCompanionForCustomDir = Boolean(
    settings.customOutputDir && settings.useCustomDirForAll !== false && !settings.askSaveAs
  );
  const decision = decideEngine({
    url,
    pageUrl: req.pageUrl || '',
    sourceKind: req.sourceKind || 'unknown',
    targetFormat,
    isPageDownload: Boolean(req.isPageDownload),
    companionOnline: companionStatus.online,
    forceEngine: req.forceEngine || null,
    preferCompanionForCustomDir,
  });

  if (decision.engine === 'unavailable') {
    throw new Error(decision.reason);
  }

  const domain = extractDomain(req.pageUrl || url);
  const baseName = sanitizeFilename(req.filenameHint || deriveBaseName(url, req.sourceKind || 'media'));
  const ext =
    targetFormat === 'original'
      ? guessExtensionFromUrl(url) || (req.sourceKind === 'gif' ? 'gif' : req.sourceKind === 'video' ? 'mp4' : req.sourceKind === 'audio' ? 'mp3' : 'png')
      : targetFormat === 'frames_zip'
        ? 'zip'
        : targetFormat;

  const job = {
    id: `job_${Date.now().toString(36)}_${++jobCounter}`,
    url,
    pageUrl: req.pageUrl || '',
    tabId: req.tabId || null,
    sourceKind: req.sourceKind || 'unknown',
    targetFormat,
    isPageDownload: Boolean(req.isPageDownload),
    engine: decision.engine,
    engineReason: decision.reason,
    domain,
    baseName,
    ext,
    relativePath: buildRelativePath(settings, domain, baseName, ext),
    quality: req.quality ?? settings.imageQuality,
    videoQuality: req.videoQuality || settings.videoQuality,
    status: 'queued',
    progress: 0,
    message: 'Đang chờ trong hàng đợi...',
    savedPath: '',
    error: '',
    createdAt: Date.now(),
    updatedAt: Date.now(),
  };

  jobs.unshift(job);
  jobMap.set(job.id, job);
  trimJobHistory();
  broadcastJobs();
  pumpQueue();
  return { duplicate: false, job: { ...job } };
}

function pumpQueue() {
  getSettings().then((settings) => {
    const maxDl = Math.max(1, Number(settings.maxConcurrentDownloads) || 4);
    const maxCv = Math.max(1, Number(settings.maxConcurrentConverts) || 2);

    // Process oldest queued jobs first
    const queued = jobs.filter((j) => j.status === 'queued').reverse();
    for (const job of queued) {
      const isConvert = job.engine === 'canvas' || job.engine === 'webaudio' || job.engine === 'companion';
      if (isConvert) {
        if (activeConvertSlots >= maxCv) continue;
        activeConvertSlots++;
        runIsolatedJob(job, settings).finally(() => {
          activeConvertSlots = Math.max(0, activeConvertSlots - 1);
          pumpQueue();
        });
      } else {
        if (activeDownloadSlots >= maxDl) continue;
        activeDownloadSlots++;
        runIsolatedJob(job, settings).finally(() => {
          activeDownloadSlots = Math.max(0, activeDownloadSlots - 1);
          pumpQueue();
        });
      }
    }
  });
}

async function runIsolatedJob(job, settings) {
  updateJob(job, { status: 'running', progress: 10, message: `Đang xử lý (${job.engine})...` });
  if (job.tabId) {
    showToastOnTab(job.tabId, `Đang tải ${job.baseName}.${job.ext}...`, 'info');
  }

  try {
    try {
      if (job.engine === 'fast') {
        await executeFastJob(job, settings);
      } else if (job.engine === 'canvas') {
        await executeCanvasJob(job, settings);
      } else if (job.engine === 'webaudio') {
        await executeWebAudioJob(job, settings);
      } else if (job.engine === 'companion') {
        await executeCompanionJob(job, settings);
      }
    } catch (firstErr) {
      const errMsg = firstErr?.message || String(firstErr);
      const canFallback =
        (job.engine === 'fast' || job.engine === 'canvas') &&
        /FORBIDDEN|403|401|HTTP\s*4\d\d|NETWORK|FAILED|FETCH|INTERRUPTED/i.test(errMsg);
      if (canFallback) {
        const comp = await checkCompanionStatus(true);
        if (comp.online) {
          updateJob(job, {
            engine: 'companion',
            engineReason: `Tự chuyển sang Companion do lỗi trình duyệt (${errMsg})`,
            progress: 15,
            message: 'Trình duyệt bị chặn (403/Hotlink) — đang chuyển sang Companion...',
          });
          await executeCompanionJob(job, settings);
        } else {
          throw firstErr;
        }
      } else {
        throw firstErr;
      }
    }

    updateJob(job, {
      status: 'done',
      progress: 100,
      message: 'Hoàn tất',
    });
    if (job.tabId) {
      const doneMsg =
        job.engine === 'companion'
          ? `Đã lưu vào Downloads/OmniMediaSaver (${job.baseName}.${job.ext})`
          : `Đã lưu: ${job.baseName}.${job.ext}`;
      showToastOnTab(job.tabId, doneMsg, 'success');
    }
  } catch (err) {
    const msg = err?.message || String(err);
    updateJob(job, {
      status: 'error',
      error: msg,
      message: `Lỗi: ${msg}`,
    });
    if (job.tabId) {
      showToastOnTab(job.tabId, `Lỗi tải ${job.baseName}: ${msg}`, 'error');
    }
  }
}

async function executeFastJob(job, settings) {
  updateJob(job, { progress: 40, message: 'Đang tải trực tiếp...' });
  await startChromeDownload({
    url: job.url,
    filename: job.relativePath,
    saveAs: Boolean(settings?.askSaveAs),
  });
}

async function executeCanvasJob(job, settings) {
  let dataUrl = null;

  // For video -> image frame, ask content script to capture current <video> frame first
  if (job.sourceKind === 'video' && job.tabId) {
    updateJob(job, { progress: 25, message: 'Đang chụp khung hình video...' });
    const capture = await chrome.tabs
      .sendMessage(job.tabId, {
        type: 'CAPTURE_VIDEO_FRAME',
        url: job.url,
        targetFormat: job.targetFormat,
        quality: job.quality,
      })
      .catch(() => null);

    if (capture && capture.ok && capture.dataUrl) {
      dataUrl = capture.dataUrl;
    } else if (capture && capture.tainted) {
      // Fallback to Companion FFmpeg if CORS-tainted canvas
      const comp = await checkCompanionStatus(true);
      if (comp.online) {
        updateJob(job, {
          engine: 'companion',
          engineReason: 'Video bị chặn CORS Canvas — chuyển sang Companion FFmpeg',
        });
        await executeCompanionJob(job, settings);
        return;
      }
      throw new Error('Video bị chặn CORS khi chụp frame. Hãy bật Companion Server để trích frame bằng FFmpeg.');
    }
  }

  updateJob(job, { progress: 45, message: `Đang chuyển đổi sang ${job.targetFormat.toUpperCase()}...` });
  const res = await sendToOffscreen('CONVERT_IMAGE', {
    url: job.url,
    dataUrl,
    targetFormat: job.targetFormat,
    quality: job.quality,
  });

  updateJob(job, { progress: 85, message: 'Đang lưu file...' });
  await startChromeDownload({
    url: res.blobUrl,
    filename: job.relativePath,
    blobUrlToTrack: res.blobUrl,
    saveAs: Boolean(settings?.askSaveAs),
  });
}

async function executeWebAudioJob(job, settings) {
  updateJob(job, { progress: 35, message: 'Đang giải mã âm thanh bằng WebAudio...' });
  const res = await sendToOffscreen('EXTRACT_WAV', {
    url: job.url,
  });
  updateJob(job, { progress: 85, message: 'Đang lưu file WAV...' });
  await startChromeDownload({
    url: res.blobUrl,
    filename: job.relativePath,
    blobUrlToTrack: res.blobUrl,
    saveAs: Boolean(settings?.askSaveAs),
  });
}

async function collectCookiesForUrls(urls) {
  if (!chrome.cookies?.getAll) {
    return { cookies: [], cookieHeader: '' };
  }
  const seen = new Map();
  for (const rawUrl of urls) {
    if (!rawUrl || !/^https?:\/\//i.test(rawUrl)) continue;
    try {
      const list = await chrome.cookies.getAll({ url: rawUrl });
      for (const c of list || []) {
        const key = `${c.domain}|${c.path}|${c.name}`;
        if (!seen.has(key)) {
          seen.set(key, {
            domain: c.domain,
            path: c.path || '/',
            secure: Boolean(c.secure),
            expirationDate: c.expirationDate ? Math.floor(c.expirationDate) : 0,
            name: c.name,
            value: c.value,
          });
        }
      }
    } catch {
      // ignore cookie access error for unsupported URL
    }
  }
  const cookies = Array.from(seen.values());
  const cookieHeader = cookies.map((c) => `${c.name}=${c.value}`).join('; ');
  return { cookies, cookieHeader };
}

async function executeCompanionJob(job, settings) {
  const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
  const targetUrl = job.url.startsWith('blob:') && job.pageUrl ? job.pageUrl : job.url;

  const { cookies, cookieHeader } = await collectCookiesForUrls([targetUrl, job.pageUrl]);

  updateJob(job, { progress: 15, message: 'Đang gửi tác vụ tới Companion...' });
  const createRes = await fetch(`${baseUrl}/api/jobs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      url: targetUrl,
      page_url: job.pageUrl,
      referer: job.pageUrl,
      target_format: job.targetFormat,
      source_kind: job.sourceKind,
      quality: job.quality,
      video_quality: job.videoQuality || 'best',
      output_subdir: settings.groupByDomain !== false ? job.domain : '',
      filename_hint: job.baseName,
      cookies,
      cookie_header: cookieHeader,
    }),
  });

  const created = await createRes.json().catch(() => null);
  if (!createRes.ok || !created?.ok) {
    throw new Error(created?.error || `Companion HTTP ${createRes.status}`);
  }

  const remoteId = created.job_id;
  updateJob(job, { remoteJobId: remoteId });
  while (true) {
    if (job.cancelled) {
      throw new Error('Đã hủy tác vụ');
    }
    await new Promise((r) => setTimeout(r, 600));
    if (job.cancelled) {
      throw new Error('Đã hủy tác vụ');
    }
    const pollRes = await fetch(`${baseUrl}/api/jobs/${encodeURIComponent(remoteId)}`);
    if (!pollRes.ok) {
      throw new Error(`Mất kết nối Companion (HTTP ${pollRes.status})`);
    }
    const remote = await pollRes.json();
    updateJob(job, {
      progress: Math.max(15, Math.min(98, Number(remote.progress) || 50)),
      message: remote.message || 'Companion đang xử lý...',
      savedPath: remote.output_path || '',
    });

    if (remote.status === 'done') {
      updateJob(job, {
        savedPath: remote.output_path || '',
        ext: remote.output_ext || job.ext,
      });
      return;
    }
    if (remote.status === 'error' || remote.status === 'cancelled') {
      throw new Error(remote.error || 'Companion xử lý thất bại');
    }
  }
}

async function enqueueBatchZip({ items, pageUrl, targetFormat, tabId }) {
  if (!Array.isArray(items) || items.length === 0) {
    throw new Error('Chưa chọn mục nào để nén ZIP');
  }
  const settings = await getSettings();
  const domain = extractDomain(pageUrl || items[0]?.url || '');
  const zipName = `batch_${domain}_${Date.now().toString(36)}`;
  const relPath = buildRelativePath(settings, domain, zipName, 'zip');

  const job = {
    id: `job_${Date.now().toString(36)}_${++jobCounter}`,
    url: pageUrl || items[0]?.url,
    pageUrl: pageUrl || '',
    tabId: tabId || null,
    sourceKind: 'image',
    targetFormat: 'zip',
    engine: 'zip',
    engineReason: 'Đóng gói ZIP STORE (không nén lại)',
    domain,
    baseName: zipName,
    ext: 'zip',
    relativePath: relPath,
    status: 'running',
    progress: 15,
    message: `Đang đóng gói ${items.length} file vào ZIP...`,
    savedPath: '',
    error: '',
    createdAt: Date.now(),
    updatedAt: Date.now(),
  };

  jobs.unshift(job);
  jobMap.set(job.id, job);
  trimJobHistory();
  broadcastJobs();

  try {
    const prepared = items.map((item, index) => {
      const fmt = normalizeExt(targetFormat || 'original');
      const srcExt = guessExtensionFromUrl(item.url) || 'png';
      const ext = fmt === 'original' ? srcExt : fmt;
      const name = `${sanitizeFilename(deriveBaseName(item.url, 'item'), `item_${index + 1}`)}.${ext}`;
      return {
        url: item.url,
        filename: name,
        targetFormat: fmt,
        quality: settings.imageQuality,
      };
    });

    const res = await sendToOffscreen('BUILD_ZIP', { items: prepared });
    updateJob(job, { progress: 85, message: `Đã nén ${res.includedCount} file, đang lưu...` });
    await startChromeDownload({
      url: res.blobUrl,
      filename: relPath,
      blobUrlToTrack: res.blobUrl,
      saveAs: Boolean(settings?.askSaveAs),
    });
    updateJob(job, {
      status: 'done',
      progress: 100,
      message: res.failedCount
        ? `Hoàn tất (${res.includedCount} thành công, ${res.failedCount} lỗi)`
        : `Hoàn tất (${res.includedCount} file)`,
    });
    return { ok: true, job: { ...job } };
  } catch (err) {
    updateJob(job, {
      status: 'error',
      error: err?.message || String(err),
      message: `Lỗi ZIP: ${err?.message || err}`,
    });
    throw err;
  }
}

// -------------------- Context Menus --------------------

function setupContextMenus() {
  chrome.contextMenus.removeAll(() => {
    const menus = [
      { id: 'omni-root', title: 'OmniMedia Saver', contexts: ['image', 'video', 'audio', 'page', 'link'] },
      // Image / GIF
      { id: 'img-orig', parentId: 'omni-root', title: 'Ảnh/GIF → Tải file gốc', contexts: ['image'] },
      { id: 'img-png', parentId: 'omni-root', title: 'Ảnh/GIF → Lưu thành PNG', contexts: ['image'] },
      { id: 'img-jpg', parentId: 'omni-root', title: 'Ảnh/GIF → Lưu thành JPG', contexts: ['image'] },
      { id: 'img-webp', parentId: 'omni-root', title: 'Ảnh/GIF → Lưu thành WebP', contexts: ['image'] },
      { id: 'gif-mp4', parentId: 'omni-root', title: 'GIF → Chuyển thành Video MP4 (Companion)', contexts: ['image'] },
      { id: 'gif-zip', parentId: 'omni-root', title: 'GIF → Tách tất cả frame thành ZIP (Companion)', contexts: ['image'] },
      // Video / Audio
      { id: 'vid-mp4', parentId: 'omni-root', title: 'Video → Tải Video MP4', contexts: ['video', 'audio'] },
      { id: 'vid-mp3', parentId: 'omni-root', title: 'Video/Audio → Trích xuất MP3 (Companion)', contexts: ['video', 'audio'] },
      { id: 'vid-wav', parentId: 'omni-root', title: 'Video/Audio → Trích xuất WAV', contexts: ['video', 'audio'] },
      { id: 'vid-gif', parentId: 'omni-root', title: 'Video → Chuyển thành GIF (Companion)', contexts: ['video'] },
      { id: 'vid-png', parentId: 'omni-root', title: 'Video → Chụp khung hình thành PNG', contexts: ['video'] },
      // Page / Link
      { id: 'page-mp4', parentId: 'omni-root', title: 'Trang/Link này → Tải Video MP4 (Companion)', contexts: ['page', 'link'] },
      { id: 'page-mp3', parentId: 'omni-root', title: 'Trang/Link này → Tải Âm thanh MP3 (Companion)', contexts: ['page', 'link'] },
    ];
    for (const item of menus) {
      chrome.contextMenus.create(item, () => void chrome.runtime.lastError);
    }
  });
}

chrome.runtime.onInstalled.addListener(() => {
  setupContextMenus();
});

chrome.runtime.onStartup.addListener(() => {
  setupContextMenus();
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const tabId = tab?.id || null;
  const pageUrl = info.pageUrl || tab?.url || '';
  const srcUrl = info.srcUrl || info.linkUrl || pageUrl;
  const isGif = /\.gif(\?|#|$)/i.test(srcUrl);

  const actionMap = {
    'img-orig': { sourceKind: isGif ? 'gif' : 'image', targetFormat: 'original' },
    'img-png': { sourceKind: isGif ? 'gif' : 'image', targetFormat: 'png' },
    'img-jpg': { sourceKind: isGif ? 'gif' : 'image', targetFormat: 'jpg' },
    'img-webp': { sourceKind: isGif ? 'gif' : 'image', targetFormat: 'webp' },
    'gif-mp4': { sourceKind: 'gif', targetFormat: 'mp4', forceEngine: 'companion' },
    'gif-zip': { sourceKind: 'gif', targetFormat: 'frames_zip', forceEngine: 'companion' },
    'vid-mp4': { sourceKind: 'video', targetFormat: 'mp4' },
    'vid-mp3': { sourceKind: 'video', targetFormat: 'mp3' },
    'vid-wav': { sourceKind: 'video', targetFormat: 'wav' },
    'vid-gif': { sourceKind: 'video', targetFormat: 'gif' },
    'vid-png': { sourceKind: 'video', targetFormat: 'png' },
    'page-mp4': { sourceKind: 'video', targetFormat: 'mp4', isPageDownload: true, url: info.linkUrl || pageUrl },
    'page-mp3': { sourceKind: 'audio', targetFormat: 'mp3', isPageDownload: true, url: info.linkUrl || pageUrl },
  };

  const cfg = actionMap[info.menuItemId];
  if (!cfg) return;

  try {
    await enqueueJob({
      url: cfg.url || srcUrl,
      pageUrl,
      tabId,
      sourceKind: cfg.sourceKind,
      targetFormat: cfg.targetFormat,
      isPageDownload: Boolean(cfg.isPageDownload),
      forceEngine: cfg.forceEngine || null,
      filenameHint: tab?.title ? sanitizeFilename(tab.title) : undefined,
    });
  } catch (err) {
    if (tabId) {
      showToastOnTab(tabId, err?.message || String(err), 'error');
    }
  }
});

// -------------------- Tab Media Aggregation --------------------

async function getTabMedia(tabId) {
  let domItems = [];
  try {
    const res = await chrome.tabs.sendMessage(tabId, { type: 'SCAN_DOM_MEDIA' });
    if (res && Array.isArray(res.items)) {
      domItems = res.items;
    }
  } catch {
    // Content script may not be injected on restricted pages (chrome://, Web Store)
  }

  const netMap = tabNetMedia.get(tabId);
  const netItems = netMap ? Array.from(netMap.values()) : [];

  const merged = new Map();
  for (const item of domItems) {
    if (!item?.url) continue;
    merged.set(item.url, {
      ...item,
      source: item.source || 'DOM',
      ext: item.ext || guessExtensionFromUrl(item.url),
    });
  }
  for (const item of netItems) {
    if (!item?.url) continue;
    const existing = merged.get(item.url);
    if (existing) {
      existing.size = existing.size || item.size;
      existing.mime = existing.mime || item.mime;
      existing.source = 'DOM+NET';
    } else {
      merged.set(item.url, item);
    }
  }

  const priority = { stream: 0, video: 1, audio: 2, gif: 3, image: 4, unknown: 5 };
  return Array.from(merged.values()).sort((a, b) => {
    const pa = priority[a.kind] ?? 5;
    const pb = priority[b.kind] ?? 5;
    if (pa !== pb) return pa - pb;
    return (b.width || 0) * (b.height || 0) - (a.width || 0) * (a.height || 0);
  });
}

// -------------------- Message Router --------------------

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.target === 'offscreen') return false;

  (async () => {
    switch (message.type) {
      case 'GET_SETTINGS':
        return { ok: true, settings: await getSettings() };

      case 'SAVE_SETTINGS':
        return { ok: true, settings: await saveSettings(message.settings) };

      case 'GET_COMPANION_STATUS':
        return { ok: true, status: await checkCompanionStatus(Boolean(message.force)) };

      case 'GET_TAB_MEDIA': {
        const tabId = message.tabId ?? sender.tab?.id;
        if (!tabId) return { ok: false, error: 'Thiếu tabId' };
        const items = await getTabMedia(tabId);
        return { ok: true, items };
      }

      case 'ENQUEUE_JOB': {
        const req = {
          ...(message.payload || {}),
          tabId: message.payload?.tabId ?? sender.tab?.id ?? null,
        };
        const result = await enqueueJob(req);
        return { ok: true, ...result };
      }

      case 'ENQUEUE_BATCH_ZIP': {
        const res = await enqueueBatchZip({
          ...(message.payload || {}),
          tabId: message.payload?.tabId ?? sender.tab?.id ?? null,
        });
        return res;
      }

      case 'RETRY_JOB': {
        const old = jobMap.get(message.jobId);
        if (!old) return { ok: false, error: 'Không tìm thấy tác vụ' };
        const res = await enqueueJob({
          url: old.url,
          pageUrl: old.pageUrl,
          tabId: old.tabId,
          sourceKind: old.sourceKind,
          targetFormat: old.targetFormat,
          isPageDownload: old.isPageDownload,
          filenameHint: old.baseName,
          quality: old.quality,
          videoQuality: old.videoQuality,
        });
        return { ok: true, ...res };
      }

      case 'CLEAR_FINISHED_JOBS': {
        for (let i = jobs.length - 1; i >= 0; i--) {
          if (jobs[i].status === 'done' || jobs[i].status === 'error') {
            jobMap.delete(jobs[i].id);
            jobs.splice(i, 1);
          }
        }
        broadcastJobs();
        return { ok: true, jobs: getJobsSnapshot() };
      }

      case 'CANCEL_JOB': {
        const job = jobMap.get(message.jobId);
        if (!job) return { ok: false, error: 'Không tìm thấy tác vụ' };
        job.cancelled = true;
        if (job.remoteJobId) {
          const settings = await getSettings();
          const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
          await fetch(`${baseUrl}/api/jobs/${encodeURIComponent(job.remoteJobId)}/cancel`, {
            method: 'POST',
          }).catch(() => {});
        }
        updateJob(job, { status: 'error', error: 'Đã hủy', message: 'Đã hủy' });
        return { ok: true };
      }

      case 'GET_JOBS':
        return { ok: true, jobs: getJobsSnapshot() };

      case 'OPEN_COMPANION_FILE': {
        const settings = await getSettings();
        const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
        const res = await fetch(`${baseUrl}/api/open-file`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: message.path }),
        });
        const data = await res.json().catch(() => ({}));
        return { ok: res.ok && Boolean(data.ok), error: data.error };
      }

      case 'OPEN_OUTPUT_DIR': {
        const settings = await getSettings();
        const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
        const res = await fetch(`${baseUrl}/api/open-output-dir`, {
          method: 'POST',
        });
        const data = await res.json().catch(() => ({}));
        return { ok: res.ok && Boolean(data.ok), error: data.error };
      }

      case 'PICK_COMPANION_FOLDER': {
        const settings = await getSettings();
        const baseUrl = (settings.companionUrl || DEFAULT_SETTINGS.companionUrl).replace(/\/+$/, '');
        const res = await fetch(`${baseUrl}/api/pick-folder`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          return { ok: false, error: data.error || 'Không mở được hộp thoại chọn thư mục' };
        }
        if (!data.cancelled && data.output_dir) {
          const current = await getSettings();
          const next = { ...current, customOutputDir: data.output_dir };
          cachedSettings = next;
          await chrome.storage.local.set({ settings: next });
        }
        companionCache.ts = 0;
        return {
          ok: true,
          cancelled: Boolean(data.cancelled),
          output_dir: data.output_dir || '',
        };
      }

      default:
        return { ok: false, error: `Unknown message type: ${message.type}` };
    }
  })()
    .then(sendResponse)
    .catch((err) => {
      sendResponse({ ok: false, error: err?.message || String(err) });
    });

  return true;
});
