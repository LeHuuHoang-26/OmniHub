//! Persistent JSON storage and ICS/CSV/JSON exporters for LumiScan.

use super::models::{
    day_label, default_period_slots, normalize_to_monday, CourseItem, LumiSettings, PeriodSlot,
    ScheduleProfile,
};
use super::schedule::{format_sessions, format_weeks};
use crate::config::atomic_write_json;
use crate::paths::paths;
use chrono::{Duration, NaiveDate};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;

pub struct LumiStorage {
    pub data_file: PathBuf,
    pub settings_file: PathBuf,
    pub course_dict_file: PathBuf,
}

impl LumiStorage {
    pub fn new() -> Self {
        let dir = paths().lumi_data_dir.clone();
        let _ = fs::create_dir_all(&dir);
        Self {
            data_file: dir.join("profiles.json"),
            settings_file: dir.join("settings.json"),
            course_dict_file: dir.join("course_dict.json"),
        }
    }

    pub fn load_settings(&self) -> LumiSettings {
        if !self.settings_file.is_file() {
            let s = LumiSettings::default();
            let _ = self.save_settings(&s);
            return s;
        }
        let mut s: LumiSettings = fs::read_to_string(&self.settings_file)
            .ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .unwrap_or_default();
        if s.period_times.is_empty() {
            s.period_times = default_period_slots();
        }
        s
    }

    pub fn save_settings(&self, s: &LumiSettings) -> std::io::Result<()> {
        atomic_write_json(&self.settings_file, s)
    }

    pub fn load_profiles(&self) -> Vec<ScheduleProfile> {
        if !self.data_file.is_file() {
            let def = vec![ScheduleProfile::default()];
            let _ = self.save_profiles(&def);
            return def;
        }
        let raw_txt = match fs::read_to_string(&self.data_file) {
            Ok(t) => t,
            Err(_) => return vec![ScheduleProfile::default()],
        };
        // Support both `{ "profiles": [...] }` (Python LumiScan format) and plain `[...]`
        let mut profiles: Vec<ScheduleProfile> =
            if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw_txt) {
                if let Some(arr) = val.get("profiles") {
                    serde_json::from_value(arr.clone()).unwrap_or_default()
                } else {
                    serde_json::from_value(val).unwrap_or_default()
                }
            } else {
                Vec::new()
            };
        if profiles.is_empty() {
            profiles.push(ScheduleProfile::default());
        }
        for p in &mut profiles {
            p.courses = p.courses.drain(..).map(CourseItem::normalize).collect();
        }
        profiles
    }

    pub fn save_profiles(&self, profiles: &[ScheduleProfile]) -> std::io::Result<()> {
        let wrapped = serde_json::json!({ "profiles": profiles });
        atomic_write_json(&self.data_file, &wrapped)
    }

    pub fn load_course_dict(&self) -> HashMap<String, String> {
        fs::read_to_string(&self.course_dict_file)
            .ok()
            .and_then(|t| serde_json::from_str(&t).ok())
            .unwrap_or_default()
    }

    pub fn save_course_dict(&self, dict: &HashMap<String, String>) -> std::io::Result<()> {
        atomic_write_json(&self.course_dict_file, dict)
    }
}

pub fn merge_courses(existing: &[CourseItem], incoming: &[CourseItem]) -> Vec<CourseItem> {
    let mut out = existing.to_vec();
    for inc in incoming {
        let inc_norm = inc.clone().normalize();
        let dup_idx = out.iter().position(|c| {
            (!inc_norm.code.is_empty() && c.code.eq_ignore_ascii_case(&inc_norm.code))
                || (c.name.eq_ignore_ascii_case(&inc_norm.name) && c.sessions == inc_norm.sessions)
        });
        if let Some(idx) = dup_idx {
            let mut merged = out[idx].clone();
            if !inc_norm.name.is_empty() {
                merged.name = inc_norm.name;
            }
            if !inc_norm.lecturer.is_empty() {
                merged.lecturer = inc_norm.lecturer;
            }
            if inc_norm.credits.is_some() {
                merged.credits = inc_norm.credits;
            }
            for s in inc_norm.sessions {
                if !merged.sessions.contains(&s) {
                    merged.sessions.push(s);
                }
            }
            for w in inc_norm.weeks {
                if !merged.weeks.contains(&w) {
                    merged.weeks.push(w);
                }
            }
            merged.weeks.sort_unstable();
            merged.weeks_raw = format_weeks(&merged.weeks);
            merged.schedule_raw = format_sessions(&merged.sessions);
            out[idx] = merged.normalize();
        } else {
            out.push(inc_norm);
        }
    }
    out
}

