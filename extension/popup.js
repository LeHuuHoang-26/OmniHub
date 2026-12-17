import { deriveBaseName, extractDomain, formatBytes } from './shared/utils.js';

let activeTab = null;
let currentFilter = 'all';
let lastContentTab = 'all';
let mediaItems = [];
let jobsList = [];
let selectedUrls = new Set();
let companionStatus = { online: false, ffmpeg: false, ytdlp: false };
const seenErrorJobIds = new Set();

function checkNewJobErrors(jobs) {
  if (!Array.isArray(jobs)) return;
  for (const j of jobs) {
    if (j.status === 'error' && j.id && !seenErrorJobIds.has(j.id)) {
      seenErrorJobIds.add(j.id);
      showBanner(`Lỗi (${j.baseName}): ${j.error || j.message || 'Thất bại'}`, 8000);
      break;
    }
  }
}

const el = (id) => document.getElementById(id);

function showBanner(text, duration = 4500) {
  const banner = el('banner-msg');
  banner.textContent = text;
  banner.classList.remove('hidden');
  clearTimeout(showBanner._timer);
  showBanner._timer = setTimeout(() => banner.classList.add('hidden'), duration);
}

function sendBg(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(message, (res) => {
      resolve(res || { ok: false, error: chrome.runtime.lastError?.message || 'Lỗi kết nối background' });
    });
  });
}

function getFormatOptionsForItem(item) {
  const kind = item.kind || 'image';
  if (item.ext === 'ugoira') {
    return [
      { value: 'mp4', label: 'Video MP4' },
      { value: 'gif', label: 'Ảnh động GIF' },
      { value: 'webm', label: 'Video WebM' },
      { value: 'frames_zip', label: 'Tách Frame ZIP' },
      { value: 'png', label: 'Chụp Frame PNG' },
    ];
  }
  if (kind === 'video' || kind === 'stream') {
    return [
      { value: 'mp4', label: 'Video MP4' },
      { value: 'original', label: 'Gốc' },
      { value: 'mp3', label: 'Âm thanh MP3' },
      { value: 'wav', label: 'Âm thanh WAV' },
      { value: 'gif', label: 'Đổi sang GIF' },
      { value: 'png', label: 'Chụp Frame PNG' },
    ];
  }
  if (kind === 'audio') {
    return [
      { value: 'original', label: 'Gốc' },
      { value: 'mp3', label: 'MP3' },
      { value: 'wav', label: 'WAV' },
      { value: 'm4a', label: 'M4A' },
      { value: 'flac', label: 'FLAC' },
    ];
  }
  if (kind === 'gif') {
    return [
      { value: 'original', label: 'Gốc (GIF)' },
      { value: 'mp4', label: 'Video MP4' },
      { value: 'webm', label: 'Video WebM' },
      { value: 'png', label: 'Ảnh PNG' },
      { value: 'jpg', label: 'Ảnh JPG' },
      { value: 'webp', label: 'Ảnh WebP' },
      { value: 'frames_zip', label: 'Tách Frame ZIP' },
    ];
  }
  return [
    { value: 'original', label: 'Gốc' },
    { value: 'png', label: 'PNG' },
    { value: 'jpg', label: 'JPG' },
    { value: 'webp', label: 'WebP' },
  ];
}

function filteredMediaItems() {
  if (currentFilter === 'all') return mediaItems;
  if (currentFilter === 'video') {
    return mediaItems.filter((m) => m.kind === 'video' || m.kind === 'stream');
  }
  return mediaItems.filter((m) => m.kind === currentFilter);
}

function updateCounts() {
  const count = (fn) => mediaItems.filter(fn).length;
  el('count-all').textContent = String(mediaItems.length);
  el('count-image').textContent = String(count((m) => m.kind === 'image'));
  el('count-gif').textContent = String(count((m) => m.kind === 'gif'));
  el('count-video').textContent = String(count((m) => m.kind === 'video' || m.kind === 'stream'));
  el('count-audio').textContent = String(count((m) => m.kind === 'audio'));
  el('count-jobs').textContent = String(jobsList.length);
}

function updateBatchBar() {
  const bar = el('batch-bar');
  el('selected-count').textContent = String(selectedUrls.size);
  bar.classList.toggle('hidden', selectedUrls.size === 0);
}

