//! LumiScan data models, semester date math, and live session calculation.

use chrono::{Datelike, Duration, Local, NaiveDate, Timelike};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

pub const COURSE_COLORS: &[&str] = &[
    "#E58B73", "#6FAAD8", "#64B59A", "#9B8AD8", "#DFA85A", "#DF85A5",
    "#5EB5B2", "#7E93DF", "#8CB872", "#E49B6B", "#C58AD4", "#D47E8E",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PeriodSlot {
    pub period: u8,
    pub start: String,
    pub end: String,
}

pub fn default_period_slots() -> Vec<PeriodSlot> {
    let raw = [
        (1, "07:00", "07:50"),
        (2, "08:00", "08:50"),
        (3, "09:00", "09:50"),
        (4, "10:00", "10:50"),
        (5, "11:00", "11:50"),
        (6, "12:30", "13:20"),
        (7, "13:30", "14:20"),
        (8, "14:30", "15:20"),
        (9, "15:30", "16:20"),
        (10, "16:30", "17:20"),
        (11, "17:30", "18:20"),
        (12, "18:30", "19:20"),
        (13, "19:30", "20:20"),
    ];
    raw.into_iter()
        .map(|(p, s, e)| PeriodSlot {
            period: p,
            start: s.to_string(),
            end: e.to_string(),
        })
        .collect()
}

pub fn day_label(day: u8) -> &'static str {
    match day {
        2 => "Thứ 2",
        3 => "Thứ 3",
        4 => "Thứ 4",
        5 => "Thứ 5",
        6 => "Thứ 6",
        7 => "Thứ 7",
        8 => "Chủ nhật",
        _ => "",
    }
}

