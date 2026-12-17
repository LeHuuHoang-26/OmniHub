//! Native Rust Offline OCR Engine for LumiScan:
//! Uses `ort` (load-dynamic ONNX Runtime) + `image` + `ndarray` with VieSVTR v7 Vietnamese CTC
//! recognizer and fast projection-based table/line segmentation (zero OpenCV / zero Python!).

use super::models::CourseItem;
use super::schedule::{format_sessions, format_weeks, parse_dut_text_schedule, parse_weeks, strip_accents};
use crate::paths::{find_ocr_model, find_onnxruntime_dll};
use image::imageops::FilterType;
use image::{DynamicImage, RgbImage};
use ndarray::Array4;
use ort::environment::Environment;
use ort::session::Session;
use ort::value::Tensor;
use regex::Regex;
use serde::Serialize;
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
        let mut g = self.inner.lock().map_err(|_| "OCR mutex poisoned".to_string())?;
        g.busy = true;
        let load_res = Self::ensure_loaded_locked(&mut g);
        if let Err(e) = load_res {
            g.busy = false;
            g.last_error = e.clone();
            return Err(e);
        }

        let vocab: Vec<char> = VIETOCR_VOCAB.chars().collect();
        let rgb = img.to_rgb8();
        let (orig_w, orig_h) = rgb.dimensions();

        // Detect DUT royal-blue header bar if present and crop directly to data rows below it
        let header_y = detect_blue_header_bottom(&rgb);
        let work_rgb = if let Some(hy) = header_y {
            if hy + 12 < orig_h {
                image::imageops::crop_imm(&rgb, 0, hy, orig_w, orig_h - hy).to_image()
            } else {
                rgb.clone()
            }
        } else {
            rgb.clone()
        };
        let (w, _h) = work_rgb.dimensions();

        // Detect vertical table gridlines across the table body (if bordered)
        let grid_cols = detect_vertical_grid_columns(&work_rgb);

        // Segment horizontal text/table rows via ink projection (skipping solid header/border lines)
        let row_bands = segment_horizontal_bands(&work_rgb);
        let sess = g.viet_session.as_mut().unwrap();

        let mut raw_lines: Vec<String> = Vec::new();
        let mut parsed_rows: Vec<Vec<(String, f32)>> = Vec::new();

        for (y0, y1) in row_bands {
            if y1 <= y0 + 5 {
                continue;
            }
            let row_crop = image::imageops::crop_imm(&work_rgb, 0, y0, w, y1 - y0).to_image();
            let col_bands = if grid_cols.len() >= 3 {
                grid_cols.clone()
            } else {
                segment_vertical_cells(&row_crop)
            };
            let mut row_texts: Vec<(String, f32)> = Vec::new();
            for (x0, x1) in col_bands {
                if x1 <= x0 + 4 {
                    continue;
                }
                let cell = image::imageops::crop_imm(&row_crop, x0, 0, x1 - x0, y1 - y0).to_image();
                if let Ok((txt, conf)) = recognize_viet_line(sess, &cell, &vocab) {
                    let clean = txt.trim().to_string();
                    if !clean.is_empty() && conf >= 0.25 {
                        row_texts.push((clean, conf));
                    }
                }
            }
            if !row_texts.is_empty() {
                let joined = row_texts
                    .iter()
                    .map(|(t, _)| t.as_str())
                    .collect::<Vec<_>>()
                    .join(" | ");
                raw_lines.push(joined);
                parsed_rows.push(row_texts);
            }
        }

        g.last_used = Some(Instant::now());
        g.busy = false;

        let courses = extract_courses_from_ocr_rows(&parsed_rows);
        let format_label = if header_y.is_some() {
            "Ảnh bảng DUT (Rust Native ONNX VieSVTR)"
        } else {
            "Ảnh bảng (Rust Native ONNX VieSVTR)"
        };
        Ok(serde_json::json!({
            "format": "native_rust_ocr",
            "format_label": format_label,
            "image_size": [orig_w, orig_h],
            "grid_columns": grid_cols.len(),
            "blue_header_detected": header_y.is_some(),
            "raw_lines": raw_lines,
            "courses": courses,
            "row_count": courses.len(),
        }))
    }
}

fn detect_blue_header_bottom(rgb: &RgbImage) -> Option<u32> {
    let (w, h) = rgb.dimensions();
    if w < 100 || h < 60 {
        return None;
    }
    let scan_limit = (h / 2).max(80).min(h);
    let mut in_blue = false;
    let mut start = 0u32;
    let mut best: Option<(u32, u32)> = None;
    for y in 0..scan_limit {
        let mut blue_cnt = 0u32;
        for x in 0..w {
            let p = rgb.get_pixel(x, y);
            let (r, g, b) = (p[0] as i32, p[1] as i32, p[2] as i32);
            if b > 100 && b - r >= 28 && b - g >= 10 {
                blue_cnt += 1;
            }
        }
        if blue_cnt > w * 45 / 100 {
            if !in_blue {
                start = y;
                in_blue = true;
            }
        } else if in_blue {
            if y - start >= 14 {
                best = Some((start, y + 1));
                break;
            }
            in_blue = false;
        }
    }
    let _ = best.map(|(s, e)| (s, e));
    best.map(|(_, e)| e)
}

