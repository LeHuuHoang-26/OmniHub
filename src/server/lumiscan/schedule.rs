//! DUT schedule/week parser, conflict detector, and native Rust Excel (.xlsx/.xls) + CSV reader.

use super::models::{day_label, CourseItem, Session};
use calamine::{open_workbook_auto, Data, Reader};
use regex::Regex;
use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use unicode_normalization::UnicodeNormalization;

pub fn strip_accents(text: &str) -> String {
    let replaced = text.replace('đ', "d").replace('Đ', "D");
    replaced
        .nfkd()
        .filter(|c| !unicode_normalization::char::is_combining_mark(*c))
        .collect()
}

pub fn normalize_header(text: &str) -> String {
    let s = strip_accents(text).to_lowercase();
    let re = Regex::new(r"[*:\s._\-/()]+").unwrap();
    re.replace_all(&s, " ").trim().to_string()
}

fn clean_digit_token(token: &str) -> String {
    token
        .trim()
        .chars()
        .map(|c| match c {
            'O' | 'o' | 'Q' => '0',
            'l' | 'I' | '|' => '1',
            'S' | 's' => '5',
            'B' => '8',
            'Z' | 'z' => '2',
            other => other,
        })
        .collect()
}

pub fn parse_weeks(text: &str) -> Vec<u32> {
    let raw = text.trim();
    if raw.is_empty() {
        return Vec::new();
    }
    let cleaned = clean_digit_token(raw);
    let sep_re = Regex::new(r"[,:|/\s]+").unwrap();
    let dash_re = Regex::new(r"[–—−_~]+").unwrap();
    let range_re = Regex::new(r"^(\d{1,2})-(\d{1,2})$").unwrap();
    let single_re = Regex::new(r"^(\d{1,2})$").unwrap();
    let any_range_re = Regex::new(r"(\d{1,2})-(\d{1,2})").unwrap();

    let sep_norm = sep_re.replace_all(&cleaned, ";");
    let norm = dash_re.replace_all(&sep_norm, "-");
    let mut weeks = BTreeSet::new();
    for part in norm.split(';') {
        let p = part.trim();
        if p.is_empty() {
            continue;
        }
        if let Some(cap) = range_re.captures(p) {
            let mut a: u32 = cap[1].parse().unwrap_or(0);
            let mut b: u32 = cap[2].parse().unwrap_or(0);
            if a > b {
                std::mem::swap(&mut a, &mut b);
            }
            if (1..=60).contains(&a) && (1..=60).contains(&b) {
                for w in a..=b {
                    weeks.insert(w);
                }
            }
            continue;
        }
        if let Some(cap) = single_re.captures(p) {
            let w: u32 = cap[1].parse().unwrap_or(0);
            if (1..=60).contains(&w) {
                weeks.insert(w);
            }
            continue;
        }
        for cap in any_range_re.captures_iter(p) {
            let mut a: u32 = cap[1].parse().unwrap_or(0);
            let mut b: u32 = cap[2].parse().unwrap_or(0);
            if a > b {
                std::mem::swap(&mut a, &mut b);
            }
            if (1..=60).contains(&a) && (1..=60).contains(&b) {
                for w in a..=b {
                    weeks.insert(w);
                }
            }
        }
    }
    weeks.into_iter().collect()
}

pub fn format_weeks(weeks: &[u32]) -> String {
    let uniq: Vec<u32> = weeks
        .iter()
        .copied()
        .filter(|&w| (1..=60).contains(&w))
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    if uniq.is_empty() {
        return String::new();
    }
    let mut ranges = Vec::new();
    let mut start = uniq[0];
    let mut prev = uniq[0];
    for &w in &uniq[1..] {
        if w == prev + 1 {
            prev = w;
        } else {
            ranges.push(format!("{}-{}", start, prev));
            start = w;
            prev = w;
        }
    }
    if start != prev {
        ranges.push(format!("{}-{}", start, prev));
    } else {
        ranges.push(format!("{}", start));
    }
    ranges.join(";")
}

