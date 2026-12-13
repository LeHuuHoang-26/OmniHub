import { createZipStoreBlob } from './shared/zip_store.js';
import { getMimeForTargetFormat, guessExtensionFromUrl, normalizeExt } from './shared/utils.js';

const blobUrls = new Map();

function trackBlobUrl(blob) {
  const url = URL.createObjectURL(blob);
  blobUrls.set(url, url);
  return url;
}

async function fetchMediaBlob(url, dataUrl) {
  if (dataUrl && dataUrl.startsWith('data:')) {
    const res = await fetch(dataUrl);
    return await res.blob();
  }
  try {
    const res = await fetch(url, { cache: 'force-cache', credentials: 'include' });
    if (res.ok) {
      return await res.blob();
    }
  } catch {
    // Fallback below
  }
  const res = await fetch(url, { cache: 'default', credentials: 'include' });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} khi tải tài nguyên`);
  }
  return await res.blob();
}

async function decodeSvgToBlob(svgBlob, mimeType, quality) {
  const tempUrl = URL.createObjectURL(svgBlob);
  try {
    const img = new Image();
    await new Promise((resolve, reject) => {
      img.onload = resolve;
      img.onerror = () => reject(new Error('Không thể giải mã ảnh SVG'));
      img.src = tempUrl;
    });
    const width = Math.max(1, img.naturalWidth || img.width || 512);
    const height = Math.max(1, img.naturalHeight || img.height || 512);
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext('2d');
    if (mimeType === 'image/jpeg') {
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, width, height);
    }
    ctx.drawImage(img, 0, 0, width, height);
    const outBlob = await new Promise((resolve, reject) => {
      canvas.toBlob(
        (b) => (b ? resolve(b) : reject(new Error('Không thể xuất ảnh từ Canvas'))),
        mimeType,
        quality
      );
    });
    return { blob: outBlob, width, height };
  } finally {
    URL.revokeObjectURL(tempUrl);
  }
}

async function convertImageBlob(blob, targetFormat, quality = 0.92) {
  const fmt = normalizeExt(targetFormat || 'png');
  const mimeType = getMimeForTargetFormat(fmt);

  if (blob.type && blob.type.toLowerCase().includes('svg')) {
    return await decodeSvgToBlob(blob, mimeType, quality);
  }

  const bitmap = await createImageBitmap(blob);
  try {
    const width = bitmap.width;
    const height = bitmap.height;
    const canvas = new OffscreenCanvas(width, height);
    const ctx = canvas.getContext('2d');
    if (fmt === 'jpg') {
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, width, height);
    }
    ctx.drawImage(bitmap, 0, 0);
    const outBlob = await canvas.convertToBlob({
      type: mimeType,
      quality: fmt === 'png' ? undefined : quality,
    });
    return { blob: outBlob, width, height };
  } finally {
    bitmap.close();
  }
}

function encodeWav(audioBuffer) {
  const numChannels = audioBuffer.numberOfChannels;
  const sampleRate = audioBuffer.sampleRate;
  const numFrames = audioBuffer.length;
  const bytesPerSample = 2;
  const blockAlign = numChannels * bytesPerSample;
  const dataSize = numFrames * blockAlign;
  const buffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buffer);

  const writeString = (offset, str) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeString(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeString(8, 'WAVE');
  writeString(12, 'fmt ');
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * blockAlign, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, 16, true);
  writeString(36, 'data');
  view.setUint32(40, dataSize, true);

  const channels = [];
  for (let c = 0; c < numChannels; c++) {
    channels.push(audioBuffer.getChannelData(c));
  }

  let offset = 44;
  for (let i = 0; i < numFrames; i++) {
    for (let c = 0; c < numChannels; c++) {
      let sample = channels[c][i];
      if (sample > 1) sample = 1;
      else if (sample < -1) sample = -1;
      const int16 = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
      view.setInt16(offset, int16, true);
      offset += 2;
    }
  }

  return new Blob([buffer], { type: 'audio/wav' });
}

async function handleConvertImage({ url, dataUrl, targetFormat, quality }) {
  const inBlob = await fetchMediaBlob(url, dataUrl);
  const { blob: outBlob, width, height } = await convertImageBlob(
    inBlob,
    targetFormat,
    quality ?? 0.92
  );
  const blobUrl = trackBlobUrl(outBlob);
  return {
    ok: true,
    blobUrl,
    size: outBlob.size,
    width,
    height,
  };
}

async function handleExtractWav({ url }) {
  const inBlob = await fetchMediaBlob(url);
  const arrayBuffer = await inBlob.arrayBuffer();
  const AudioCtx = globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!AudioCtx) {
    throw new Error('Trình duyệt không hỗ trợ AudioContext');
  }
  const ctx = new AudioCtx();
  try {
    const audioBuffer = await ctx.decodeAudioData(arrayBuffer);
    const wavBlob = encodeWav(audioBuffer);
    const blobUrl = trackBlobUrl(wavBlob);
    return {
      ok: true,
      blobUrl,
      size: wavBlob.size,
    };
  } finally {
    await ctx.close().catch(() => {});
  }
}

async function handleBuildZip({ items }) {
  if (!Array.isArray(items) || items.length === 0) {
    throw new Error('Danh sách file nén ZIP trống');
  }

  const concurrency = 4;
  let nextIndex = 0;
  const entries = new Array(items.length).fill(null);
  let failedCount = 0;

  async function worker() {
    while (true) {
      const idx = nextIndex++;
      if (idx >= items.length) return;
      const item = items[idx];
      try {
        const rawBlob = await fetchMediaBlob(item.url, item.dataUrl);
        const fmt = normalizeExt(item.targetFormat || 'original');
        let finalBlob = rawBlob;
        let finalName = item.filename || `media_${idx + 1}`;

        if (fmt && fmt !== 'original') {
          const srcExt = guessExtensionFromUrl(item.url);
          if (srcExt !== fmt) {
            const converted = await convertImageBlob(rawBlob, fmt, item.quality ?? 0.92);
            finalBlob = converted.blob;
          }
        }
        const bytes = new Uint8Array(await finalBlob.arrayBuffer());
        entries[idx] = { name: finalName, bytes };
      } catch {
        failedCount++;
      }
    }
  }

  const workers = [];
  for (let i = 0; i < Math.min(concurrency, items.length); i++) {
    workers.push(worker());
  }
  await Promise.all(workers);

  const validEntries = entries.filter(Boolean);
  if (validEntries.length === 0) {
    throw new Error('Không thể tải bất kỳ ảnh nào để nén ZIP');
  }

  const zipBlob = createZipStoreBlob(validEntries);
  const blobUrl = trackBlobUrl(zipBlob);
  return {
    ok: true,
    blobUrl,
    size: zipBlob.size,
    includedCount: validEntries.length,
    failedCount,
  };
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.target !== 'offscreen') return false;

  (async () => {
    try {
      switch (message.action) {
        case 'CONVERT_IMAGE':
          return await handleConvertImage(message.payload || {});
        case 'EXTRACT_WAV':
          return await handleExtractWav(message.payload || {});
        case 'BUILD_ZIP':
          return await handleBuildZip(message.payload || {});
        case 'REVOKE_BLOB_URL': {
          const url = message.payload?.blobUrl;
          if (url && blobUrls.has(url)) {
            URL.revokeObjectURL(url);
            blobUrls.delete(url);
          }
          return { ok: true, activeBlobCount: blobUrls.size };
        }
        case 'GET_ACTIVE_BLOBS':
          return { ok: true, count: blobUrls.size };
        default:
          return { ok: false, error: `Unknown offscreen action: ${message.action}` };
      }
    } catch (err) {
      return { ok: false, error: err?.message || String(err) };
    }
  })().then(sendResponse);

  return true;
});
