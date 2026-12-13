export const DEFAULT_SETTINGS = {
  companionUrl: 'http://127.0.0.1:17892',
  outputSubdir: 'OmniMediaSaver',
  customOutputDir: '',
  askSaveAs: false,
  useCustomDirForAll: true,
  groupByDomain: true,
  showHoverButton: true,
  imageQuality: 0.92,
  maxConcurrentDownloads: 4,
  maxConcurrentConverts: 2,
  videoQuality: 'best',
};

const IMAGE_EXTS = new Set(['jpg', 'jpeg', 'png', 'webp', 'avif', 'bmp', 'ico', 'svg']);
const VIDEO_EXTS = new Set(['mp4', 'webm', 'mov', 'mkv', 'm4v', 'ogv', 'avi', 'flv', 'ts']);
const AUDIO_EXTS = new Set(['mp3', 'm4a', 'wav', 'flac', 'ogg', 'opus', 'aac', 'wma']);
const STREAM_EXTS = new Set(['m3u8', 'mpd']);

const WINDOWS_RESERVED_NAMES = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;

/**
 * Strip Windows-forbidden characters, reserved device names, path traversal, and excessive length.
 */
export function sanitizeFilename(name, fallback = 'media') {
  if (!name || typeof name !== 'string') return fallback;
  let clean = name
    .replace(/[<>:"/\\|?*\x00-\x1F]/g, '_')
    .replace(/\.\.+/g, '.')
    .replace(/^[\s.]+|[\s.]+$/g, '');
  if (!clean) clean = fallback;
  const codePoints = Array.from(clean);
  if (codePoints.length > 80) {
    clean = codePoints.slice(0, 80).join('').replace(/[\s.]+$/g, '');
  }
  if (!clean || WINDOWS_RESERVED_NAMES.test(clean)) {
    clean = `${fallback}_${clean || 'file'}`;
  }
  return clean || fallback;
}

/**
 * Extract clean domain string from a URL.
 */
export function extractDomain(url) {
  try {
    const u = new URL(url);
    if (u.protocol === 'http:' || u.protocol === 'https:') {
      return sanitizeFilename(u.hostname.replace(/^www\./i, ''), 'web');
    }
    return 'local';
  } catch {
    return 'local';
  }
}

/**
 * Guess lowercase extension (normalized, e.g. jpeg -> jpg) from URL path/query.
 */
export function guessExtensionFromUrl(url) {
  if (!url || typeof url !== 'string') return '';
  if (url.startsWith('data:')) {
    const match = /^data:([^;,]+)/i.exec(url);
    if (match) {
      return extFromMime(match[1]);
    }
    return '';
  }
  try {
    const u = new URL(url);
    const formatParam = u.searchParams.get('format') || u.searchParams.get('fm') || u.searchParams.get('ext');
    if (formatParam && /^[a-z0-9]{2,5}$/i.test(formatParam)) {
      return normalizeExt(formatParam);
    }
    const pathname = u.pathname || '';
    const lastSegment = pathname.split('/').pop() || '';
    const dotIdx = lastSegment.lastIndexOf('.');
    if (dotIdx > 0 && dotIdx < lastSegment.length - 1) {
      const ext = lastSegment.slice(dotIdx + 1).toLowerCase();
      if (/^[a-z0-9]{2,5}$/.test(ext)) {
        return normalizeExt(ext);
      }
    }
  } catch {
    // ignore malformed URL
  }
  return '';
}

export function normalizeExt(ext) {
  const e = (ext || '').toLowerCase().replace(/^\./, '');
  if (e === 'jpeg') return 'jpg';
  if (e === 'svg+xml') return 'svg';
  return e;
}

export function extFromMime(mime) {
  if (!mime || typeof mime !== 'string') return '';
  const m = mime.toLowerCase().split(';')[0].trim();
  const map = {
    'image/jpeg': 'jpg',
    'image/jpg': 'jpg',
    'image/png': 'png',
    'image/webp': 'webp',
    'image/gif': 'gif',
    'image/avif': 'avif',
    'image/svg+xml': 'svg',
    'image/bmp': 'bmp',
    'image/x-icon': 'ico',
    'video/mp4': 'mp4',
    'video/webm': 'webm',
    'video/quicktime': 'mov',
    'video/x-matroska': 'mkv',
    'video/ogg': 'ogv',
    'audio/mpeg': 'mp3',
    'audio/mp3': 'mp3',
    'audio/mp4': 'm4a',
    'audio/aac': 'aac',
    'audio/wav': 'wav',
    'audio/x-wav': 'wav',
    'audio/wave': 'wav',
    'audio/flac': 'flac',
    'audio/ogg': 'ogg',
    'audio/opus': 'opus',
    'application/vnd.apple.mpegurl': 'm3u8',
    'application/x-mpegurl': 'm3u8',
    'application/dash+xml': 'mpd',
  };
  return map[m] || '';
}

/**
 * Determine media kind from MIME type and URL.
 * @returns {'image' | 'gif' | 'video' | 'audio' | 'stream' | 'unknown'}
 */
export function guessKindFromMimeOrUrl(mime = '', url = '') {
  const m = (mime || '').toLowerCase().split(';')[0].trim();
  const ext = guessExtensionFromUrl(url) || extFromMime(m);

  if (ext === 'm3u8' || ext === 'mpd' || m.includes('mpegurl') || m.includes('dash+xml')) {
    return 'stream';
  }
  if (ext === 'gif' || m === 'image/gif') {
    return 'gif';
  }
  if (m.startsWith('image/') || IMAGE_EXTS.has(ext)) {
    return 'image';
  }
  if (m.startsWith('video/') || VIDEO_EXTS.has(ext)) {
    return 'video';
  }
  if (m.startsWith('audio/') || AUDIO_EXTS.has(ext)) {
    return 'audio';
  }
  return 'unknown';
}

/**
 * Derive a base filename (without extension) from a URL or fallback.
 */
export function deriveBaseName(url, fallback = 'media') {
  try {
    if (url.startsWith('data:') || url.startsWith('blob:')) {
      return `${fallback}_${Date.now()}`;
    }
    const u = new URL(url);
    const seg = decodeURIComponent(u.pathname.split('/').filter(Boolean).pop() || '');
    const dot = seg.lastIndexOf('.');
    const raw = dot > 0 ? seg.slice(0, dot) : seg;
    const clean = sanitizeFilename(raw, '');
    if (clean && clean !== 'index' && clean !== 'watch' && clean !== 'video') {
      return clean;
    }
    const idParam = u.searchParams.get('v') || u.searchParams.get('id');
    if (idParam) return sanitizeFilename(`${fallback}_${idParam}`, fallback);
  } catch {
    // ignore
  }
  return `${fallback}_${Date.now().toString(36)}`;
}

/**
 * Build Chrome Downloads relative path (no leading/trailing slashes).
 */
export function buildRelativePath(settings, domain, baseName, ext) {
  const root = sanitizeFilename(settings?.outputSubdir || 'OmniMediaSaver', 'OmniMediaSaver');
  const safeBase = sanitizeFilename(baseName, 'media');
  const cleanExt = normalizeExt(ext) || 'bin';
  const filePart = `${safeBase}.${cleanExt}`;
  if (settings?.groupByDomain !== false && domain) {
    const safeDomain = sanitizeFilename(domain, 'web');
    return `${root}/${safeDomain}/${filePart}`;
  }
  return `${root}/${filePart}`;
}

export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  const units = ['B', 'KB', 'MB', 'GB'];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val >= 10 || idx === 0 ? Math.round(val) : val.toFixed(1)} ${units[idx]}`;
}

export function getMimeForTargetFormat(targetFormat) {
  const map = {
    png: 'image/png',
    jpg: 'image/jpeg',
    webp: 'image/webp',
  };
  return map[normalizeExt(targetFormat)] || 'image/png';
}