function renderMediaList() {
  const list = el('media-list');
  list.innerHTML = '';
  const items = filteredMediaItems();

  if (items.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent =
      'Không phát hiện media trực tiếp phù hợp bộ lọc này. Với YouTube/TikTok/Facebook, hãy dùng nút MP4/MP3 ở thanh trên.';
    list.appendChild(empty);
    return;
  }

  for (const item of items) {
    const card = document.createElement('div');
    card.className = 'card';

    const chk = document.createElement('input');
    chk.type = 'checkbox';
    chk.checked = selectedUrls.has(item.url);
    chk.addEventListener('change', () => {
      if (chk.checked) selectedUrls.add(item.url);
      else selectedUrls.delete(item.url);
      updateBatchBar();
    });
    card.appendChild(chk);

    // Thumbnail
    if (item.kind === 'image' || item.kind === 'gif') {
      const img = document.createElement('img');
      img.className = 'thumb';
      img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer';
      img.onerror = () => {
        img.replaceWith(makePlaceholderThumb(item.kind));
      };
      card.appendChild(img);
      img.src = item.url;
    } else if (item.poster) {
      const img = document.createElement('img');
      img.className = 'thumb';
      img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer';
      img.onerror = () => {
        img.replaceWith(makePlaceholderThumb(item.kind));
      };
      card.appendChild(img);
      img.src = item.poster;
    } else {
      card.appendChild(makePlaceholderThumb(item.kind));
    }

    // Info
    const info = document.createElement('div');
    info.className = 'card-info';

    const title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = item.title || deriveBaseName(item.url, item.kind);
    title.title = item.url;
    info.appendChild(title);

    const meta = document.createElement('div');
    meta.className = 'card-meta';

    const tag = document.createElement('span');
    tag.className = `kind-tag ${item.kind}`;
    tag.textContent = item.kind === 'stream' ? 'HLS' : (item.ext || item.kind).toUpperCase();
    meta.appendChild(tag);

    if (item.width && item.height) {
      const dim = document.createElement('span');
      dim.textContent = `${item.width}×${item.height}`;
      meta.appendChild(dim);
    }
    if (item.size) {
      const sz = document.createElement('span');
      sz.textContent = formatBytes(item.size);
      meta.appendChild(sz);
    }
    const srcTag = document.createElement('span');
    srcTag.textContent = item.source || 'DOM';
    meta.appendChild(srcTag);

    info.appendChild(meta);
    card.appendChild(info);

    // Actions
    const actions = document.createElement('div');
    actions.className = 'card-actions';

    const select = document.createElement('select');
    select.className = 'item-fmt';
    for (const opt of getFormatOptionsForItem(item)) {
      const o = document.createElement('option');
      o.value = opt.value;
      o.textContent = opt.label;
      select.appendChild(o);
    }

    const dlBtn = document.createElement('button');
    dlBtn.className = 'dl-btn';
    dlBtn.textContent = 'Tải';
    dlBtn.addEventListener('click', async () => {
      dlBtn.disabled = true;
      dlBtn.textContent = '...';
      try {
        const res = await sendBg({
          type: 'ENQUEUE_JOB',
          payload: {
            url: item.url,
            pageUrl: activeTab?.url || '',
            tabId: activeTab?.id,
            sourceKind: item.kind,
            targetFormat: select.value,
            isPageDownload: Boolean(item.isPageDownload),
            filenameHint: item.title || undefined,
          },
        });
        if (!res.ok) {
          showBanner(res.error || 'Không thể tải mục này', 8000);
          dlBtn.textContent = 'Tải';
        } else {
          dlBtn.textContent = '✓';
          setTimeout(() => {
            dlBtn.textContent = 'Tải';
          }, 1200);
        }
      } finally {
        dlBtn.disabled = false;
      }
    });

    actions.appendChild(select);
    actions.appendChild(dlBtn);
    card.appendChild(actions);
    list.appendChild(card);
  }
}

function makePlaceholderThumb(kind) {
  const div = document.createElement('div');
  div.className = 'thumb';
  div.textContent = kind === 'audio' ? '🎵' : kind === 'video' || kind === 'stream' ? '🎬' : '🖼';
  return div;
}