fn clean_room(room: &str) -> String {
    let mut r = room
        .trim()
        .trim_matches(|c| matches!(c, '/' | '\\' | ';' | ',' | ':' | ' '))
        .to_string();
    while r.ends_with('/') || r.ends_with('\\') {
        r.pop();
    }
    r = r.trim().to_string();
    let re = Regex::new(r"^8(\d{3}(?:[A-Za-z0-9.]*)?)$").unwrap();
    if let Some(cap) = re.captures(&r) {
        return format!("B{}", &cap[1]);
    }
    r
}

fn parse_period_pair(text: &str) -> Option<(u8, u8)> {
    let cleaned = clean_digit_token(text);
    let dash_re = Regex::new(r"[–—−_~]+").unwrap();
    let s = dash_re.replace_all(&cleaned, "-");
    let pair_re = Regex::new(r"(\d{1,2})\s*-\s*(\d{1,2})").unwrap();
    if let Some(cap) = pair_re.captures(&s) {
        let mut sp: u8 = cap[1].parse().ok()?;
        let mut ep: u8 = cap[2].parse().ok()?;
        if (1..=16).contains(&sp) && (1..=16).contains(&ep) {
            if ep < sp {
                std::mem::swap(&mut sp, &mut ep);
            }
            return Some((sp, ep));
        }
    }
    let one_re = Regex::new(r"(\d{1,2})").unwrap();
    if let Some(cap) = one_re.captures(&s) {
        let p: u8 = cap[1].parse().ok()?;
        if (1..=16).contains(&p) {
            return Some((p, p));
        }
    }
    None
}

fn parse_day_token(token: &str) -> Option<u8> {
    let s = strip_accents(token).to_lowercase();
    let s = s.split_whitespace().collect::<Vec<_>>().join(" ");
    if s.contains("cn") || s.contains("chu nhat") || s.contains("chunhat") {
        return Some(8);
    }
    let re = Regex::new(r"(?:thu?|1hu|t)\s*([2-8])").unwrap();
    if let Some(cap) = re.captures(&s) {
        return cap[1].parse().ok();
    }
    let d_re = Regex::new(r"\b([2-8])\b").unwrap();
    if let Some(cap) = d_re.captures(&s) {
        return cap[1].parse().ok();
    }
    None
}

pub fn parse_dut_excel_schedule(text: &str) -> Vec<Session> {
    let raw = text.trim();
    if raw.is_empty() {
        return Vec::new();
    }
    let lower = strip_accents(raw).to_lowercase();
    if lower.contains("th") || lower.contains("cn") {
        let thu_re = Regex::new(r"thu?\s*[2-8]").unwrap();
        if !raw.contains(';') || thu_re.is_match(&lower) {
            let parsed = parse_dut_text_schedule(raw);
            if !parsed.is_empty() {
                return parsed;
            }
        }
    }
    let mut sessions = Vec::new();
    let space_re = Regex::new(r"^\s*(\d{1,2}\s*-\s*\d{1,2})\s+(.+)$").unwrap();
    for (idx, slot) in raw.split(';').take(7).enumerate() {
        let slot = slot.trim();
        if slot.is_empty() {
            continue;
        }
        let day = (idx + 2) as u8;
        for item in slot.split('|').map(str::trim).filter(|s| !s.is_empty()) {
            let (p_part, r_part) = if let Some((p, r)) = item.split_once(',') {
                (p, r)
            } else if let Some(cap) = space_re.captures(item) {
                (cap.get(1).unwrap().as_str(), cap.get(2).unwrap().as_str())
            } else {
                (item, "")
            };
            if let Some((sp, ep)) = parse_period_pair(p_part) {
                sessions.push(Session {
                    day,
                    start_period: sp,
                    end_period: ep,
                    room: clean_room(r_part),
                });
            }
        }
    }
    sessions
}

