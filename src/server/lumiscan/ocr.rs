//! Native Rust Offline OCR Engine for LumiScan:
//! Uses `ort` (load-dynamic ONNX Runtime) + `image` + `ndarray` with VieSVTR v7 Vietnamese CTC
//! recognizer and exact DUT Format 1 (gray-grid Lịch học) + Format 2 (blue-header ĐKTC) table
//! grid extraction, multi-line cell splitting, header mapping, and row-verified column healing.

use super::models::CourseItem;
use super::schedule::{
    format_sessions, format_weeks, normalize_header, parse_dut_text_schedule, parse_weeks,
    strip_accents,
};
use crate::paths::{find_ocr_model, find_onnxruntime_dll};
use image::imageops::FilterType;
use image::{DynamicImage, RgbImage};
use ndarray::Array4;
use ort::environment::Environment;
use ort::session::Session;
use ort::value::Tensor;
use regex::Regex;
use serde::Serialize;
use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::Instant;

const VIET_HEIGHT: u32 = 64;
const VIET_W_STRIDE: u32 = 4;
const VIET_W_MIN: u32 = 32;
const VIET_W_MAX: u32 = 1600;

const VIETOCR_VOCAB: &str = "aAàÀảẢãÃáÁạẠăĂằẰẳẲẵẴắẮặẶâÂầẦẩẨẫẪấẤậẬbBcCdDđĐeEèÈẻẺẽẼéÉẹẸêÊềỀểỂễỄếẾệỆfFgGhHiIìÌỉỈĩĨíÍịỊjJkKlLmMnNoOòÒỏỎõÕóÓọỌôÔồỒổỔỗỖốỐộỘơƠờỜởỞỡỠớỚợỢpPqQrRsStTuUùÙủỦũŨúÚụỤưƯừỪửỬữỮứỨựỰvVwWxXyYỳỲỷỶỹỸýÝỵỴzZ0123456789!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~ ";

static ORT_ENV: OnceLock<Result<Environment, String>> = OnceLock::new();

fn get_ort_env() -> Result<&'static Environment, String> {
    let res = ORT_ENV.get_or_init(|| {
        let dll = find_onnxruntime_dll().ok_or_else(|| {
            "Không tìm thấy onnxruntime.dll. Đặt onnxruntime.dll vào thư mục bin/ để bật OCR offline.".to_string()
        })?;
        ort::init_from(dll.to_string_lossy().as_ref())
            .map_err(|e| format!("Không nạp được onnxruntime.dll: {}", e))?
            .build()
            .map_err(|e| format!("Không khởi tạo được ONNX Runtime: {}", e))
    });
    res.as_ref().map_err(|e| e.clone())
}

#[derive(Debug, Clone, Serialize)]
pub struct OcrStatus {
    pub running: bool,
    pub status: String,
    pub pid: Option<u32>,
    pub ram_mb: f64,
    pub idle_sec: f64,
    pub last_error: String,
    pub engine: String,
}

struct OcrEngineInner {
    viet_session: Option<Session>,
    last_used: Option<Instant>,
    last_error: String,
    busy: bool,
}

pub struct NativeOcrManager {
    inner: Mutex<OcrEngineInner>,
}

impl NativeOcrManager {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(OcrEngineInner {
                viet_session: None,
                last_used: None,
                last_error: String::new(),
                busy: false,
            }),
        }
    }

    pub fn is_loaded(&self) -> bool {
        self.inner
            .lock()
            .map(|g| g.viet_session.is_some())
            .unwrap_or(false)
    }

    pub fn get_status(&self) -> OcrStatus {
        let g = self.inner.lock().unwrap();
        let loaded = g.viet_session.is_some();
        let idle_sec = g
            .last_used
            .map(|t| (t.elapsed().as_secs_f64() * 10.0).round() / 10.0)
            .unwrap_or(0.0);
        OcrStatus {
            running: loaded,
            status: if g.busy {
                "busy".to_string()
            } else if loaded {
                "ready".to_string()
            } else {
                "stopped".to_string()
            },
            pid: if loaded { Some(std::process::id()) } else { None },
            ram_mb: if loaded { 35.0 } else { 0.0 },
            idle_sec: if loaded { idle_sec } else { 0.0 },
            last_error: g.last_error.clone(),
            engine: "native-rust-ort-viesvtr".to_string(),
        }
    }

    pub fn unload(&self) {
        if let Ok(mut g) = self.inner.lock() {
            g.viet_session = None;
            g.last_used = None;
            g.busy = false;
        }
    }

    pub fn unload_if_idle(&self, ttl_sec: u64) -> bool {
        if let Ok(mut g) = self.inner.lock() {
            if g.viet_session.is_some() && !g.busy {
                if let Some(t) = g.last_used {
                    if t.elapsed().as_secs() >= ttl_sec {
                        g.viet_session = None;
                        g.last_used = None;
                        return true;
                    }
                }
            }
        }
        false
    }

    #[allow(dead_code)]
    pub fn scan_image_file(&self, path: &Path) -> Result<serde_json::Value, String> {
        let img = image::open(path)
            .map_err(|e| format!("Không thể đọc file ảnh {}: {}", path.display(), e))?;
        self.scan_dynamic_image(&img)
    }

    pub fn scan_image_bytes(&self, raw: &[u8]) -> Result<serde_json::Value, String> {
        let img = image::load_from_memory(raw)
            .map_err(|e| format!("Không giải mã được dữ liệu ảnh: {}", e))?;
        self.scan_dynamic_image(&img)
    }

    fn ensure_loaded_locked(g: &mut OcrEngineInner) -> Result<(), String> {
        if g.viet_session.is_some() {
            return Ok(());
        }
        let env = get_ort_env()?;
        let model_path = find_ocr_model("viesvtr_v7.onnx").ok_or_else(|| {
            "Không tìm thấy model tiếng Việt viesvtr_v7.onnx trong models/.".to_string()
        })?;
        let sess = Session::builder(env)
            .map_err(|e| format!("Lỗi khởi tạo ORT builder: {}", e))?
            .with_intra_threads(4)
            .map_err(|e| format!("Lỗi cấu hình luồng ORT: {}", e))?
            .commit_from_file(&model_path)
            .map_err(|e| format!("Không nạp được {}: {}", model_path.display(), e))?;
        g.viet_session = Some(sess);
        g.last_used = Some(Instant::now());
        g.last_error.clear();
        Ok(())
    }

    fn scan_dynamic_image(&self, img: &DynamicImage) -> Result<serde_json::Value, String> {
        let mut g = self
            .inner
            .lock()
            .map_err(|_| "OCR mutex poisoned".to_string())?;
        g.busy = true;
        if let Err(e) = Self::ensure_loaded_locked(&mut g) {
            g.busy = false;
            g.last_error = e.clone();
            return Err(e);
        }

        let vocab: Vec<char> = VIETOCR_VOCAB.chars().collect();
        let rgb = img.to_rgb8();
        let (orig_w, orig_h) = rgb.dimensions();
        let sess = g.viet_session.as_mut().unwrap();

        let blue_rect = detect_blue_header_rect(&rgb);
        let mut result: Option<serde_json::Value> = None;

        // 1. Format 2: DUT 'Các lớp bạn đã đăng ký' blue-header table
        if let Some(br) = blue_rect {
            if let Some(fmt2) = parse_format2_registered(sess, &vocab, &rgb, br) {
                if fmt2["row_count"].as_u64().unwrap_or(0) > 0 {
                    result = Some(fmt2);
                }
            }
        }

        // 2. Format 1: DUT 'Lịch học' gray-grid HTML table with 2-row header & optional yellow footer
        if result.is_none() {
            if let Some(fmt1) = parse_format1_schedule(sess, &vocab, &rgb) {
                if fmt1["row_count"].as_u64().unwrap_or(0) > 0 {
                    result = Some(fmt1);
                }
            }
        }

        // 3. Generic fallback: crop below blue bar (if any) + projection lines
        let mut out = result.unwrap_or_else(|| {
            parse_generic_fallback(sess, &vocab, &rgb, blue_rect.map(|(_, _, _, hy1)| hy1 + 1))
        });

        if let Some(obj) = out.as_object_mut() {
            obj.insert("image_size".to_string(), serde_json::json!([orig_w, orig_h]));
            obj.insert(
                "blue_header_detected".to_string(),
                serde_json::json!(blue_rect.is_some()),
            );
        }

        g.last_used = Some(Instant::now());
        g.busy = false;
        Ok(out)
    }
}