pub fn export_csv(profile: &ScheduleProfile) -> String {
    let mut lines = vec![
        "\u{feff}Mã học phần,Tên học phần,Tín chỉ,Giảng viên,Lịch học,Tuần học".to_string(),
    ];
    let esc = |s: &str| format!("\"{}\"", s.replace('"', "\"\""));
    for c in &profile.courses {
        let cr = c.credits.map(|v| format!("{}", v)).unwrap_or_default();
        let sched = if !c.schedule_raw.is_empty() {
            c.schedule_raw.clone()
        } else {
            format_sessions(&c.sessions)
        };
        let wks = if !c.weeks_raw.is_empty() {
            c.weeks_raw.clone()
        } else {
            format_weeks(&c.weeks)
        };
        lines.push(format!(
            "{},{},{},{},{},{}",
            esc(&c.code),
            esc(&c.name),
            esc(&cr),
            esc(&c.lecturer),
            esc(&sched),
            esc(&wks)
        ));
    }
    lines.join("\r\n")
}

pub fn export_ics(profile: &ScheduleProfile, fallback_periods: &[PeriodSlot]) -> String {
    let mut out = vec![
        "BEGIN:VCALENDAR".to_string(),
        "VERSION:2.0".to_string(),
        "PRODID:-//OmniHub LumiScan Rust//VI".to_string(),
        "CALSCALE:GREGORIAN".to_string(),
    ];
    let periods = if !profile.period_times.is_empty() {
        &profile.period_times
    } else {
        fallback_periods
    };
    let pmap: HashMap<u8, (&str, &str)> = periods
        .iter()
        .map(|p| (p.period, (p.start.as_str(), p.end.as_str())))
        .collect();

    let w1_str = normalize_to_monday(&profile.week1_monday);
    let base_monday = NaiveDate::parse_from_str(&w1_str, "%Y-%m-%d")
        .unwrap_or_else(|_| chrono::Local::now().date_naive());

    for c in &profile.courses {
        let weeks: Vec<u32> = if c.weeks.is_empty() {
            vec![1]
        } else {
            c.weeks.clone()
        };
        for s in &c.sessions {
            let day_offset = if s.day >= 2 { (s.day - 2) as i64 } else { 0 };
            let st_t = pmap
                .get(&s.start_period)
                .map(|x| x.0)
                .unwrap_or("07:00")
                .replace(':', "");
            let en_t = pmap
                .get(&s.end_period)
                .map(|x| x.1)
                .unwrap_or("07:50")
                .replace(':', "");
            for &w in &weeks {
                let date = base_monday + Duration::days(((w.saturating_sub(1)) * 7) as i64 + day_offset);
                let d_fmt = date.format("%Y%m%d").to_string();
                out.push("BEGIN:VEVENT".to_string());
                out.push(format!("UID:{}-{}-{}@omnihub", c.id, w, s.day));
                out.push(format!("DTSTART:{}T{}00", d_fmt, st_t));
                out.push(format!("DTEND:{}T{}00", d_fmt, en_t));
                out.push(format!("SUMMARY:{} ({})", c.name, day_label(s.day)));
                if !s.room.is_empty() {
                    out.push(format!("LOCATION:{}", s.room));
                }
                if !c.lecturer.is_empty() {
                    out.push(format!("DESCRIPTION:GV: {} | Mã HP: {}", c.lecturer, c.code));
                }
                out.push("END:VEVENT".to_string());
            }
        }
    }
    out.push("END:VCALENDAR".to_string());
    out.join("\r\n")
}
