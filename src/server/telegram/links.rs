//! Telegram link parser, Windows-safe filename builder, and HTTP Range header parser.

use regex::Regex;
use url::Url;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ChatRef {
    Public(String),
    Private(i64),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedLink {
    pub raw: String,
    pub chat_ref: ChatRef,
    pub message_ids: Vec<i32>,
    pub single: bool,
}

fn parse_id_or_range(seg: &str, max_range: usize) -> Result<Vec<i32>, String> {
    if seg.chars().all(|c| c.is_ascii_digit()) && !seg.is_empty() {
        let id: i32 = seg.parse().map_err(|_| format!("ID tin nhắn không hợp lệ: {}", seg))?;
        if id <= 0 {
            return Err(format!("ID tin nhắn không hợp lệ: {}", seg));
        }
        return Ok(vec![id]);
    }
    if let Some((a_s, b_s)) = seg.split_once('-') {
        if !a_s.is_empty()
            && !b_s.is_empty()
            && a_s.chars().all(|c| c.is_ascii_digit())
            && b_s.chars().all(|c| c.is_ascii_digit())
        {
            let mut a: i32 = a_s.parse().map_err(|_| format!("Khoảng ID không hợp lệ: {}", seg))?;
            let mut b: i32 = b_s.parse().map_err(|_| format!("Khoảng ID không hợp lệ: {}", seg))?;
            if a <= 0 || b <= 0 {
                return Err(format!("Khoảng ID không hợp lệ: {}", seg));
            }
            if b < a {
                std::mem::swap(&mut a, &mut b);
            }
            let count = (b - a + 1) as usize;
            if count > max_range {
                return Err(format!(
                    "Khoảng link quá lớn ({} tin nhắn, tối đa {}): {}",
                    count, max_range, seg
                ));
            }
            return Ok((a..=b).collect());
        }
    }
    Err(format!("Không nhận diện được ID tin nhắn: {}", seg))
}

pub fn parse_telegram_links(text: &str, max_range: usize) -> (Vec<ParsedLink>, Vec<String>) {
    let mut parsed = Vec::new();
    let mut errors = Vec::new();
    let user_re = Regex::new(r"^[A-Za-z][A-Za-z0-9_]{3,31}$").unwrap();
    let split_re = Regex::new(r"[\s,;]+").unwrap();

    for raw in split_re.split(text).map(str::trim).filter(|s| !s.is_empty()) {
        let candidate = if raw.contains("://") {
            raw.to_string()
        } else {
            format!("https://{}", raw)
        };
        let Ok(url) = Url::parse(&candidate) else {
            errors.push(format!("URL không hợp lệ: {}", raw));
            continue;
        };
        let host = url.host_str().unwrap_or("").to_lowercase();
        if !matches!(host.as_str(), "t.me" | "telegram.me" | "telegram.dog") {
            errors.push(format!("Link không phải Telegram: {}", raw));
            continue;
        }
        let parts: Vec<&str> = url.path().split('/').filter(|s| !s.is_empty()).collect();
        let single = url.query_pairs().any(|(k, _)| k == "single");

        if (parts.len() == 3 || parts.len() == 4) && parts[0] == "c" {
            let Ok(chan_id) = parts[1].parse::<i64>() else {
                errors.push(format!("Channel ID không hợp lệ: {}", raw));
                continue;
            };
            if parts.len() == 4 && !parts[2].chars().all(|c| c.is_ascii_digit()) {
                errors.push(format!("Topic ID không hợp lệ: {}", raw));
                continue;
            }
            match parse_id_or_range(parts[parts.len() - 1], max_range) {
                Ok(ids) => parsed.push(ParsedLink {
                    raw: raw.to_string(),
                    chat_ref: ChatRef::Private(chan_id),
                    message_ids: ids,
                    single,
                }),
                Err(e) => errors.push(format!("{} ({})", e, raw)),
            }
        } else if (parts.len() == 2 || parts.len() == 3) && user_re.is_match(parts[0]) {
            if parts.len() == 3 && !parts[1].chars().all(|c| c.is_ascii_digit()) {
                errors.push(format!("Topic ID không hợp lệ: {}", raw));
                continue;
            }
            match parse_id_or_range(parts[parts.len() - 1], max_range) {
                Ok(ids) => parsed.push(ParsedLink {
                    raw: raw.to_string(),
                    chat_ref: ChatRef::Public(parts[0].to_string()),
                    message_ids: ids,
                    single,
                }),
                Err(e) => errors.push(format!("{} ({})", e, raw)),
            }
        } else {
            errors.push(format!("Định dạng link Telegram chưa hỗ trợ: {}", raw));
        }
    }
    (parsed, errors)
}

pub fn sanitize_windows_name(raw: &str, fallback: &str) -> String {
    let cleaned: String = raw
        .chars()
        .map(|c| {
            if matches!(c, '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*') || c.is_control() {
                '_'
            } else {
                c
            }
        })
        .collect::<String>()
        .trim()
        .trim_end_matches('.')
        .trim()
        .chars()
        .take(120)
        .collect();
    if cleaned.is_empty() {
        return fallback.to_string();
    }
    let upper = cleaned.to_uppercase();
    if matches!(
        upper.as_str(),
        "CON" | "PRN" | "AUX" | "NUL"
            | "COM1" | "COM2" | "COM3" | "COM4" | "COM5" | "COM6" | "COM7" | "COM8" | "COM9"
            | "LPT1" | "LPT2" | "LPT3" | "LPT4" | "LPT5" | "LPT6" | "LPT7" | "LPT8" | "LPT9"
    ) {
        format!("_{}", cleaned)
    } else {
        cleaned
    }
}

pub fn ext_for_mime(mime: &str) -> &'static str {
    match mime.to_lowercase().as_str() {
        "video/mp4" => "mp4",
        "video/x-matroska" => "mkv",
        "video/quicktime" => "mov",
        "video/webm" => "webm",
        "video/x-msvideo" => "avi",
        "video/x-m4v" => "m4v",
        "video/mp2t" => "ts",
        "video/x-flv" => "flv",
        "image/jpeg" | "image/jpg" => "jpg",
        "image/png" => "png",
        "image/webp" => "webp",
        "image/gif" => "gif",
        "image/bmp" => "bmp",
        "audio/mpeg" => "mp3",
        "audio/mp4" | "audio/x-m4a" => "m4a",
        "audio/ogg" => "ogg",
        "audio/flac" => "flac",
        "application/pdf" => "pdf",
        "application/zip" => "zip",
        _ => "bin",
    }
}

/// Parse single HTTP `Range: bytes=start-end` header against `total_size`.
pub fn parse_range_header(header_val: &str, total_size: u64) -> Option<(u64, u64)> {
    if total_size == 0 {
        return None;
    }
    let spec = header_val.trim().strip_prefix("bytes=")?.split(',').next()?.trim();
    let (s_str, e_str) = spec.split_once('-')?;
    if s_str.is_empty() {
        let suffix: u64 = e_str.trim().parse().ok()?;
        if suffix == 0 {
            return None;
        }
        let start = total_size.saturating_sub(suffix);
        return Some((start, total_size - 1));
    }
    let start: u64 = s_str.trim().parse().ok()?;
    if start >= total_size {
        return None;
    }
    let end = if e_str.trim().is_empty() {
        total_size - 1
    } else {
        e_str.trim().parse::<u64>().ok()?.min(total_size - 1)
    };
    if end < start {
        return None;
    }
    Some((start, end))
}