#[inline]
fn luma(p: &image::Rgb<u8>) -> u8 {
    ((299u32 * p[0] as u32 + 587u32 * p[1] as u32 + 114u32 * p[2] as u32) / 1000) as u8
}

fn cluster_indices(indices: &[usize], max_gap: usize) -> Vec<(usize, usize, usize)> {
    if indices.is_empty() {
        return Vec::new();
    }
    let mut runs = Vec::new();
    let mut s = indices[0];
    let mut prev = indices[0];
    for &x in &indices[1..] {
        if x <= prev + max_gap {
            prev = x;
        } else {
            runs.push((s, prev, (s + prev) / 2));
            s = x;
            prev = x;
        }
    }
    runs.push((s, prev, (s + prev) / 2));
    runs
}

fn percentile_u8(mut vals: Vec<u8>, pct: usize) -> u8 {
    if vals.is_empty() {
        return 255;
    }
    vals.sort_unstable();
    let idx = ((vals.len() - 1) * pct / 100).min(vals.len() - 1);
    vals[idx]
}

fn median_blur_1d(vals: &[u8], radius: usize) -> Vec<f32> {
    let n = vals.len();
    let mut out = vec![0.0f32; n];
    for i in 0..n {
        let lo = i.saturating_sub(radius);
        let hi = (i + radius + 1).min(n);
        let mut win: Vec<u8> = vals[lo..hi].to_vec();
        win.sort_unstable();
        out[i] = win[win.len() / 2] as f32;
    }
    out
}

/// Detect DUT royal-blue header bar returning `(tx0, hy0, tx1, hy1)`.
fn detect_blue_header_rect(rgb: &RgbImage) -> Option<(u32, u32, u32, u32)> {
    let (w, h) = rgb.dimensions();
    if w < 120 || h < 50 {
        return None;
    }
    let is_blue = |p: &image::Rgb<u8>| -> bool {
        let (r, g, b) = (p[0] as i32, p[1] as i32, p[2] as i32);
        b > 95 && b - r >= 26 && b - g >= 8
    };
    let mut blue_rows = Vec::new();
    for y in 0..h {
        let mut cnt = 0u32;
        for x in 0..w {
            if is_blue(rgb.get_pixel(x, y)) {
                cnt += 1;
            }
        }
        if cnt * 100 >= w * 45 {
            blue_rows.push(y as usize);
        }
    }
    if blue_rows.len() < 12 {
        return None;
    }
    let runs = cluster_indices(&blue_rows, 2);
    let (y0, y1) = runs
        .into_iter()
        .find(|&(s, e, _)| (14..=95).contains(&(e - s + 1)))
        .map(|(s, e, _)| (s as u32, e as u32))?;

    let bh = (y1 - y0 + 1) as usize;
    let mut blue_cols = Vec::new();
    for x in 0..w {
        let mut cnt = 0usize;
        for y in y0..=y1 {
            if is_blue(rgb.get_pixel(x, y)) {
                cnt += 1;
            }
        }
        if cnt * 2 >= bh {
            blue_cols.push(x);
        }
    }
    if blue_cols.len() < 100 {
        return None;
    }
    Some((*blue_cols.first().unwrap(), y0, *blue_cols.last().unwrap(), y1))
}

fn invert_rgb(img: &RgbImage) -> RgbImage {
    let (w, h) = img.dimensions();
    let mut out = RgbImage::new(w, h);
    for (x, y, p) in img.enumerate_pixels() {
        out.put_pixel(x, y, image::Rgb([255 - p[0], 255 - p[1], 255 - p[2]]));
    }
    out
}