pub fn pick_course_color(key: &str) -> String {
    let norm = if key.trim().is_empty() {
        "course".to_string()
    } else {
        key.trim().to_lowercase()
    };
    let digest = md5::compute(norm.as_bytes());
    let num = u32::from_be_bytes([digest.0[0], digest.0[1], digest.0[2], digest.0[3]]) as usize;
    COURSE_COLORS[num % COURSE_COLORS.len()].to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Session {
    pub day: u8,
    pub start_period: u8,
    pub end_period: u8,
    #[serde(default)]
    pub room: String,
}

impl Session {
    pub fn normalized(mut self) -> Self {
        if self.end_period < self.start_period {
            std::mem::swap(&mut self.start_period, &mut self.end_period);
        }
        self.room = self.room.trim().to_string();
        self
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct CourseItem {
    pub id: String,
    pub code: String,
    pub name: String,
    pub credits: Option<f64>,
    pub lecturer: String,
    pub sessions: Vec<Session>,
    pub weeks: Vec<u32>,
    pub weeks_raw: String,
    pub schedule_raw: String,
    pub class_group: String,
    pub max_students: Option<i64>,
    pub color: String,
    pub source: String,
    pub confidence: f64,
    pub warnings: Vec<String>,
}

impl Default for CourseItem {
    fn default() -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            code: String::new(),
            name: String::new(),
            credits: None,
            lecturer: String::new(),
            sessions: Vec::new(),
            weeks: Vec::new(),
            weeks_raw: String::new(),
            schedule_raw: String::new(),
            class_group: String::new(),
            max_students: None,
            color: String::new(),
            source: "manual".to_string(),
            confidence: 1.0,
            warnings: Vec::new(),
        }
    }
}

impl CourseItem {
    pub fn normalize(mut self) -> Self {
        if self.id.trim().is_empty() {
            self.id = uuid::Uuid::new_v4().to_string();
        }
        self.code = self.code.trim().to_string();
        self.name = self.name.trim().to_string();
        self.lecturer = self.lecturer.trim().to_string();
        self.sessions = self.sessions.into_iter().map(Session::normalized).collect();
        if self.color.trim().is_empty() {
            let key = if !self.code.is_empty() {
                &self.code
            } else {
                &self.name
            };
            self.color = pick_course_color(key);
        }
        self.confidence = (self.confidence * 1000.0).round() / 1000.0;
        self
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ScheduleProfile {
    pub id: String,
    pub name: String,
    pub week1_monday: String,
    pub anchor_week: u32,
    pub period_times: Vec<PeriodSlot>,
    pub courses: Vec<CourseItem>,
}

impl Default for ScheduleProfile {
    fn default() -> Self {
        Self {
            id: "default".to_string(),
            name: "Học kỳ hiện tại".to_string(),
            week1_monday: String::new(),
            anchor_week: 1,
            period_times: Vec::new(),
            courses: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LumiSettings {
    pub theme: String,
    pub active_profile_id: String,
    pub period_times: Vec<PeriodSlot>,
    pub notify_enabled: bool,
    #[serde(alias = "notify_minutes_before")]
    pub notify_lead_minutes: u32,
    pub notify_sound: bool,
}

impl Default for LumiSettings {
    fn default() -> Self {
        Self {
            theme: "light".to_string(),
            active_profile_id: "default".to_string(),
            period_times: default_period_slots(),
            notify_enabled: true,
            notify_lead_minutes: 15,
            notify_sound: true,
        }
    }
}

pub fn parse_hhmm_minutes(hhmm: &str) -> Option<i32> {
    let parts: Vec<&str> = hhmm.trim().split(':').collect();
    if parts.len() != 2 {
        return None;
    }
    let h: i32 = parts[0].parse().ok()?;
    let m: i32 = parts[1].parse().ok()?;
    if (0..=23).contains(&h) && (0..=59).contains(&m) {
        Some(h * 60 + m)
    } else {
        None
    }
}

pub fn sanitize_period_times(raw: &[PeriodSlot]) -> Vec<PeriodSlot> {
    let mut out: Vec<PeriodSlot> = raw
        .iter()
        .filter(|p| {
            (1..=15).contains(&p.period)
                && parse_hhmm_minutes(&p.start).is_some()
                && parse_hhmm_minutes(&p.end).is_some()
        })
        .cloned()
        .collect();
    out.sort_by_key(|p| p.period);
    out
}

pub fn normalize_to_monday(date_str: &str) -> String {
    let raw = date_str.trim();
    if raw.is_empty() {
        return String::new();
    }
    if let Ok(d) = NaiveDate::parse_from_str(raw, "%Y-%m-%d") {
        let offset = d.weekday().num_days_from_monday() as i64;
        let mon = d - Duration::days(offset);
        return mon.format("%Y-%m-%d").to_string();
    }
    String::new()
}

pub fn compute_week1_monday(anchor_date: &str, anchor_week: u32) -> String {
    let mon_str = normalize_to_monday(anchor_date);
    if mon_str.is_empty() {
        return String::new();
    }
    let w = anchor_week.max(1) as i64;
    if let Ok(mon) = NaiveDate::parse_from_str(&mon_str, "%Y-%m-%d") {
        return (mon - Duration::days((w - 1) * 7))
            .format("%Y-%m-%d")
            .to_string();
    }
    String::new()
}

pub fn compute_semester_time_info(
    profile: &ScheduleProfile,
    fallback_periods: &[PeriodSlot],
) -> serde_json::Value {
    let now_dt = Local::now();
    let today = now_dt.date_naive();
    let wd_idx = today.weekday().num_days_from_monday(); // 0=Mon..6=Sun
    let today_day_num: u8 = if wd_idx == 6 { 8 } else { (wd_idx + 2) as u8 };
    let now_min = (now_dt.hour() * 60 + now_dt.minute()) as i32;

    let course_weeks: Vec<u32> = profile
        .courses
        .iter()
        .flat_map(|c| c.weeks.iter().copied())
        .filter(|&w| w >= 1)
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let min_week = course_weeks.first().copied().unwrap_or(1);
    let max_week = course_weeks.last().copied().unwrap_or(16);
    let anchor_week = profile.anchor_week.max(1);

    let week1_monday = normalize_to_monday(&profile.week1_monday);
    let eff_periods = if !profile.period_times.is_empty() {
        profile.period_times.clone()
    } else if !fallback_periods.is_empty() {
        fallback_periods.to_vec()
    } else {
        default_period_slots()
    };

    let mut pmap: BTreeMap<u8, (String, String, i32, i32)> = BTreeMap::new();
    for item in &eff_periods {
        if let (Some(sm), Some(em)) = (
            parse_hhmm_minutes(&item.start),
            parse_hhmm_minutes(&item.end),
        ) {
            pmap.insert(item.period, (item.start.clone(), item.end.clone(), sm, em));
        }
    }

    let configured = !week1_monday.is_empty();
    let mut start_date_str = String::new();
    let mut end_date_str = String::new();
    let mut start_date_display = String::new();
    let mut end_date_display = String::new();
    let mut anchor_monday = String::new();
    let mut current_week: Option<i64> = None;
    let mut days_until_start: Option<i64> = None;
    let mut days_since_end: Option<i64> = None;
    let status: &str;

    if configured {
        let w1 = NaiveDate::parse_from_str(&week1_monday, "%Y-%m-%d").unwrap();
        let start_date = w1 + Duration::days(((min_week - 1) * 7) as i64);
        let end_date = w1 + Duration::days(((max_week - 1) * 7 + 6) as i64);
        start_date_str = start_date.format("%Y-%m-%d").to_string();
        end_date_str = end_date.format("%Y-%m-%d").to_string();
        start_date_display = start_date.format("%d/%m/%Y").to_string();
        end_date_display = end_date.format("%d/%m/%Y").to_string();
        anchor_monday = (w1 + Duration::days(((anchor_week - 1) * 7) as i64))
            .format("%Y-%m-%d")
            .to_string();
        let diff_days = (today - w1).num_days();
        let cw = diff_days.div_euclid(7) + 1;
        current_week = Some(cw);
        if today < start_date {
            status = "upcoming";
            days_until_start = Some((start_date - today).num_days());
        } else if today > end_date {
            status = "ended";
            days_since_end = Some((today - end_date).num_days());
        } else if !course_weeks.is_empty() && !course_weeks.contains(&(cw as u32)) {
            status = "break";
        } else {
            status = "active";
        }
    } else {
        status = "unconfigured";
    }

    let mut current_period: Option<u8> = None;
    for (&p, &(_, _, sm, em)) in &pmap {
        if sm <= now_min && now_min <= em {
            current_period = Some(p);
            break;
        }
    }

    let can_evaluate_today = if configured {
        status == "active"
    } else {
        course_weeks.is_empty()
    };

    let mut active_session: Option<serde_json::Value> = None;
    let mut next_session: Option<serde_json::Value> = None;

    if can_evaluate_today {
        let mut today_sessions: Vec<(i32, i32, String, String, &CourseItem, &Session)> = Vec::new();
        for c in &profile.courses {
            let week_ok = !configured
                || c.weeks.is_empty()
                || current_week
                    .map(|cw| cw >= 1 && c.weeks.contains(&(cw as u32)))
                    .unwrap_or(false);
            if !week_ok {
                continue;
            }
            for s in &c.sessions {
                if s.day != today_day_num {
                    continue;
                }
                if let (Some(st_slot), Some(en_slot)) =
                    (pmap.get(&s.start_period), pmap.get(&s.end_period))
                {
                    today_sessions.push((
                        st_slot.2,
                        en_slot.3,
                        st_slot.0.clone(),
                        en_slot.1.clone(),
                        c,
                        s,
                    ));
                }
            }
        }
        today_sessions.sort_by_key(|x| (x.0, x.1));
        for (sm, em, st_s, en_s, c, s) in today_sessions {
            if sm <= now_min && now_min <= em && active_session.is_none() {
                active_session = Some(serde_json::json!({
                    "course_id": c.id,
                    "course_name": c.name,
                    "room": s.room,
                    "start_period": s.start_period,
                    "end_period": s.end_period,
                    "start_time": st_s,
                    "end_time": en_s,
                    "minutes_left": em - now_min,
                }));
            } else if sm > now_min && next_session.is_none() {
                next_session = Some(serde_json::json!({
                    "course_id": c.id,
                    "course_name": c.name,
                    "room": s.room,
                    "start_period": s.start_period,
                    "end_period": s.end_period,
                    "start_time": st_s,
                    "end_time": en_s,
                    "minutes_until": sm - now_min,
                }));
            }
        }
    }

    serde_json::json!({
        "now": {
            "iso": now_dt.format("%Y-%m-%dT%H:%M:%S").to_string(),
            "date": today.format("%Y-%m-%d").to_string(),
            "date_display": today.format("%d/%m/%Y").to_string(),
            "time": now_dt.format("%H:%M:%S").to_string(),
            "day_num": today_day_num,
            "day_label": day_label(today_day_num),
        },
        "configured": configured,
        "week1_monday": week1_monday,
        "anchor_week": anchor_week,
        "anchor_monday": anchor_monday,
        "min_week": min_week,
        "max_week": max_week,
        "study_week_count": course_weeks.len(),
        "start_date": start_date_str,
        "end_date": end_date_str,
        "start_date_display": start_date_display,
        "end_date_display": end_date_display,
        "current_week": current_week,
        "status": status,
        "days_until_start": days_until_start,
        "days_since_end": days_since_end,
        "current_period": current_period,
        "can_evaluate_today": can_evaluate_today,
        "active_session": active_session,
        "next_session": next_session,
        "uses_custom_periods": !profile.period_times.is_empty(),
        "effective_period_times": eff_periods,
    })
}