pub fn parse_dut_text_schedule(text: &str) -> Vec<Session> {
    let raw = text.trim();
    if raw.is_empty() {
        return Vec::new();
    }
    let norm = strip_accents(raw).to_lowercase();
    if raw.matches(';').count() >= 4 && !norm.contains("thu") && !norm.contains("cn") {
        return parse_dut_excel_schedule(raw);
    }

    let chunk_re = Regex::new(r"[;\n|]+").unwrap();
    let dash_re = Regex::new(r"[–—−_~]+").unwrap();
    let pat_a = Regex::new(r"^\s*(.+?)\s*[:,.]\s*(\d{1,2}\s*-\s*\d{1,2})\s*[,.;:\s]\s*(.+?)\s*$").unwrap();
    let pat_b = Regex::new(r"^\s*(.+?)\s*[:,.]\s*(\d{1,2}\s*-\s*\d{1,2})\s*$").unwrap();
    let pat_c = Regex::new(r"(?i)(?:thu\s*|th\s*|1hu\s*|t|cn|chu\s*nhat)\s*([2-8])?[^0-9]*?(\d{1,2}\s*-\s*\d{1,2})\s*[,.;:\s]*([A-Za-z0-9.\-]+)?").unwrap();

    let mut sessions = Vec::new();
    for chunk in chunk_re.split(raw).map(str::trim).filter(|s| !s.is_empty()) {
        let c = dash_re.replace_all(chunk, "-");
        if let Some(cap) = pat_a.captures(&c) {
            if let (Some(day), Some((sp, ep))) = (parse_day_token(&cap[1]), parse_period_pair(&cap[2])) {
                sessions.push(Session {
                    day,
                    start_period: sp,
                    end_period: ep,
                    room: clean_room(&cap[3]),
                });
            }
            continue;
        }
        if let Some(cap) = pat_b.captures(&c) {
            if let (Some(day), Some((sp, ep))) = (parse_day_token(&cap[1]), parse_period_pair(&cap[2])) {
                sessions.push(Session {
                    day,
                    start_period: sp,
                    end_period: ep,
                    room: String::new(),
                });
            }
            continue;
        }
        let ascii_c = strip_accents(&c);
        if let Some(cap) = pat_c.captures(&ascii_c) {
            let day_tok = cap
                .get(1)
                .map(|m| m.as_str().to_string())
                .unwrap_or_else(|| {
                    let lc = ascii_c.to_lowercase();
                    if lc.contains("cn") || lc.contains("chu") {
                        "cn".to_string()
                    } else {
                        String::new()
                    }
                });
            if let (Some(day), Some((sp, ep))) = (parse_day_token(&day_tok), parse_period_pair(&cap[2])) {
                let room = cap.get(3).map(|m| clean_room(m.as_str())).unwrap_or_default();
                sessions.push(Session {
                    day,
                    start_period: sp,
                    end_period: ep,
                    room,
                });
            }
        }
    }
    sessions
}

pub fn format_sessions(sessions: &[Session]) -> String {
    sessions
        .iter()
        .map(|s| {
            let d = day_label(s.day);
            if s.room.is_empty() {
                format!("{}: {}-{}", d, s.start_period, s.end_period)
            } else {
                format!("{}: {}-{}, {}", d, s.start_period, s.end_period, s.room)
            }
        })
        .collect::<Vec<_>>()
        .join("; ")
}