/// OCR a single table cell (trims margins, splits multi-line wrapped text cleanly, runs VieSVTR).
fn ocr_cell(
    sess: &mut Session,
    vocab: &[char],
    cell: &RgbImage,
    join_sep: &str,
) -> (String, f32) {
    let (cw, ch) = cell.dimensions();
    if cw < 6 || ch < 6 {
        return (String::new(), 0.0);
    }
    // Trim 2px border inset so gridlines don't bleed into the cell
    let mx = if cw > 10 { 2 } else { 0 };
    let my = if ch > 10 { 2 } else { 0 };
    let inner = image::imageops::crop_imm(cell, mx, my, cw - mx * 2, ch - my * 2).to_image();
    let (iw, ih) = inner.dimensions();
    if iw < 4 || ih < 4 {
        return (String::new(), 0.0);
    }

    // Estimate cell background brightness (85th percentile luma) so zebra-striped cells still threshold cleanly
    let mut samples = Vec::with_capacity(((iw * ih) / 4 + 1) as usize);
    for y in (0..ih).step_by(2) {
        for x in (0..iw).step_by(2) {
            samples.push(luma(inner.get_pixel(x, y)));
        }
    }
    let bg = percentile_u8(samples, 85);
    let ink_thresh = bg.saturating_sub(32).min(210);

    // Split horizontal text lines inside this cell
    let mut ink_ys = Vec::new();
    for y in 0..ih {
        let mut cnt = 0u32;
        for x in 0..iw {
            if luma(inner.get_pixel(x, y)) < ink_thresh {
                cnt += 1;
            }
        }
        if cnt >= 2 && cnt < (iw * 92 / 100).max(3) {
            ink_ys.push(y as usize);
        }
    }
    if ink_ys.is_empty() {
        return (String::new(), 0.0);
    }

    let line_runs = cluster_indices(&ink_ys, 2);
    let mut parts = Vec::new();
    let mut score_sum = 0.0f32;
    let mut score_cnt = 0usize;

    for (ly0, ly1, _) in line_runs {
        if ly1 < ly0 + 4 {
            continue;
        }
        let y0 = (ly0 as u32).saturating_sub(2);
        let y1 = ((ly1 as u32) + 3).min(ih);

        // Tight horizontal ink bounds for this line
        let mut min_x = iw;
        let mut max_x = 0u32;
        for y in y0..y1 {
            for x in 0..iw {
                if luma(inner.get_pixel(x, y)) < ink_thresh {
                    if x < min_x {
                        min_x = x;
                    }
                    if x > max_x {
                        max_x = x;
                    }
                }
            }
        }
        if max_x <= min_x + 2 {
            continue;
        }
        let x0 = min_x.saturating_sub(3);
        let x1 = (max_x + 4).min(iw);
        let line_crop = image::imageops::crop_imm(&inner, x0, y0, x1 - x0, y1 - y0).to_image();

        if let Ok((txt, conf)) = recognize_viet_line(sess, &line_crop, vocab) {
            let clean = txt.trim().to_string();
            if !clean.is_empty() && conf >= 0.25 {
                parts.push(clean);
                score_sum += conf;
                score_cnt += 1;
            }
        }
    }

    if parts.is_empty() {
        return (String::new(), 0.0);
    }
    (parts.join(join_sep), score_sum / score_cnt as f32)
}

fn clean_course_code(raw: &str) -> String {
    let s = raw.trim().replace(' ', "");
    if s.is_empty() {
        return String::new();
    }
    let parts: Vec<&str> = s.split('.').filter(|p| !p.is_empty()).collect();
    let mut out = Vec::with_capacity(parts.len());
    let last_re = Regex::new(r"^([0-9OoIl|]+)([A-Za-z]{0,2})$").unwrap();
    let num_re = Regex::new(r"^[0-9OoIl|]+$").unwrap();
    let fix_digits = |t: &str| -> String {
        t.chars()
            .map(|c| match c {
                'O' | 'o' => '0',
                'I' | 'l' | '|' => '1',
                other => other,
            })
            .collect()
    };

    for (i, part) in parts.iter().enumerate() {
        if i + 1 == parts.len() {
            if let Some(cap) = last_re.captures(part) {
                out.push(format!("{}{}", fix_digits(&cap[1]), cap[2].to_uppercase()));
                continue;
            }
        }
        if num_re.is_match(part) {
            out.push(fix_digits(part));
        } else {
            out.push((*part).to_string());
        }
    }
    out.join(".")
}

fn clean_credits(raw: &str) -> Option<f64> {
    let s = raw
        .trim()
        .replace(['o', 'O'], "0")
        .replace(',', ".")
        .replace(['I', 'l'], "1");
    let re = Regex::new(r"(\d+(?:\.\d+)?)").unwrap();
    let cap = re.captures(&s)?;
    let val: f64 = cap[1].parse().ok()?;
    if (0.0..=20.0).contains(&val) {
        Some(val)
    } else {
        None
    }
}