function renderJobsList() {
  const list = el('jobs-list');
  list.innerHTML = '';
  if (jobsList.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = 'Chưa có tác vụ tải nào.';
    list.appendChild(empty);
    return;
  }

  for (const job of jobsList) {
    const card = document.createElement('div');
    card.className = 'job-card';

    const top = document.createElement('div');
    top.className = 'job-top';
    const name = document.createElement('span');
    name.className = 'job-name';
    name.textContent = `${job.baseName}.${job.ext}`;
    name.title = job.url;

    const eng = document.createElement('span');
    eng.className = 'engine-pill';
    eng.textContent = job.engine;
    eng.title = job.engineReason || '';

    top.appendChild(name);
    top.appendChild(eng);
    card.appendChild(top);

    const track = document.createElement('div');
    track.className = 'progress-track';
    const fill = document.createElement('div');
    fill.className = `progress-fill ${job.status}`;
    fill.style.width = `${Math.max(4, Math.min(100, job.progress || 0))}%`;
    track.appendChild(fill);
    card.appendChild(track);

    const bottom = document.createElement('div');
    bottom.className = 'job-bottom';
    const msg = document.createElement('span');
    msg.textContent = job.error ? job.error : job.message || job.status;
    bottom.appendChild(msg);

    if (job.status === 'running' || job.status === 'queued') {
      const cancelBtn = document.createElement('button');
      cancelBtn.className = 'small-btn';
      cancelBtn.textContent = 'Hủy';
      cancelBtn.addEventListener('click', async () => {
        cancelBtn.disabled = true;
        const res = await sendBg({ type: 'CANCEL_JOB', jobId: job.id });
        if (!res.ok) showBanner(res.error || 'Không hủy được tác vụ');
      });
      bottom.appendChild(cancelBtn);
    } else if (job.status === 'done' && job.savedPath) {
      const openBtn = document.createElement('button');
      openBtn.className = 'small-btn accent';
      openBtn.textContent = 'Mở thư mục';
      openBtn.addEventListener('click', async () => {
        const res = await sendBg({ type: 'OPEN_COMPANION_FILE', path: job.savedPath });
        if (!res.ok) showBanner(res.error || 'Không mở được file');
      });
      bottom.appendChild(openBtn);
    } else if (job.status === 'error') {
      const retryBtn = document.createElement('button');
      retryBtn.className = 'small-btn';
      retryBtn.textContent = 'Thử lại';
      retryBtn.addEventListener('click', async () => {
        const res = await sendBg({ type: 'RETRY_JOB', jobId: job.id });
        if (!res.ok) showBanner(res.error || 'Thử lại thất bại');
      });
      bottom.appendChild(retryBtn);
    }

    card.appendChild(bottom);
    list.appendChild(card);
  }
}

function updateCompanionPill(status) {
  companionStatus = status || { online: false };
  const pill = el('companion-pill');
  if (companionStatus.online && companionStatus.deno === false) {
    pill.className = 'pill offline';
    pill.textContent = '● Bản cũ (cần restart)';
    pill.title = 'Companion đang chạy bản cũ chưa có Pixiv Ugoira & Deno — hãy chạy lại start_companion.bat';
  } else if (companionStatus.online) {
    pill.className = 'pill online';
    const tools = [
      companionStatus.ytdlp ? 'yt-dlp' : null,
      companionStatus.ffmpeg ? 'ffmpeg' : null,
    ]
      .filter(Boolean)
      .join('+');
    pill.textContent = tools ? `● Online (${tools})` : '● Online';
    pill.title = `Companion đang chạy (${tools || 'OK'}) — Phiên bản yt-dlp: ${companionStatus.ytdlpVersion || 'N/A'}`;
  } else {
    pill.className = 'pill offline';
    pill.textContent = '● Offline';
    pill.title = 'Companion Server đang tắt — Chạy start_companion.bat để tải MXH & convert Video/GIF';
  }
  const openDirBtn = el('open-output-dir-btn');
  if (openDirBtn) {
    openDirBtn.title = companionStatus.outputDir
      ? `Mở thư mục: ${companionStatus.outputDir}`
      : 'Mở thư mục Downloads\\OmniMediaSaver';
  }
  const customInput = el('set-custom-dir');
  if (customInput && !customInput.value && companionStatus.outputDir) {
    customInput.placeholder = companionStatus.outputDir;
  }
}

function switchTab(tabName) {
  const isSettings = tabName === 'settings';
  const isJobs = tabName === 'jobs';

  if (!isSettings) {
    lastContentTab = tabName;
  }

  document.querySelectorAll('.tab').forEach((btn) => {
    btn.classList.toggle('active', !isSettings && btn.dataset.tab === tabName);
  });
  el('settings-btn').classList.toggle('active', isSettings);

  el('media-view').classList.toggle('hidden', isJobs || isSettings);
  el('jobs-view').classList.toggle('hidden', !isJobs);
  el('settings-view').classList.toggle('hidden', !isSettings);

  if (!isJobs && !isSettings) {
    currentFilter = tabName;
    renderMediaList();
  } else if (isJobs) {
    renderJobsList();
  }
}