fn detect_vertical_grid_columns(rgb: &RgbImage) -> Vec<(u32, u32)> {
    let (w, h) = rgb.dimensions();
    if w < 120 || h < 30 {
        return Vec::new();
    }
    let mut separators = Vec::new();
    let mut in_sep = false;
    for x in 0..w {
        let mut border_cnt = 0u32;
        for y in 0..h {
            let p = rgb.get_pixel(x, y);
            let lum = (0.299 * p[0] as f32 + 0.587 * p[1] as f32 + 0.114 * p[2] as f32) as u8;
            if lum < 228 {
                border_cnt += 1;
            }
        }
        if border_cnt >= h * 72 / 100 {
            if !in_sep {
                separators.push(x);
                in_sep = true;
            }
        } else {
            in_sep = false;
        }
    }
    if separators.len() < 4 {
        return Vec::new();
    }
    let mut cols = Vec::new();
    for pair in separators.windows(2) {
        let x0 = pair[0] + 2;
        let x1 = pair[1].saturating_sub(2);
        if x1 > x0 + 8 {
            cols.push((x0, x1));
        }
    }
    cols
}

fn is_ink_pixel(p: &image::Rgb<u8>) -> bool {
    let lum = (0.299 * p[0] as f32 + 0.587 * p[1] as f32 + 0.114 * p[2] as f32) as u8;
    lum < 195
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
            if is_ink_pixel(rgb.get_pixel(x, y)) {
                cnt += 1;
            }
        }
        // Ignore pure solid grid border lines (>88% ink across entire width)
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
            if is_ink_pixel(row.get_pixel(x, y)) {
                cnt += 1;
            }
        }
        // Ignore solid vertical gridlines (>90% of row height)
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

    // Pad with white border (matching Python VieSVTR preprocessing)
    let pad_x = 6u32;
    let pad_y = 3u32;
    let mut padded = RgbImage::from_pixel(cw + pad_x * 2, ch + pad_y * 2, image::Rgb([255, 255, 255]));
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
        // Softmax probability for best_id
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

fn extract_courses_from_ocr_rows(rows: &[Vec<(String, f32)>]) -> Vec<CourseItem> {
    let code_re = Regex::new(r"^\d{6,}(?:[.\s]\d+){1,3}[A-Za-z]?$").unwrap();
    let sched_day_re = Regex::new(r"(?i)(?:thu|cn)\s*[2-8]?").unwrap();
    let sched_per_re = Regex::new(r"\d{1,2}\s*-\s*\d{1,2}").unwrap();
    let weeks_re = Regex::new(r"^[\d\-;,\s]{2,24}$").unwrap();
    let credits_re = Regex::new(r"^\d+(?:[.,]\d+)?$").unwrap();

    let mut courses = Vec::new();
    for row in rows {
        let mut code = String::new();
        let mut sched = String::new();
        let mut weeks_raw = String::new();
        let mut credits: Option<f64> = None;
        let mut others: Vec<String> = Vec::new();
        let mut conf_sum = 0.0f64;

        for (txt, conf) in row {
            conf_sum += *conf as f64;
            let t = txt.trim();
            let tn = strip_accents(t).to_lowercase();
            if code.is_empty() && code_re.is_match(t) {
                code = t.to_string();
            } else if sched.is_empty() && sched_day_re.is_match(&tn) && sched_per_re.is_match(t) {
                sched = t.to_string();
            } else if weeks_raw.is_empty() && weeks_re.is_match(t) && t.contains('-') {
                weeks_raw = t.to_string();
            } else if credits.is_none() && credits_re.is_match(t) {
                if let Ok(v) = t.replace(',', ".").parse::<f64>() {
                    if v <= 15.0 {
                        credits = Some(v);
                    }
                }
            } else {
                others.push(t.to_string());
            }
        }

        if code.is_empty() && sched.is_empty() {
            continue;
        }
        let sessions = parse_dut_text_schedule(&sched);
        let weeks = parse_weeks(&weeks_raw);
        let name = others.first().cloned().unwrap_or_else(|| code.clone());
        let lecturer = others.get(1).cloned().unwrap_or_default();
        let avg_conf = if !row.is_empty() {
            conf_sum / row.len() as f64
        } else {
            0.8
        };

        courses.push(
            CourseItem {
                id: uuid::Uuid::new_v4().to_string(),
                code,
                name,
                credits,
                lecturer,
                schedule_raw: if sched.is_empty() {
                    format_sessions(&sessions)
                } else {
                    sched
                },
                weeks_raw: if weeks_raw.is_empty() {
                    format_weeks(&weeks)
                } else {
                    weeks_raw
                },
                sessions,
                weeks,
                source: "ocr_rust".to_string(),
                confidence: avg_conf,
                ..CourseItem::default()
            }
            .normalize(),
        );
    }
    courses
}