fn map_ocr_headers(headers: &[String], fallback: &HashMap<&'static str, usize>) -> HashMap<&'static str, usize> {
    let mut col_map: HashMap<&'static str, usize> = HashMap::new();
    for (idx, h) in headers.iter().enumerate() {
        let norm = normalize_header(h);
        if norm.is_empty() {
            continue;
        }
        if !col_map.contains_key("code")
            && (norm.contains("ma lop") || norm.contains("ma lhp") || norm.contains("ma hp") || (norm.contains("ma") && norm.contains("hoc phan")))
        {
            col_map.insert("code", idx);
        } else if !col_map.contains_key("name")
            && (norm.contains("ten lop") || norm.contains("ten hp") || norm.contains("ten hoc"))
        {
            col_map.insert("name", idx);
        } else if !col_map.contains_key("credits")
            && (norm.contains("so tc") || norm.contains("t chi") || norm.contains("tin chi") || norm == "tc")
        {
            col_map.insert("credits", idx);
        } else if !col_map.contains_key("lecturer") && (norm.contains("giang vien") || norm == "gv") {
            col_map.insert("lecturer", idx);
        } else if !col_map.contains_key("schedule")
            && (norm.contains("thoi khoa") || norm.contains("khoa bieu") || norm.contains("tkb"))
        {
            col_map.insert("schedule", idx);
        } else if !col_map.contains_key("weeks") && norm.contains("tuan") {
            col_map.insert("weeks", idx);
        }
    }

    let mut deltas: Vec<isize> = col_map
        .iter()
        .filter_map(|(k, &v)| fallback.get(k).map(|&fb| v as isize - fb as isize))
        .collect();
    let shift = if !deltas.is_empty() {
        deltas.sort_unstable();
        deltas[deltas.len() / 2]
    } else {
        0
    };
    let mut used: HashSet<usize> = col_map.values().copied().collect();
    for (&k, &v) in fallback {
        if !col_map.contains_key(k) {
            let mut cand = (v as isize + shift).max(0) as usize;
            if used.contains(&cand) && !used.contains(&v) {
                cand = v;
            }
            col_map.insert(k, cand);
            used.insert(cand);
        }
    }
    col_map
}

fn refine_col_map_from_rows(
    sess: &mut Session,
    vocab: &[char],
    rgb: &RgbImage,
    data_ys: &[u32],
    col_xs: &[u32],
    col_map: HashMap<&'static str, usize>,
) -> HashMap<&'static str, usize> {
    let num_cols = col_xs.len().saturating_sub(1);
    if num_cols < 4 || data_ys.len() < 2 {
        return col_map;
    }

    let probe_rows: Vec<(u32, u32)> = (0..(data_ys.len() - 1).min(3))
        .map(|r| (data_ys[r], data_ys[r + 1]))
        .filter(|&(y0, y1)| y1 >= y0 + 12)
        .collect();
    if probe_rows.is_empty() {
        return col_map;
    }

    let code_re = Regex::new(r"^\d{6,}(?:\.\d+){1,3}[A-Z]{0,2}$").unwrap();
    let looks_like_code = |t: &str| code_re.is_match(&clean_course_code(t));
    let looks_like_sched = |t: &str| !parse_dut_text_schedule(t).is_empty();

    let key_cols: Vec<usize> = ["code", "name", "lecturer", "schedule"]
        .iter()
        .filter_map(|k| col_map.get(k).copied())
        .collect();
    let has_collision = key_cols.len() != key_cols.iter().collect::<HashSet<_>>().len();

    let mut code_ok = false;
    let mut sched_ok = false;
    if !has_collision {
        let c_idx = col_map.get("code").copied();
        let s_idx = col_map.get("schedule").copied();
        for &(y0, y1) in &probe_rows {
            if let Some(ci) = c_idx {
                if ci < num_cols && !code_ok {
                    let patch = image::imageops::crop_imm(rgb, col_xs[ci], y0, col_xs[ci + 1] - col_xs[ci], y1 - y0).to_image();
                    let (t, _) = ocr_cell(sess, vocab, &patch, " ");
                    if looks_like_code(&t) {
                        code_ok = true;
                    }
                }
            }
            if let Some(si) = s_idx {
                if si < num_cols && !sched_ok {
                    let patch = image::imageops::crop_imm(rgb, col_xs[si], y0, col_xs[si + 1] - col_xs[si], y1 - y0).to_image();
                    let (t, _) = ocr_cell(sess, vocab, &patch, "\n");
                    if looks_like_sched(&t) {
                        sched_ok = true;
                    }
                }
            }
            if code_ok && sched_ok {
                return col_map;
            }
        }
    }

    let mut found_code: Option<usize> = None;
    let mut found_sched: Option<usize> = None;
    for &(y0, y1) in &probe_rows {
        for ci in 0..num_cols {
            if col_xs[ci + 1] < col_xs[ci] + 14 {
                continue;
            }
            let patch = image::imageops::crop_imm(rgb, col_xs[ci], y0, col_xs[ci + 1] - col_xs[ci], y1 - y0).to_image();
            if found_code.is_none() {
                let (t, _) = ocr_cell(sess, vocab, &patch, " ");
                if looks_like_code(&t) {
                    found_code = Some(ci);
                    continue;
                }
            }
            if found_sched.is_none() {
                let (t, _) = ocr_cell(sess, vocab, &patch, "\n");
                if looks_like_sched(&t) {
                    found_sched = Some(ci);
                }
            }
        }
        if found_code.is_some() && found_sched.is_some() {
            break;
        }
    }

    let mut healed = col_map;
    if let Some(fc) = found_code {
        healed.insert("code", fc);
        if fc + 1 < num_cols {
            healed.insert("name", fc + 1);
        }
        if fc + 2 < num_cols {
            healed.insert("credits", fc + 2);
        }
    }
    if let Some(fs) = found_sched {
        healed.insert("schedule", fs);
        if fs >= 1 {
            healed.insert("lecturer", fs - 1);
        }
        if fs + 1 < num_cols {
            healed.insert("weeks", fs + 1);
        }
    }
    healed
}

fn build_course_from_cells(
    cells: &HashMap<&'static str, String>,
    scores: &[f32],
    source: &str,
) -> Option<CourseItem> {
    let code = clean_course_code(cells.get("code").map(String::as_str).unwrap_or(""));
    let name = cells.get("name").map(String::as_str).unwrap_or("").trim().to_string();
    let credits = clean_credits(cells.get("credits").map(String::as_str).unwrap_or(""));
    let lecturer = cells.get("lecturer").map(String::as_str).unwrap_or("").trim().to_string();
    let sched_raw = cells.get("schedule").map(String::as_str).unwrap_or("").trim().to_string();
    let weeks_raw = cells.get("weeks").map(String::as_str).unwrap_or("").trim().to_string();

    // Skip empty / summary / header noise rows
    let norm_name = strip_accents(&name).to_lowercase();
    if (code.is_empty() && name.is_empty())
        || norm_name.contains("tong cong")
        || norm_name.contains("ten lop hoc phan")
    {
        return None;
    }

    let sessions = parse_dut_text_schedule(&sched_raw);
    let weeks = parse_weeks(&weeks_raw);
    let avg_conf = if !scores.is_empty() {
        scores.iter().sum::<f32>() as f64 / scores.len() as f64
    } else {
        0.85
    };
    let mut warnings = Vec::new();
    if sessions.is_empty() {
        warnings.push("Kiểm tra lại Thời khóa biểu".to_string());
    }
    if weeks.is_empty() && !weeks_raw.is_empty() {
        warnings.push("Kiểm tra lại Tuần học".to_string());
    }

    Some(
        CourseItem {
            id: uuid::Uuid::new_v4().to_string(),
            code,
            name: if name.is_empty() { "Môn học".to_string() } else { name },
            credits,
            lecturer,
            schedule_raw: if sched_raw.is_empty() {
                format_sessions(&sessions)
            } else {
                sched_raw.replace('\n', "; ")
            },
            weeks_raw: if !weeks.is_empty() {
                format_weeks(&weeks)
            } else {
                weeks_raw
            },
            sessions,
            weeks,
            source: source.to_string(),
            confidence: avg_conf,
            warnings,
            ..CourseItem::default()
        }
        .normalize(),
    )
}