async function refreshTabMedia() {
  if (!activeTab?.id) return;
  const res = await sendBg({ type: 'GET_TAB_MEDIA', tabId: activeTab.id });
  if (res.ok && Array.isArray(res.items)) {
    mediaItems = res.items;
    updateCounts();
    renderMediaList();
  }
}

async function loadSettingsForm() {
  const res = await sendBg({ type: 'GET_SETTINGS' });
  if (!res.ok) return;
  const s = res.settings;
  el('set-companion-url').value = s.companionUrl || 'http://127.0.0.1:17892';
  el('set-custom-dir').value = s.customOutputDir || companionStatus.outputDir || '';
  el('set-output-subdir').value = s.outputSubdir || 'OmniMediaSaver';
  el('set-ask-save-as').checked = Boolean(s.askSaveAs);
  el('set-use-custom-all').checked = s.useCustomDirForAll !== false;
  el('set-video-quality').value = s.videoQuality || 'best';
  const qPct = Math.round((s.imageQuality ?? 0.92) * 100);
  el('set-image-quality').value = String(qPct);
  el('quality-val').textContent = `${qPct}%`;
  el('set-max-downloads').value = String(s.maxConcurrentDownloads || 4);
  el('set-group-domain').checked = s.groupByDomain !== false;
  el('set-hover-btn').checked = s.showHoverButton !== false;
}