pub fn detect_conflicts(courses: &[CourseItem]) -> Vec<serde_json::Value> {
    let mut conflicts = Vec::new();
    for i in 0..courses.len() {
        for j in (i + 1)..courses.len() {
            let a = &courses[i];
            let b = &courses[j];
            let weeks_overlap = a.weeks.is_empty()
                || b.weeks.is_empty()
                || a.weeks.iter().any(|w| b.weeks.contains(w));
            if !weeks_overlap {
                continue;
            }
            for sa in &a.sessions {
                for sb in &b.sessions {
                    if sa.day == sb.day
                        && sa.start_period <= sb.end_period
                        && sb.start_period <= sa.end_period
                    {
                        conflicts.push(serde_json::json!({
                            "course_a_id": a.id,
                            "course_a_name": a.name,
                            "course_b_id": b.id,
                            "course_b_name": b.name,
                            "day": sa.day,
                            "day_label": day_label(sa.day),
                            "periods": format!("{}-{}", sa.start_period.max(sb.start_period), sa.end_period.min(sb.end_period)),
                        }));
                    }
                }
            }
        }
    }
    conflicts
}

fn cell_to_string(cell: &Data) -> String {
    match cell {
        Data::Empty => String::new(),
        Data::String(s) => s.trim().to_string(),
        Data::Int(i) => i.to_string(),
        Data::Float(f) => {
            if (f.fract()).abs() < 1e-9 {
                format!("{}", *f as i64)
            } else {
                format!("{}", f)
            }
        }
        Data::Bool(b) => b.to_string(),
        other => format!("{}", other).trim().to_string(),
    }
}

pub struct ParsedExcelResult {
    pub courses: Vec<CourseItem>,
    pub sheet_names: Vec<String>,
    pub active_sheet: String,
    pub format_label: String,
}

fn split_csv_line(line: &str, sep: char) -> Vec<String> {
    let mut fields = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    let mut chars = line.chars().peekable();
    while let Some(c) = chars.next() {
        if in_quotes {
            if c == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    cur.push('"');
                } else {
                    in_quotes = false;
                }
            } else {
                cur.push(c);
            }
        } else if c == '"' {
            in_quotes = true;
        } else if c == sep {
            fields.push(cur.trim().to_string());
            cur.clear();
        } else {
            cur.push(c);
        }
    }
    fields.push(cur.trim().to_string());
    fields
}