/// Format 2: DUT 'Các lớp bạn đã đăng ký' blue-header table.
fn parse_format2_registered(
    sess: &mut Session,
    vocab: &[char],
    rgb: &RgbImage,
    blue_rect: (u32, u32, u32, u32),
) -> Option<serde_json::Value> {
    let (tx0, hy0, tx1, hy1) = blue_rect;
    let (w, h) = rgb.dimensions();

    // 1. Detect vertical column dividers inside the blue header bar (bright vertical separator lines)
    let by0 = (hy0 + 2).min(hy1);
    let by1 = (by0 + 2).max(hy1.saturating_sub(1));
    let mut col_p25 = vec![0u8; w as usize];
    for x in 0..w {
        let mut vals = Vec::with_capacity((by1 - by0 + 1) as usize);
        for y in by0..=by1 {
            vals.push(luma(rgb.get_pixel(x, y)));
        }
        col_p25[x as usize] = percentile_u8(vals, 25);
    }
    let med = median_blur_1d(&col_p25, 7);
    let mut div_idx = Vec::new();
    for x in (tx0 + 8)..tx1.saturating_sub(8) {
        if (col_p25[x as usize] as f32 - med[x as usize]) > 7.0 {
            div_idx.push(x as usize);
        }
    }
    let mut col_xs = vec![tx0];
    for (_, _, c) in cluster_indices(&div_idx, 2) {
        let cu = c as u32;
        if cu >= col_xs.last().copied().unwrap() + 14 {
            col_xs.push(cu);
        }
    }
    if tx1 >= col_xs.last().copied().unwrap() + 14 {
        col_xs.push(tx1);
    }
    if col_xs.len() < 5 {
        return None;
    }

    // 2. Detect row Y boundaries below the blue header
    let data_top = (hy1 + 1).min(h.saturating_sub(1));
    let sx0 = (tx0 + 10).min(w.saturating_sub(10));
    let sx1 = (tx1.saturating_sub(10)).max(sx0 + 20).min(w);
    let sh = (h - data_top) as usize;
    if sh < 16 {
        return None;
    }

    let mut row_med = vec![255.0f32; sh];
    let mut row_dark_frac = vec![0.0f32; sh];
    let mut row_light_border_frac = vec![0.0f32; sh];
    let sw = (sx1 - sx0) as f32;

    for dy in 0..sh {
        let y = data_top + dy as u32;
        let mut vals = Vec::with_capacity((sx1 - sx0) as usize);
        let mut dark = 0u32;
        let mut borderish = 0u32;
        for x in sx0..sx1 {
            let lv = luma(rgb.get_pixel(x, y));
            vals.push(lv);
            if lv < 205 {
                dark += 1;
            }
            if lv < 246 {
                borderish += 1;
            }
        }
        row_med[dy] = percentile_u8(vals, 50) as f32;
        row_dark_frac[dy] = dark as f32 / sw;
        row_light_border_frac[dy] = borderish as f32 / sw;
    }

    let mut sep_ys = Vec::new();
    for dy in 12..sh.saturating_sub(2) {
        if row_dark_frac[dy] >= 0.08 {
            continue;
        }
        let ref_v = row_med[dy.saturating_sub(3)].min(row_med[(dy + 3).min(sh - 1)]);
        if (ref_v - row_med[dy] >= 3.0) || (row_med[dy] < 245.0 && row_light_border_frac[dy] > 0.65) {
            sep_ys.push(data_top as usize + dy);
        }
    }

    let mut row_ys = vec![data_top];
    for (_, _, cy) in cluster_indices(&sep_ys, 3) {
        let cy_u = cy as u32;
        if cy_u >= row_ys.last().copied().unwrap() + 18 {
            row_ys.push(cy_u);
        }
    }
    if h >= row_ys.last().copied().unwrap() + 18 {
        row_ys.push(h - 1);
    }

    // Fallback: cluster ink runs in column 1 (Mã LHP) if row separators were very faint
    if row_ys.len() <= 2 && col_xs.len() >= 3 {
        let cx0 = col_xs[1] + 2;
        let cx1 = col_xs[2].saturating_sub(2).max(cx0 + 4);
        let mut ink_ys = Vec::new();
        for y in data_top..h {
            for x in cx0..cx1 {
                if luma(rgb.get_pixel(x, y)) < 200 {
                    ink_ys.push(y as usize);
                    break;
                }
            }
        }
        let runs = cluster_indices(&ink_ys, 4);
        if !runs.is_empty() {
            row_ys.clear();
            row_ys.push((runs[0].0 as u32).saturating_sub(8).max(data_top));
            for pair in runs.windows(2) {
                row_ys.push(((pair[0].1 + pair[1].0) / 2) as u32);
            }
            row_ys.push(((runs.last().unwrap().1 as u32) + 8).min(h - 1));
        }
    }

    // 3. OCR white-on-blue headers (invert to dark-on-white)
    let mut headers = Vec::new();
    for ci in 0..(col_xs.len() - 1) {
        let patch = image::imageops::crop_imm(rgb, col_xs[ci], hy0, col_xs[ci + 1] - col_xs[ci], hy1 - hy0 + 1).to_image();
        let inv = invert_rgb(&patch);
        let (htxt, _) = ocr_cell(sess, vocab, &inv, " ");
        headers.push(htxt);
    }

    let fallback = HashMap::from([
        ("code", 1usize),
        ("name", 2),
        ("credits", 3),
        ("lecturer", 4),
        ("schedule", 5),
        ("weeks", 6),
    ]);
    let col_map = map_ocr_headers(&headers, &fallback);
    let col_map = refine_col_map_from_rows(sess, vocab, rgb, &row_ys, &col_xs, col_map);

    let mut courses = Vec::new();
    let mut raw_lines = Vec::new();
    for r in 0..(row_ys.len() - 1) {
        let (y0, y1) = (row_ys[r], row_ys[r + 1]);
        if y1 < y0 + 14 {
            continue;
        }
        let mut cells = HashMap::new();
        let mut scores = Vec::new();
        for field in ["code", "name", "credits", "lecturer", "schedule", "weeks"] {
            if let Some(&ci) = col_map.get(field) {
                if ci + 1 < col_xs.len() {
                    let patch = image::imageops::crop_imm(rgb, col_xs[ci], y0, col_xs[ci + 1] - col_xs[ci], y1 - y0).to_image();
                    let sep = if field == "schedule" { "\n" } else { " " };
                    let (txt, sc) = ocr_cell(sess, vocab, &patch, sep);
                    if !txt.is_empty() {
                        scores.push(sc);
                    }
                    cells.insert(field, txt);
                }
            }
        }
        if let Some(item) = build_course_from_cells(&cells, &scores, "dut_registered_img") {
            raw_lines.push(format!("{} | {} | {}", item.code, item.name, item.schedule_raw));
            courses.push(item);
        }
    }

    Some(serde_json::json!({
        "format": "dut_registered_img",
        "format_label": "Ảnh bảng ĐKTC (DUT · Rust ONNX)",
        "raw_lines": raw_lines,
        "courses": courses,
        "row_count": courses.len(),
    }))
}