async function init() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  activeTab = tabs[0] || null;
  if (activeTab) {
    el('page-domain').textContent = extractDomain(activeTab.url || '');
    el('page-title').textContent = activeTab.title || activeTab.url || 'Tab hiện tại';
  }

  // Tab navigation
  el('tabs').addEventListener('click', (e) => {
    const btn = e.target.closest('.tab');
    if (btn) switchTab(btn.dataset.tab);
  });

  // Settings gear toggle
  el('settings-btn').addEventListener('click', () => {
    const isCurrentlySettings = !el('settings-view').classList.contains('hidden');
    switchTab(isCurrentlySettings ? lastContentTab : 'settings');
  });

  // Page-level quick downloads (YouTube/TikTok/FB/X/etc.)
  document.querySelectorAll('[data-page-fmt]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      if (!activeTab?.url) return;
      const fmt = btn.dataset.pageFmt;
      const res = await sendBg({
        type: 'ENQUEUE_JOB',
        payload: {
          url: activeTab.url,
          pageUrl: activeTab.url,
          tabId: activeTab.id,
          sourceKind: fmt === 'mp3' || fmt === 'wav' ? 'audio' : 'video',
          targetFormat: fmt,
          isPageDownload: true,
          filenameHint: activeTab.title || undefined,
        },
      });
      if (!res.ok) {
        showBanner(res.error || 'Không thể tải từ trang này');
      } else {
        switchTab('jobs');
      }
    });
  });

  // Select all & batch actions
  el('select-all-chk').addEventListener('change', (e) => {
    const items = filteredMediaItems();
    if (e.target.checked) {
      items.forEach((m) => selectedUrls.add(m.url));
    } else {
      items.forEach((m) => selectedUrls.delete(m.url));
    }
    updateBatchBar();
    renderMediaList();
  });

  el('batch-single-btn').addEventListener('click', async () => {
    const targetFormat = el('batch-fmt').value;
    const selected = mediaItems.filter((m) => selectedUrls.has(m.url));
    for (const item of selected) {
      await sendBg({
        type: 'ENQUEUE_JOB',
        payload: {
          url: item.url,
          pageUrl: activeTab?.url || '',
          tabId: activeTab?.id,
          sourceKind: item.kind,
          targetFormat,
          filenameHint: item.title || undefined,
        },
      });
    }
    selectedUrls.clear();
    el('select-all-chk').checked = false;
    updateBatchBar();
    switchTab('jobs');
  });

  el('batch-zip-btn').addEventListener('click', async () => {
    const targetFormat = el('batch-fmt').value;
    const selected = mediaItems.filter((m) => selectedUrls.has(m.url));
    const res = await sendBg({
      type: 'ENQUEUE_BATCH_ZIP',
      payload: {
        items: selected,
        pageUrl: activeTab?.url || '',
        tabId: activeTab?.id,
        targetFormat,
      },
    });
    if (!res.ok) showBanner(res.error || 'Lỗi tạo file ZIP');
    selectedUrls.clear();
    el('select-all-chk').checked = false;
    updateBatchBar();
    switchTab('jobs');
  });

  el('rescan-btn').addEventListener('click', async () => {
    await refreshTabMedia();
    const comp = await sendBg({ type: 'GET_COMPANION_STATUS', force: true });
    if (comp.ok) updateCompanionPill(comp.status);
  });

  el('open-output-dir-btn').addEventListener('click', async () => {
    const res = await sendBg({ type: 'OPEN_OUTPUT_DIR' });
    if (!res.ok) showBanner(res.error || 'Companion chưa chạy — file Companion lưu tại Downloads\\OmniMediaSaver');
  });

  el('clear-jobs-btn').addEventListener('click', async () => {
    const res = await sendBg({ type: 'CLEAR_FINISHED_JOBS' });
    if (res.ok) {
      jobsList = res.jobs || [];
      updateCounts();
      renderJobsList();
    }
  });

  // Settings form
  el('set-image-quality').addEventListener('input', (e) => {
    el('quality-val').textContent = `${e.target.value}%`;
  });

  el('pick-dir-btn').addEventListener('click', async () => {
    const btn = el('pick-dir-btn');
    btn.disabled = true;
    const prevText = btn.textContent;
    btn.textContent = '...';
    el('settings-msg').textContent = 'Đang mở hộp thoại chọn thư mục...';
    try {
      const res = await sendBg({ type: 'PICK_COMPANION_FOLDER' });
      if (!res.ok) {
        el('settings-msg').textContent = res.error || 'Không mở được hộp thoại chọn thư mục';
      } else if (!res.cancelled && res.output_dir) {
        el('set-custom-dir').value = res.output_dir;
        el('settings-msg').textContent = `Đã chọn: ${res.output_dir}`;
        const comp = await sendBg({ type: 'GET_COMPANION_STATUS', force: true });
        if (comp.ok) updateCompanionPill(comp.status);
      } else {
        el('settings-msg').textContent = '';
      }
    } finally {
      btn.disabled = false;
      btn.textContent = prevText;
    }
  });

  el('test-companion-btn').addEventListener('click', async () => {
    const url = el('set-companion-url').value.trim();
    await sendBg({ type: 'SAVE_SETTINGS', settings: { companionUrl: url } });
    const comp = await sendBg({ type: 'GET_COMPANION_STATUS', force: true });
    updateCompanionPill(comp.status);
    el('settings-msg').textContent = comp.status?.online
      ? `Kết nối thành công! (yt-dlp: ${comp.status.ytdlpVersion || 'OK'})`
      : 'Không kết nối được Companion Server. Hãy chạy start_companion.bat.';
  });

  el('settings-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const res = await sendBg({
      type: 'SAVE_SETTINGS',
      settings: {
        companionUrl: el('set-companion-url').value.trim(),
        customOutputDir: el('set-custom-dir').value.trim(),
        outputSubdir: el('set-output-subdir').value.trim() || 'OmniMediaSaver',
        askSaveAs: el('set-ask-save-as').checked,
        useCustomDirForAll: el('set-use-custom-all').checked,
        videoQuality: el('set-video-quality').value,
        imageQuality: Number(el('set-image-quality').value) / 100,
        maxConcurrentDownloads: Math.max(1, Math.min(10, Number(el('set-max-downloads').value) || 4)),
        groupByDomain: el('set-group-domain').checked,
        showHoverButton: el('set-hover-btn').checked,
      },
    });
    if (res.ok) {
      el('settings-msg').textContent = 'Đã lưu cài đặt!';
      const comp = await sendBg({ type: 'GET_COMPANION_STATUS', force: true });
      if (comp.ok) updateCompanionPill(comp.status);
      setTimeout(() => (el('settings-msg').textContent = ''), 2500);
    } else {
      el('settings-msg').textContent = res.error || 'Lỗi lưu cài đặt';
      showBanner(res.error || 'Lỗi lưu cài đặt', 6000);
    }
  });

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg?.type === 'JOBS_UPDATED') {
      jobsList = msg.jobs || [];
      updateCounts();
      checkNewJobErrors(jobsList);
      if (!el('jobs-view').classList.contains('hidden')) {
        renderJobsList();
      }
    }
  });

  const [compRes, jobsRes] = await Promise.all([
    sendBg({ type: 'GET_COMPANION_STATUS', force: true }),
    sendBg({ type: 'GET_JOBS' }),
    loadSettingsForm(),
    refreshTabMedia(),
  ]);
  if (compRes.ok) updateCompanionPill(compRes.status);
  if (jobsRes.ok) {
    jobsList = jobsRes.jobs || [];
    updateCounts();
    checkNewJobErrors(jobsList);
  }
}

init();