/// Parse `.xlsx`/`.xls`/`.csv` timetable files completely offline in pure Rust via `calamine`.
pub fn parse_excel_file(path: &Path, wanted_sheet: Option<&str>) -> Result<ParsedExcelResult, String> {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();

    let (rows, sheet_names, active_sheet): (Vec<Vec<String>>, Vec<String>, String) = if ext == "csv"
    {
        let raw = std::fs::read_to_string(path).map_err(|e| format!("Không đọc được CSV: {}", e))?;
        let raw = raw.trim_start_matches('\u{feff}');
        let sep = if raw.lines().next().unwrap_or("").matches(';').count()
            > raw.lines().next().unwrap_or("").matches(',').count()
        {
            ';'
        } else {
            ','
        };
        let parsed_rows: Vec<Vec<String>> = raw
            .lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| split_csv_line(l, sep))
            .collect();
        (parsed_rows, vec!["CSV".to_string()], "CSV".to_string())
    } else {
        let mut wb = open_workbook_auto(path)
            .map_err(|e| format!("Không mở được file Excel: {}", e))?;
        let names = wb.sheet_names().to_vec();
        if names.is_empty() {
            return Err("File Excel không có trang tính nào.".to_string());
        }
        let target = wanted_sheet
            .filter(|s| !s.is_empty() && names.iter().any(|n| n == s))
            .map(str::to_string)
            .unwrap_or_else(|| names[0].clone());
        let range = wb
            .worksheet_range(&target)
            .map_err(|e| format!("Không đọc được sheet '{}': {}", target, e))?;
        let mut out_rows = Vec::new();
        for row in range.rows() {
            out_rows.push(row.iter().map(cell_to_string).collect());
        }
        (out_rows, names, target)
    };

    // Detect header row within first 20 rows
    let mut header_idx: Option<usize> = None;
    let mut col_map: HashMap<&'static str, usize> = HashMap::new();
    for (r_idx, row) in rows.iter().take(25).enumerate() {
        let mut map = HashMap::new();
        for (c_idx, cell) in row.iter().enumerate() {
            let h = normalize_header(cell);
            if h.is_empty() {
                continue;
            }
            if !map.contains_key("code")
                && (h.contains("ma lop") || h.contains("ma hp") || h.contains("ma mon") || h == "ma")
            {
                map.insert("code", c_idx);
            } else if !map.contains_key("name")
                && (h.contains("ten lop") || h.contains("ten hoc phan") || h.contains("ten mon") || h == "mon hoc")
            {
                map.insert("name", c_idx);
            } else if !map.contains_key("credits") && (h == "tc" || h.contains("tin chi") || h == "so tc") {
                map.insert("credits", c_idx);
            } else if !map.contains_key("lecturer") && (h.contains("giang vien") || h == "gv") {
                map.insert("lecturer", c_idx);
            } else if !map.contains_key("schedule")
                && (h.contains("thoi khoa bieu") || h == "tkb" || h.contains("lich hoc") || h.contains("thu tiet"))
            {
                map.insert("schedule", c_idx);
            } else if !map.contains_key("weeks") && (h.contains("tuan hoc") || h == "tuan") {
                map.insert("weeks", c_idx);
            } else if !map.contains_key("class_group") && (h.contains("lop sh") || h.contains("nhom") || h == "lop") {
                map.insert("class_group", c_idx);
            } else if !map.contains_key("max_students") && (h.contains("sl") || h.contains("si so")) {
                map.insert("max_students", c_idx);
            }
        }
        if map.contains_key("name") || (map.contains_key("code") && map.contains_key("schedule")) {
            header_idx = Some(r_idx);
            col_map = map;
            break;
        }
    }

    let start_row = header_idx.map(|i| i + 1).unwrap_or(0);
    let get_col = |row: &[String], key: &str| -> String {
        col_map
            .get(key)
            .and_then(|&i| row.get(i))
            .cloned()
            .unwrap_or_default()
            .trim()
            .to_string()
    };

    let mut courses = Vec::new();
    for row in rows.iter().skip(start_row) {
        if row.iter().all(|c| c.trim().is_empty()) {
            continue;
        }
        let code = get_col(row, "code");
        let name = get_col(row, "name");
        let sched_raw = get_col(row, "schedule");
        let weeks_raw = get_col(row, "weeks");
        if name.is_empty() && code.is_empty() {
            continue;
        }
        if normalize_header(&name).contains("ten hoc phan") {
            continue;
        }
        let sessions = parse_dut_excel_schedule(&sched_raw);
        let weeks = parse_weeks(&weeks_raw);
        let credits = get_col(row, "credits")
            .replace(',', ".")
            .parse::<f64>()
            .ok();
        let max_students = get_col(row, "max_students").parse::<i64>().ok();
        let item = CourseItem {
            id: uuid::Uuid::new_v4().to_string(),
            code,
            name: if !name.is_empty() { name } else { "Môn học".to_string() },
            credits,
            lecturer: get_col(row, "lecturer"),
            schedule_raw: if sched_raw.is_empty() {
                format_sessions(&sessions)
            } else {
                sched_raw
            },
            weeks_raw: if weeks_raw.is_empty() {
                format_weeks(&weeks)
            } else {
                weeks_raw
            },
            sessions,
            weeks,
            class_group: get_col(row, "class_group"),
            max_students,
            color: String::new(),
            source: if ext == "csv" { "csv" } else { "excel" }.to_string(),
            confidence: 1.0,
            warnings: Vec::new(),
        }
        .normalize();
        courses.push(item);
    }

    Ok(ParsedExcelResult {
        courses,
        sheet_names,
        active_sheet,
        format_label: if ext == "csv" {
            "CSV Thời khóa biểu".to_string()
        } else {
            "Excel Thời khóa biểu (Rust/Calamine)".to_string()
        },
    })
}