/// Format 1: DUT 'Lịch học' gray-grid table with 2-row header & optional yellow footer.
fn parse_format1_schedule(
    sess: &mut Session,
    vocab: &[char],
    rgb: &RgbImage,
) -> Option<serde_json::Value> {
    let (w, h) = rgb.dimensions();
    if w < 160 || h < 80 {
        return None;
    }
    let xp0 = (w * 5 / 100) as u32;
    let xp1 = (w * 90 / 100).max(xp0 + 20).min(w);
    let probe_w = (xp1 - xp0) as usize;

    // Detect horizontal grid lines (<248 across >65% width)
    let mut h_idx = Vec::new();
    let mut footer_y = h;
    for y in 0..h {
        let mut non_white = 0usize;
        let mut yellow = 0usize;
        for x in xp0..xp1 {
            let p = rgb.get_pixel(x, y);
            if luma(p) < 248 {
                non_white += 1;
            }
            if (p[0] as i32 - p[2] as i32) > 15 && p[1] > 195 && p[0] > 195 {
                yellow += 1;
            }
        }
        if non_white * 100 > probe_w * 65 {
            h_idx.push(y as usize);
        }
        if footer_y == h && yellow * 100 > probe_w * 50 {
            footer_y = y;
        }
    }

    let h_runs = cluster_indices(&h_idx, 1);
    if h_runs.len() < 4 {
        return None;
    }

    let mut all_bounds = Vec::new();
    for (s, e, c) in h_runs {
        if e - s + 1 <= 3 {
            all_bounds.push(c as u32);
        } else {
            all_bounds.push(s as u32);
            all_bounds.push(e as u32);
        }
    }
    all_bounds.sort_unstable();
    all_bounds.dedup();
    let cand_ys: Vec<u32> = all_bounds.into_iter().filter(|&y| y <= footer_y + 2).collect();
    if cand_ys.len() < 3 {
        return None;
    }

    // Locate header_bottom (last shaded row < 251 before white data rows)
    let mut header_top = cand_ys[0];
    let mut header_bottom: Option<u32> = None;
    for pair in cand_ys.windows(2) {
        let (y0, y1) = (pair[0], pair[1]);
        if y1 < y0 + 14 {
            continue;
        }
        let mut vals = Vec::new();
        for y in (y0 + 2)..y1.saturating_sub(1) {
            for x in (xp0..xp1).step_by(3) {
                vals.push(luma(rgb.get_pixel(x, y)));
            }
        }
        let bg = percentile_u8(vals, 80);
        if bg < 251 {
            header_top = y0;
            header_bottom = Some(y1);
        } else if header_bottom.is_some() {
            break;
        }
    }
    let header_bottom = header_bottom.unwrap_or(cand_ys[1]);

    let mut data_ys = vec![header_bottom];
    for &y in &cand_ys {
        if y > header_bottom && y <= footer_y + 2 && y >= data_ys.last().copied().unwrap() + 14 {
            data_ys.push(y);
        }
    }
    if data_ys.len() < 2 {
        return None;
    }

    // Detect vertical grid lines inside data rows
    let dy0 = data_ys[0] + 2;
    let dy1 = data_ys.last().copied().unwrap().saturating_sub(2);
    if dy1 <= dy0 + 4 {
        return None;
    }
    let dh = (dy1 - dy0) as usize;
    let mut v_idx = Vec::new();
    for x in 0..w {
        let mut cnt = 0usize;
        for y in dy0..dy1 {
            if luma(rgb.get_pixel(x, y)) < 248 {
                cnt += 1;
            }
        }
        if cnt * 100 > dh * 65 {
            v_idx.push(x as usize);
        }
    }
    let mut col_xs = Vec::new();
    for (_, _, c) in cluster_indices(&v_idx, 1) {
        let cu = c as u32;
        if col_xs.is_empty() || cu >= col_xs.last().copied().unwrap() + 12 {
            col_xs.push(cu);
        }
    }
    if col_xs.len() < 7 {
        return None;
    }

    let hy0 = header_top.min(header_bottom.saturating_sub(10));
    let mut headers = Vec::new();
    for ci in 0..(col_xs.len() - 1) {
        let patch = image::imageops::crop_imm(rgb, col_xs[ci], hy0, col_xs[ci + 1] - col_xs[ci], header_bottom - hy0).to_image();
        let (htxt, _) = ocr_cell(sess, vocab, &patch, " ");
        headers.push(htxt);
    }

    let fallback = HashMap::from([
        ("code", 1usize),
        ("name", 2),
        ("credits", 3),
        ("lecturer", 6),
        ("schedule", 7),
        ("weeks", 8),
    ]);
    let col_map = map_ocr_headers(&headers, &fallback);
    let col_map = refine_col_map_from_rows(sess, vocab, rgb, &data_ys, &col_xs, col_map);

    let mut courses = Vec::new();
    let mut raw_lines = Vec::new();
    for r in 0..(data_ys.len() - 1) {
        let (y0, y1) = (data_ys[r], data_ys[r + 1]);
        if y1 < y0 + 12 {
            continue;
        }
        let mut cells = HashMap::new();
        let mut scores = Vec::new();
        for field in ["code", "name", "credits", "lecturer", "schedule", "weeks"] {
            if let Some(&ci) = col_map.get(field) {
                if ci + 1 < col_xs.len() {
                    let patch = image::imageops::crop_imm(rgb, col_xs[ci], y0, col_xs[ci + 1] - col_xs[ci], y1 - y0).to_image();
                    let sep = if field == "schedule" { "\n" } else { " " };
                    let (txt, sc) = ocr_cell(sess, vocab, &patch, sep);
                    if !txt.is_empty() {
                        scores.push(sc);
                    }
                    cells.insert(field, txt);
                }
            }
        }
        if let Some(item) = build_course_from_cells(&cells, &scores, "dut_schedule_img") {
            raw_lines.push(format!("{} | {} | {}", item.code, item.name, item.schedule_raw));
            courses.push(item);
        }
    }

    if courses.is_empty() {
        return None;
    }
    Some(serde_json::json!({
        "format": "dut_schedule_img",
        "format_label": "Ảnh bảng Lịch học (DUT · Rust ONNX)",
        "raw_lines": raw_lines,
        "courses": courses,
        "row_count": courses.len(),
    }))
}

