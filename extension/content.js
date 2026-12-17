(() => {
  if (window.__omniMediaSaverLoaded) return;
  window.__omniMediaSaverLoaded = true;

  let showHoverButton = true;
  let hoverHost = null;
  let hoverShadow = null;
  let activeMediaEl = null;
  let hideTimer = null;
  let menuOpen = false;

  let toastHost = null;
  let toastShadow = null;

  // Load initial hover setting and listen to storage updates
  chrome.storage.local.get('settings', (res) => {
    if (res?.settings && typeof res.settings.showHoverButton === 'boolean') {
      showHoverButton = res.settings.showHoverButton;
    }
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area === 'local' && changes.settings?.newValue) {
      const val = changes.settings.newValue;
      if (typeof val.showHoverButton === 'boolean') {
        showHoverButton = val.showHoverButton;
        if (!showHoverButton) hideHoverOverlay();
      }
    }
  });

  // -------------------- Helpers --------------------

  function resolveUrl(raw) {
    if (!raw || typeof raw !== 'string') return '';
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith('javascript:')) return '';
    try {
      return new URL(trimmed, location.href).href;
    } catch {
      return '';
    }
  }

  function inferKindFromUrl(url, fallback = 'image') {
    if (!url) return fallback;
    const lower = url.toLowerCase();
    if (/\.m3u8(\?|#|$)|\.mpd(\?|#|$)/.test(lower)) return 'stream';
    if (/\.gif(\?|#|$)|image\/gif/.test(lower)) return 'gif';
    if (/\.(mp4|webm|mov|mkv|m4v|ogv)(\?|#|$)|video\//.test(lower)) return 'video';
    if (/\.(mp3|m4a|wav|flac|ogg|opus|aac)(\?|#|$)|audio\//.test(lower)) return 'audio';
    return fallback;
  }

  function isPixivArtworkPage() {
    return (
      /(?:^|\.)pixiv\.net$/i.test(location.hostname) &&
      /\/artworks\/\d+/.test(location.pathname)
    );
  }

  // -------------------- DOM Media Scanner --------------------

  function scanDomMedia() {
    const items = new Map();

    const addItem = (item) => {
      if (!item.url) return;
      const existing = items.get(item.url);
      if (existing) {
        existing.width = existing.width || item.width;
        existing.height = existing.height || item.height;
        existing.poster = existing.poster || item.poster;
        return;
      }
      items.set(item.url, item);
    };

    // 0. Pixiv Ugoira <canvas> player
    if (isPixivArtworkPage()) {
      for (const canvas of document.querySelectorAll('canvas')) {
        const rect = canvas.getBoundingClientRect();
        if (rect.width >= 150 && rect.height >= 150) {
          addItem({
            url: location.href,
            kind: 'video',
            ext: 'ugoira',
            width: canvas.width || Math.round(rect.width),
            height: canvas.height || Math.round(rect.height),
            title: document.title || 'Pixiv Ugoira',
            source: 'UGOIRA',
            isPageDownload: true,
          });
          break;
        }
      }
    }

    // 1. <img> and <picture>
    document.querySelectorAll('img').forEach((img) => {
      const url = resolveUrl(img.currentSrc || img.src || img.getAttribute('data-src'));
      if (!url) return;
      const rect = img.getBoundingClientRect();
      const w = img.naturalWidth || Math.round(rect.width) || 0;
      const h = img.naturalHeight || Math.round(rect.height) || 0;
      const kind = inferKindFromUrl(url, 'image');
      if (kind !== 'gif' && w > 0 && h > 0 && w < 48 && h < 48) return;
      addItem({
        url,
        kind,
        width: w,
        height: h,
        title: img.alt || '',
        source: 'DOM',
      });
    });

    // 2. <video> and nested <source>
    document.querySelectorAll('video').forEach((video) => {
      const poster = resolveUrl(video.poster);
      const src = resolveUrl(video.currentSrc || video.src);
      const w = video.videoWidth || Math.round(video.getBoundingClientRect().width) || 0;
      const h = video.videoHeight || Math.round(video.getBoundingClientRect().height) || 0;
      const duration = Number.isFinite(video.duration) ? Math.round(video.duration) : 0;

      if (src) {
        addItem({
          url: src,
          kind: inferKindFromUrl(src, 'video'),
          width: w,
          height: h,
          duration,
          poster,
          source: 'DOM',
        });
      }

      video.querySelectorAll('source').forEach((sourceEl) => {
        const sUrl = resolveUrl(sourceEl.src);
        if (!sUrl) return;
        addItem({
          url: sUrl,
          kind: inferKindFromUrl(sUrl, 'video'),
          width: w,
          height: h,
          duration,
          poster,
          source: 'DOM',
        });
      });
    });

    // 3. <audio> and nested <source>
    document.querySelectorAll('audio').forEach((audio) => {
      const src = resolveUrl(audio.currentSrc || audio.src);
      if (src) {
        addItem({
          url: src,
          kind: inferKindFromUrl(src, 'audio'),
          duration: Number.isFinite(audio.duration) ? Math.round(audio.duration) : 0,
          source: 'DOM',
        });
      }
      audio.querySelectorAll('source').forEach((sourceEl) => {
        const sUrl = resolveUrl(sourceEl.src);
        if (!sUrl) return;
        addItem({
          url: sUrl,
          kind: inferKindFromUrl(sUrl, 'audio'),
          source: 'DOM',
        });
      });
    });

    // 4. CSS background images on visible elements
    const allEls = document.querySelectorAll('div, section, figure, a, span, article');
    let bgChecked = 0;
    for (const el of allEls) {
      if (bgChecked > 400) break;
      const rect = el.getBoundingClientRect();
      if (rect.width < 96 || rect.height < 96) continue;
      bgChecked++;
      const bg = getComputedStyle(el).backgroundImage;
      if (!bg || bg === 'none' || !bg.includes('url(')) continue;
      const match = /url\(["']?([^"')]+)["']?\)/.exec(bg);
      if (!match) continue;
      const url = resolveUrl(match[1]);
      if (!url || url.startsWith('data:image/svg+xml')) continue;
      addItem({
        url,
        kind: inferKindFromUrl(url, 'image'),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
        source: 'DOM',
      });
    }

    return Array.from(items.values());
  }

  // -------------------- Video Frame Capture --------------------

  function captureVideoFrame(videoUrl, targetFormat = 'png', quality = 0.92) {
    const videos = Array.from(document.querySelectorAll('video'));
    const targetVideo =
      videos.find((v) => resolveUrl(v.currentSrc || v.src) === videoUrl) ||
      videos.find((v) => v.videoWidth > 0 && v.videoHeight > 0);

    if (!targetVideo || !targetVideo.videoWidth || !targetVideo.videoHeight) {
      return { ok: false, error: 'Không tìm thấy khung hình video đang phát trên trang' };
    }

    try {
      const canvas = document.createElement('canvas');
      canvas.width = targetVideo.videoWidth;
      canvas.height = targetVideo.videoHeight;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(targetVideo, 0, 0, canvas.width, canvas.height);

      const mimeMap = {
        png: 'image/png',
        jpg: 'image/jpeg',
        jpeg: 'image/jpeg',
        webp: 'image/webp',
      };
      const mime = mimeMap[(targetFormat || 'png').toLowerCase()] || 'image/png';
      const dataUrl = canvas.toDataURL(mime, quality);
      return { ok: true, dataUrl, width: canvas.width, height: canvas.height };
    } catch (err) {
      if (err && (err.name === 'SecurityError' || /tainted/i.test(err.message))) {
        return { ok: false, tainted: true, error: 'Canvas bị chặn CORS' };
      }
      return { ok: false, error: err?.message || String(err) };
    }
  }

  // -------------------- Shadow DOM Hover Pill --------------------

  function ensureHoverHost() {
    if (hoverHost) return;
    hoverHost = document.createElement('div');
    hoverHost.id = 'omnimedia-hover-host';
    hoverHost.style.cssText =
      'position:fixed;z-index:2147483646;pointer-events:auto;display:none;top:0;left:0;';
    hoverShadow = hoverHost.attachShadow({ mode: 'open' });
    hoverShadow.innerHTML = `
      <style>
        .pill-wrap {
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
          position: relative;
          display: inline-flex;
          align-items: center;
          gap: 4px;
          background: rgba(15, 23, 42, 0.9);
          backdrop-filter: blur(8px);
          color: #f8fafc;
          border: 1px solid rgba(148, 163, 184, 0.3);
          border-radius: 999px;
          padding: 4px 8px;
          box-shadow: 0 6px 18px rgba(0,0,0,0.35);
          font-size: 12px;
          user-select: none;
        }
        button {
          border: none;
          background: transparent;
          color: #f8fafc;
          cursor: pointer;
          font-size: 12px;
          font-weight: 600;
          padding: 2px 6px;
          border-radius: 999px;
          display: inline-flex;
          align-items: center;
          gap: 4px;
        }
        button:hover {
          background: rgba(56, 189, 248, 0.25);
        }
        .menu {
          position: absolute;
          top: calc(100% + 6px);
          right: 0;
          min-width: 150px;
          background: rgba(15, 23, 42, 0.97);
          border: 1px solid rgba(148, 163, 184, 0.28);
          border-radius: 10px;
          padding: 4px;
          box-shadow: 0 12px 28px rgba(0,0,0,0.45);
          display: none;
          flex-direction: column;
          gap: 2px;
        }
        .menu.open {
          display: flex;
        }
        .menu-item {
          width: 100%;
          text-align: left;
          justify-content: flex-start;
          border-radius: 6px;
          padding: 6px 9px;
          font-weight: 500;
        }
        .menu-item:hover {
          background: rgba(56, 189, 248, 0.22);
        }
      </style>
      <div class="pill-wrap">
        <button class="main-btn" title="Tải nhanh">⬇ Lưu</button>
        <button class="more-btn" title="Định dạng khác">▾</button>
        <div class="menu"></div>
      </div>
    `;

    const mainBtn = hoverShadow.querySelector('.main-btn');
    const moreBtn = hoverShadow.querySelector('.more-btn');
    const menuEl = hoverShadow.querySelector('.menu');

    hoverHost.addEventListener('mouseenter', () => {
      clearTimeout(hideTimer);
    });
    hoverHost.addEventListener('mouseleave', () => {
      menuOpen = false;
      menuEl.classList.remove('open');
      scheduleHideHover();
    });

    mainBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!activeMediaEl) return;
      const isUgoiraCanvas = activeMediaEl.tagName === 'CANVAS' && isPixivArtworkPage();
      const defaultFmt = activeMediaEl.tagName === 'VIDEO' || isUgoiraCanvas ? 'mp4' : 'original';
      triggerQuickDownload(activeMediaEl, defaultFmt);
    });

    moreBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      menuOpen = !menuOpen;
      menuEl.classList.toggle('open', menuOpen);
    });

    document.documentElement.appendChild(hoverHost);
  }

  function triggerQuickDownload(el, targetFormat) {
    const isUgoiraCanvas = el.tagName === 'CANVAS' && isPixivArtworkPage();
    const url = isUgoiraCanvas ? location.href : resolveUrl(el.currentSrc || el.src);
    if (!url) return;
    const isVideo = el.tagName === 'VIDEO' || isUgoiraCanvas;
    const sourceKind = isVideo ? 'video' : inferKindFromUrl(url, 'image');
    chrome.runtime.sendMessage(
      {
        type: 'ENQUEUE_JOB',
        payload: {
          url,
          pageUrl: location.href,
          sourceKind,
          targetFormat,
          isPageDownload: isUgoiraCanvas,
          filenameHint: document.title || undefined,
        },
      },
      (res) => {
        if (res && !res.ok && res.error) {
          showToast(res.error, 'error');
        }
      }
    );
  }

  function populateHoverMenu(el) {
    const menuEl = hoverShadow.querySelector('.menu');
    menuEl.innerHTML = '';
    const isUgoiraCanvas = el.tagName === 'CANVAS' && isPixivArtworkPage();
    const isVideo = el.tagName === 'VIDEO';
    const url = isUgoiraCanvas ? location.href : resolveUrl(el.currentSrc || el.src);
    const kind = isUgoiraCanvas ? 'ugoira' : isVideo ? 'video' : inferKindFromUrl(url, 'image');

    const options =
      kind === 'ugoira'
        ? [
            { label: 'Video MP4', fmt: 'mp4' },
            { label: 'Ảnh động GIF', fmt: 'gif' },
            { label: 'Video WebM', fmt: 'webm' },
            { label: 'Tách Frame ZIP', fmt: 'frames_zip' },
            { label: 'Chụp Frame PNG', fmt: 'png' },
          ]
        : kind === 'video'
          ? [
              { label: 'Video MP4', fmt: 'mp4' },
              { label: 'Âm thanh MP3', fmt: 'mp3' },
              { label: 'Âm thanh WAV', fmt: 'wav' },
              { label: 'Chuyển GIF', fmt: 'gif' },
              { label: 'Chụp Frame PNG', fmt: 'png' },
            ]
          : kind === 'gif'
            ? [
                { label: 'Tải gốc (GIF)', fmt: 'original' },
                { label: 'Đổi Video MP4', fmt: 'mp4' },
                { label: 'Frame PNG', fmt: 'png' },
                { label: 'Frame JPG', fmt: 'jpg' },
                { label: 'Tách tất cả frame (ZIP)', fmt: 'frames_zip' },
              ]
            : [
                { label: 'Tải gốc', fmt: 'original' },
                { label: 'Lưu PNG', fmt: 'png' },
                { label: 'Lưu JPG', fmt: 'jpg' },
                { label: 'Lưu WebP', fmt: 'webp' },
              ];

    for (const opt of options) {
      const btn = document.createElement('button');
      btn.className = 'menu-item';
      btn.textContent = opt.label;
      btn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        menuOpen = false;
        menuEl.classList.remove('open');
        triggerQuickDownload(el, opt.fmt);
      });
      menuEl.appendChild(btn);
    }
  }

  function showHoverOverlay(el) {
    if (!showHoverButton) return;
    const rect = el.getBoundingClientRect();
    if (rect.width < 160 || rect.height < 160) return;

    ensureHoverHost();
    clearTimeout(hideTimer);
    activeMediaEl = el;
    menuOpen = false;
    hoverShadow.querySelector('.menu').classList.remove('open');
    populateHoverMenu(el);

    const top = Math.max(8, Math.min(window.innerHeight - 40, rect.top + 8));
    const left = Math.max(8, Math.min(window.innerWidth - 115, rect.right - 108));
    hoverHost.style.top = `${Math.round(top)}px`;
    hoverHost.style.left = `${Math.round(left)}px`;
    hoverHost.style.display = 'block';
  }

  function hideHoverOverlay() {
    if (hoverHost) {
      hoverHost.style.display = 'none';
    }
    activeMediaEl = null;
    menuOpen = false;
  }

  function scheduleHideHover() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (!menuOpen) hideHoverOverlay();
    }, 320);
  }

  document.addEventListener(
    'mouseover',
    (e) => {
      if (!showHoverButton) return;
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (target === hoverHost) return;
      const media = target.closest('img, video, canvas');
      if (media) {
        if (media.tagName === 'CANVAS') {
          if (isPixivArtworkPage()) showHoverOverlay(media);
        } else {
          const src = resolveUrl(media.currentSrc || media.src);
          if (src) showHoverOverlay(media);
        }
      } else if (activeMediaEl && !hoverHost?.contains(target)) {
        scheduleHideHover();
      }
    },
    { passive: true }
  );

  // -------------------- Shadow DOM Toast --------------------

  function ensureToastHost() {
    if (toastHost) return;
    toastHost = document.createElement('div');
    toastHost.id = 'omnimedia-toast-host';
    toastHost.style.cssText =
      'position:fixed;bottom:16px;right:16px;z-index:2147483647;display:flex;flex-direction:column;gap:8px;pointer-events:none;';
    toastShadow = toastHost.attachShadow({ mode: 'open' });
    toastShadow.innerHTML = `
      <style>
        .toast {
          font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
          font-size: 12.5px;
          color: #f8fafc;
          background: rgba(15, 23, 42, 0.94);
          border-left: 3px solid #38bdf8;
          padding: 9px 13px;
          border-radius: 8px;
          box-shadow: 0 8px 24px rgba(0,0,0,0.35);
          max-width: 310px;
          word-break: break-word;
          opacity: 0;
          transform: translateY(8px);
          transition: opacity 0.18s ease, transform 0.18s ease;
        }
        .toast.show { opacity: 1; transform: translateY(0); }
        .toast.success { border-left-color: #22c55e; }
        .toast.error { border-left-color: #ef4444; }
      </style>
      <div class="stack"></div>
    `;
    document.documentElement.appendChild(toastHost);
  }

  function showToast(message, variant = 'info') {
    if (!document.documentElement) return;
    ensureToastHost();
    const stack = toastShadow.querySelector('.stack');
    const el = document.createElement('div');
    el.className = `toast ${variant}`;
    el.textContent = message;
    stack.appendChild(el);
    requestAnimationFrame(() => el.classList.add('show'));
    setTimeout(() => {
      el.classList.remove('show');
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  // -------------------- Message Listener --------------------

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message) return false;
    if (message.type === 'SCAN_DOM_MEDIA') {
      sendResponse({ ok: true, items: scanDomMedia() });
      return false;
    }
    if (message.type === 'CAPTURE_VIDEO_FRAME') {
      sendResponse(captureVideoFrame(message.url, message.targetFormat, message.quality));
      return false;
    }
    if (message.type === 'SHOW_TOAST') {
      showToast(message.message, message.variant || 'info');
      sendResponse({ ok: true });
      return false;
    }
    return false;
  });
})();