fn parse_generic_fallback(
    sess: &mut Session,
    vocab: &[char],
    rgb: &RgbImage,
    crop_top: Option<u32>,
) -> serde_json::Value {
    let (orig_w, orig_h) = rgb.dimensions();
    let work = if let Some(top) = crop_top {
        if top + 12 < orig_h {
            image::imageops::crop_imm(rgb, 0, top, orig_w, orig_h - top).to_image()
        } else {
            rgb.clone()
        }
    } else {
        rgb.clone()
    };
    let (w, _) = work.dimensions();
    let row_bands = segment_horizontal_bands(&work);

    let mut raw_lines = Vec::new();
    let mut parsed_rows = Vec::new();
    for (y0, y1) in row_bands {
        if y1 <= y0 + 5 {
            continue;
        }
        let row_crop = image::imageops::crop_imm(&work, 0, y0, w, y1 - y0).to_image();
        let col_bands = segment_vertical_cells(&row_crop);
        let mut row_texts = Vec::new();
        for (x0, x1) in col_bands {
            if x1 <= x0 + 4 {
                continue;
            }
            let cell = image::imageops::crop_imm(&row_crop, x0, 0, x1 - x0, y1 - y0).to_image();
            if let Ok((txt, conf)) = recognize_viet_line(sess, &cell, vocab) {
                let clean = txt.trim().to_string();
                if !clean.is_empty() && conf >= 0.25 {
                    row_texts.push((clean, conf));
                }
            }
        }
        if !row_texts.is_empty() {
            raw_lines.push(
                row_texts
                    .iter()
                    .map(|(t, _)| t.as_str())
                    .collect::<Vec<_>>()
                    .join(" | "),
            );
            parsed_rows.push(row_texts);
        }
    }

    let courses = extract_courses_from_generic_rows(&parsed_rows);
    serde_json::json!({
        "format": "native_rust_ocr",
        "format_label": "Ảnh bảng (Nhận diện tổng quát · Rust ONNX)",
        "raw_lines": raw_lines,
        "courses": courses,
        "row_count": courses.len(),
    })
}

fn segment_horizontal_bands(rgb: &RgbImage) -> Vec<(u32, u32)> {
    let (w, h) = rgb.dimensions();
    if w == 0 || h == 0 {
        return Vec::new();
    }
    let mut row_ink = vec![0u32; h as usize];
    for y in 0..h {
        let mut cnt = 0u32;
        for x in 0..w {
            if luma(rgb.get_pixel(x, y)) < 195 {
                cnt += 1;
            }
        }
        if cnt > 2 && cnt < (w * 88 / 100) {
            row_ink[y as usize] = cnt;
        }
    }
    let mut bands = Vec::new();
    let mut in_band = false;
    let mut start = 0u32;
    let mut gap = 0u32;
    for y in 0..h {
        if row_ink[y as usize] > 0 {
            if !in_band {
                start = y.saturating_sub(2);
                in_band = true;
            }
            gap = 0;
        } else if in_band {
            gap += 1;
            if gap >= 4 {
                let end = (y + 2 - gap).min(h);
                if end > start + 6 {
                    bands.push((start, end));
                }
                in_band = false;
                gap = 0;
            }
        }
    }
    if in_band {
        bands.push((start, h));
    }
    if bands.is_empty() && h > 8 {
        bands.push((0, h));
    }
    bands
}

fn segment_vertical_cells(row: &RgbImage) -> Vec<(u32, u32)> {
    let (w, h) = row.dimensions();
    if w == 0 || h == 0 {
        return Vec::new();
    }
    let mut col_ink = vec![0u32; w as usize];
    for x in 0..w {
        let mut cnt = 0u32;
        for y in 0..h {
            if luma(row.get_pixel(x, y)) < 195 {
                cnt += 1;
            }
        }
        if cnt > 0 && cnt < (h * 90 / 100).max(2) {
            col_ink[x as usize] = cnt;
        }
    }
    let min_cell_gap = (h / 2).clamp(12, 32);
    let mut cells = Vec::new();
    let mut in_cell = false;
    let mut start = 0u32;
    let mut gap = 0u32;
    for x in 0..w {
        if col_ink[x as usize] > 0 {
            if !in_cell {
                start = x.saturating_sub(3);
                in_cell = true;
            }
            gap = 0;
        } else if in_cell {
            gap += 1;
            if gap >= min_cell_gap {
                let end = (x + 3 - gap).min(w);
                if end > start + 5 {
                    cells.push((start, end));
                }
                in_cell = false;
                gap = 0;
            }
        }
    }
    if in_cell {
        cells.push((start, w));
    }
    if cells.is_empty() {
        cells.push((0, w));
    }
    cells
}

fn recognize_viet_line(
    sess: &mut Session,
    crop: &RgbImage,
    vocab: &[char],
) -> Result<(String, f32), String> {
    let (cw, ch) = crop.dimensions();
    if cw <= 1 || ch <= 1 {
        return Ok((String::new(), 0.0));
    }

    let pad_x = 6u32;
    let pad_y = 3u32;
    let mut padded =
        RgbImage::from_pixel(cw + pad_x * 2, ch + pad_y * 2, image::Rgb([255, 255, 255]));
    image::imageops::overlay(&mut padded, crop, pad_x as i64, pad_y as i64);

    let (pw, ph) = padded.dimensions();
    let mut nw = ((VIET_HEIGHT as f32) * (pw as f32) / (ph as f32)).ceil() as u32;
    nw = ((nw + VIET_W_STRIDE - 1) / VIET_W_STRIDE) * VIET_W_STRIDE;
    let tw = nw.clamp(VIET_W_MIN, VIET_W_MAX);
    let filter = if ph > VIET_HEIGHT {
        FilterType::Triangle
    } else {
        FilterType::CatmullRom
    };
    let resized = image::imageops::resize(&padded, tw, VIET_HEIGHT, filter);

    let mut input = Array4::<f32>::zeros((1, 3, VIET_HEIGHT as usize, tw as usize));
    for y in 0..VIET_HEIGHT {
        for x in 0..tw {
            let px = resized.get_pixel(x, y);
            input[[0, 0, y as usize, x as usize]] = (px[0] as f32 / 255.0 - 0.5) / 0.5;
            input[[0, 1, y as usize, x as usize]] = (px[1] as f32 / 255.0 - 0.5) / 0.5;
            input[[0, 2, y as usize, x as usize]] = (px[2] as f32 / 255.0 - 0.5) / 0.5;
        }
    }

    let tensor = Tensor::from_array(input).map_err(|e| format!("ORT tensor error: {}", e))?;
    let outputs = sess
        .run(ort::inputs![tensor])
        .map_err(|e| format!("ORT inference error: {}", e))?;
    let arr = outputs[0]
        .try_extract_array::<f32>()
        .map_err(|e| format!("ORT output extract error: {}", e))?;

    let shape = arr.shape();
    if shape.len() != 3 {
        return Ok((String::new(), 0.0));
    }
    let timesteps = shape[1];
    let num_classes = shape[2];

    let mut text = String::new();
    let mut prev_id = 0usize;
    let mut conf_sum = 0.0f32;
    let mut conf_cnt = 0usize;

    for t in 0..timesteps {
        let mut best_id = 0usize;
        let mut best_val = f32::NEG_INFINITY;
        for c in 0..num_classes {
            let v = arr[[0, t, c]];
            if v > best_val {
                best_val = v;
                best_id = c;
            }
        }
        let mut sum_exp = 0.0f32;
        for c in 0..num_classes {
            sum_exp += (arr[[0, t, c]] - best_val).exp();
        }
        let prob = 1.0 / sum_exp.max(1e-6);

        if best_id != 0 && best_id != prev_id {
            if let Some(&ch) = vocab.get(best_id - 1) {
                text.push(ch);
                conf_sum += prob;
                conf_cnt += 1;
            }
        }
        prev_id = best_id;
    }

    let avg_conf = if conf_cnt > 0 {
        conf_sum / conf_cnt as f32
    } else {
        0.0
    };
    Ok((text.trim().to_string(), avg_conf))
}

fn extract_courses_from_generic_rows(rows: &[Vec<(String, f32)>]) -> Vec<CourseItem> {
    let code_re = Regex::new(r"^\d{6,}(?:[.\s]\d+){1,3}[A-Za-z]?$").unwrap();
    let sched_day_re = Regex::new(r"(?i)(?:thu|cn)\s*[2-8]?").unwrap();
    let sched_per_re = Regex::new(r"\d{1,2}\s*-\s*\d{1,2}").unwrap();
    let weeks_re = Regex::new(r"^[\d\-;,\s]{2,24}$").unwrap();
    let credits_re = Regex::new(r"^\d+(?:[.,]\d+)?$").unwrap();

    let mut courses = Vec::new();
    for row in rows {
        let mut cells = HashMap::new();
        let mut scores = Vec::new();
        let mut others = Vec::new();
        for (txt, conf) in row {
            scores.push(*conf);
            let t = txt.trim();
            let tn = strip_accents(t).to_lowercase();
            if !cells.contains_key("code") && code_re.is_match(t) {
                cells.insert("code", t.to_string());
            } else if !cells.contains_key("schedule") && sched_day_re.is_match(&tn) && sched_per_re.is_match(t) {
                cells.insert("schedule", t.to_string());
            } else if !cells.contains_key("weeks") && weeks_re.is_match(t) && t.contains('-') {
                cells.insert("weeks", t.to_string());
            } else if !cells.contains_key("credits") && credits_re.is_match(t) {
                cells.insert("credits", t.to_string());
            } else {
                others.push(t.to_string());
            }
        }
        if !cells.contains_key("code") && !cells.contains_key("schedule") {
            continue;
        }
        if let Some(n) = others.first() {
            cells.insert("name", n.clone());
        }
        if let Some(l) = others.get(1) {
            cells.insert("lecturer", l.clone());
        }
        if let Some(item) = build_course_from_cells(&cells, &scores, "generic_img") {
            courses.push(item);
        }
    }
    courses
}
