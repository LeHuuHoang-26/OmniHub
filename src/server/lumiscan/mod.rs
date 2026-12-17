//! LumiScan Axum Router: all 20 /api/lumiscan/* routes + /modules/lumiscan/ UI + service state.

pub mod models;
pub mod ocr;
pub mod schedule;
pub mod storage;

use crate::paths::paths;
use crate::state::AppState;
use axum::extract::{Multipart, Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::{Html, IntoResponse, Response};
use axum::routing::{delete, get, post, put};
use axum::{Json, Router};
use models::{
    compute_semester_time_info, compute_week1_monday, default_period_slots, normalize_to_monday,
    sanitize_period_times, CourseItem, PeriodSlot, ScheduleProfile,
};
use schedule::{
    detect_conflicts, format_sessions, format_weeks, parse_dut_text_schedule, parse_excel_file,
    parse_weeks, strip_accents,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Mutex;
use storage::{export_csv, export_ics, merge_courses, LumiStorage};

pub struct LumiScanState {
    pub storage: LumiStorage,
    pub excel_catalog: Mutex<Vec<CourseItem>>,
    pub excel_meta: Mutex<Value>,
    pub last_excel_path: Mutex<Option<PathBuf>>,
    pub course_dict: Mutex<HashMap<String, String>>,
    notified_keys: Mutex<(String, HashSet<String>)>,
}

impl LumiScanState {
    pub fn new() -> Self {
        let storage = LumiStorage::new();
        let dict = storage.load_course_dict();
        Self {
            storage,
            excel_catalog: Mutex::new(Vec::new()),
            excel_meta: Mutex::new(json!({})),
            last_excel_path: Mutex::new(None),
            course_dict: Mutex::new(dict),
            notified_keys: Mutex::new((String::new(), HashSet::new())),
        }
    }

    pub fn polish_ocr_courses(&self, val: &mut Value) {
        let dict = self.course_dict.lock().unwrap();
        if dict.is_empty() {
            return;
        }
        if let Some(arr) = val.get_mut("courses").and_then(|v| v.as_array_mut()) {
            for c in arr {
                let code = c.get("code").and_then(|v| v.as_str()).unwrap_or("").trim();
                if code.len() >= 7 && code.chars().take(7).all(|ch| ch.is_ascii_digit()) {
                    if let Some(official) = dict.get(&code[..7]) {
                        if let Some(obj) = c.as_object_mut() {
                            obj.insert("name".to_string(), json!(official));
                        }
                    }
                }
            }
        }
    }

    /// Check if any scheduled class is starting within `notify_lead_minutes` today.
    /// Returns list of `(title, message)` to dispatch via Windows toast (strictly empty when no class).
    pub fn check_due_notifications(&self) -> Vec<(String, String)> {
        let settings = self.storage.load_settings();
        if !settings.notify_enabled {
            return Vec::new();
        }
        let app = self.get_app_state();
        let ti = &app["time_info"];
        if !ti["can_evaluate_today"].as_bool().unwrap_or(false) {
            return Vec::new();
        }
        let Some(next) = ti["next_session"].as_object() else {
            return Vec::new();
        };
        let lead = settings.notify_lead_minutes.clamp(5, 60) as i64;
        let mins = next.get("minutes_until").and_then(|v| v.as_i64()).unwrap_or(-1);
        if mins <= 0 || mins > lead {
            return Vec::new();
        }
        let today = ti["now"]["date"].as_str().unwrap_or("").to_string();
        let key = format!(
            "{}:{}:{}:{}",
            today,
            app["active_profile"]["id"].as_str().unwrap_or(""),
            next.get("course_id").and_then(|v| v.as_str()).unwrap_or(""),
            next.get("start_period").and_then(|v| v.as_i64()).unwrap_or(0)
        );
        let mut guard = self.notified_keys.lock().unwrap();
        if !guard.0.is_empty() && guard.0 != today {
            guard.1.clear();
        }
        guard.0 = today;
        if !guard.1.insert(key) {
            return Vec::new();
        }
        let name = next.get("course_name").and_then(|v| v.as_str()).unwrap_or("Môn học");
        let room = next.get("room").and_then(|v| v.as_str()).unwrap_or("").trim();
        let st_t = next.get("start_time").and_then(|v| v.as_str()).unwrap_or("");
        let room_txt = if room.is_empty() { String::new() } else { format!(" · Phòng {}", room) };
        vec![(
            "LumiScan · Sắp vào học".to_string(),
            format!("{}{} bắt đầu lúc {} (còn {} phút)", name, room_txt, st_t, mins),
        )]
    }

    pub fn get_app_state(&self) -> Value {
        let mut settings = self.storage.load_settings();
        let profiles = self.storage.load_profiles();
        let active = profiles
            .iter()
            .find(|p| p.id == settings.active_profile_id)
            .cloned()
            .unwrap_or_else(|| profiles[0].clone());
        if active.id != settings.active_profile_id {
            settings.active_profile_id = active.id.clone();
            let _ = self.storage.save_settings(&settings);
        }
        let conflicts = detect_conflicts(&active.courses);
        let time_info = compute_semester_time_info(&active, &settings.period_times);
        let prof_summaries: Vec<Value> = profiles
            .iter()
            .map(|p| {
                json!({
                    "id": p.id,
                    "name": p.name,
                    "week1_monday": p.week1_monday,
                    "anchor_week": p.anchor_week,
                    "uses_custom_periods": !p.period_times.is_empty(),
                    "course_count": p.courses.len(),
                })
            })
            .collect();
        json!({
            "app_name": "LumiScan",
            "version": "2.0.0-rust",
            "offline": true,
            "settings": settings,
            "profiles": prof_summaries,
            "active_profile": active,
            "conflicts": conflicts,
            "time_info": time_info,
        })
    }

    pub fn get_theme(&self) -> String {
        let t = self.storage.load_settings().theme;
        if t == "dark" {
            "dark".to_string()
        } else {
            "light".to_string()
        }
    }
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/modules/lumiscan/", get(serve_lumiscan_index))
        .route("/api/lumiscan/state", get(lumiscan_state))
        .route("/api/lumiscan/excel/upload", post(excel_upload))
        .route("/api/lumiscan/excel/path", post(excel_path))
        .route("/api/lumiscan/excel/sheet", post(excel_sheet))
        .route("/api/lumiscan/excel/filter", get(excel_filter))
        .route("/api/lumiscan/excel/by-ids", post(excel_by_ids))
        .route("/api/lumiscan/capture/upload", post(capture_upload))
        .route("/api/lumiscan/capture/path", post(capture_path))
        .route("/api/lumiscan/schedule/preview", post(schedule_preview))
        .route("/api/lumiscan/courses/save", post(courses_save))
        .route("/api/lumiscan/courses/upsert", post(courses_upsert))
        .route(
            "/api/lumiscan/courses/{profile_id}/{course_id}",
            delete(courses_delete),
        )
        .route("/api/lumiscan/profiles", post(profiles_create))
        .route("/api/lumiscan/profiles/{profile_id}", put(profiles_update))
        .route("/api/lumiscan/profiles/{profile_id}", delete(profiles_delete))
        .route(
            "/api/lumiscan/profiles/{profile_id}/switch",
            post(profiles_switch),
        )
        .route("/api/lumiscan/settings", put(settings_update))
        .route(
            "/api/lumiscan/settings/reset-periods",
            post(settings_reset_periods),
        )
        .route("/api/lumiscan/notify/test", post(notify_test))
        .route(
            "/api/lumiscan/export/{profile_id}/{fmt}",
            get(export_profile),
        )
}

async fn serve_lumiscan_index(State(st): State<AppState>) -> impl IntoResponse {
    let theme = st.lumiscan.get_theme();
    let idx = paths().lumi_static_dir.join("index.html");
    let raw = std::fs::read_to_string(&idx)
        .unwrap_or_else(|_| "<h1>LumiScan index.html not found</h1>".to_string());
    let patched = raw.replacen("data-theme=\"light\"", &format!("data-theme=\"{}\"", theme), 1);
    let mut headers = HeaderMap::new();
    headers.insert(
        header::CACHE_CONTROL,
        "no-cache, must-revalidate".parse().unwrap(),
    );
    (headers, Html(patched))
}

async fn lumiscan_state(State(st): State<AppState>) -> Json<Value> {
    Json(st.lumiscan.get_app_state())
}

#[derive(Deserialize)]
struct PathScanPayload {
    file_path: String,
    #[serde(default)]
    sheet_name: Option<String>,
    #[serde(default)]
    delete_after: bool,
}

#[derive(Deserialize)]
struct SheetSwitchPayload {
    sheet_name: String,
}

#[derive(Deserialize)]
struct FilterQuery {
    #[serde(default)]
    query: String,
    #[serde(default)]
    class_group: String,
    #[serde(default)]
    day: u8,
    #[serde(default = "default_filter_limit")]
    limit: usize,
}
fn default_filter_limit() -> usize {
    250
}

#[derive(Deserialize)]
struct IdsPayload {
    #[serde(default)]
    ids: Vec<String>,
}

#[derive(Deserialize)]
struct SchedulePreviewPayload {
    #[serde(default)]
    schedule_text: String,
    #[serde(default)]
    weeks_text: String,
}

#[derive(Deserialize)]
struct SaveCoursesPayload {
    profile_id: String,
    #[serde(default)]
    courses: Vec<CourseItem>,
    #[serde(default = "default_merge_mode")]
    mode: String,
}
fn default_merge_mode() -> String {
    "merge".to_string()
}

#[derive(Deserialize)]
struct UpsertCoursePayload {
    profile_id: String,
    course: CourseItem,
}

#[derive(Deserialize)]
struct ProfilePayload {
    name: String,
    #[serde(default)]
    week1_monday: String,
    #[serde(default)]
    anchor_week: Option<u32>,
    #[serde(default)]
    anchor_date: String,
    #[serde(default)]
    period_times: Option<Vec<PeriodSlot>>,
}

fn store_excel_catalog(
    st: &AppState,
    path: PathBuf,
    parsed: schedule::ParsedExcelResult,
) -> Value {
    let class_groups: Vec<String> = {
        let mut set = std::collections::BTreeSet::new();
        for c in &parsed.courses {
            if !c.class_group.is_empty() {
                set.insert(c.class_group.clone());
            }
        }
        set.into_iter().collect()
    };
    let total = parsed.courses.len();
    let preview: Vec<CourseItem> = parsed.courses.iter().take(250).cloned().collect();
    let meta = json!({
        "ok": true,
        "format_label": parsed.format_label,
        "sheet_names": parsed.sheet_names,
        "active_sheet": parsed.active_sheet,
        "total_courses": total,
        "class_groups": class_groups,
        "courses": preview,
    });
    *st.lumiscan.excel_catalog.lock().unwrap() = parsed.courses;
    *st.lumiscan.excel_meta.lock().unwrap() = meta.clone();
    *st.lumiscan.last_excel_path.lock().unwrap() = Some(path);
    meta
}

async fn excel_upload(State(st): State<AppState>, mut multipart: Multipart) -> Response {
    while let Ok(Some(field)) = multipart.next_field().await {
        let fname = field.file_name().unwrap_or("schedule.xlsx").to_string();
        if let Ok(bytes) = field.bytes().await {
            let tmp = std::env::temp_dir().join(format!("omnihub_excel_{}_{}", uuid::Uuid::new_v4(), fname));
            if let Err(e) = std::fs::write(&tmp, &bytes) {
                return (StatusCode::BAD_REQUEST, Json(json!({"detail": e.to_string()}))).into_response();
            }
            let tmp_clone = tmp.clone();
            let parsed = tokio::task::spawn_blocking(move || parse_excel_file(&tmp_clone, None)).await;
            return match parsed {
                Ok(Ok(res)) => Json(store_excel_catalog(&st, tmp, res)).into_response(),
                Ok(Err(err)) => (StatusCode::BAD_REQUEST, Json(json!({"detail": err}))).into_response(),
                Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": err.to_string()}))).into_response(),
            };
        }
    }
    (StatusCode::BAD_REQUEST, Json(json!({"detail": "Không nhận được file Excel."}))).into_response()
}

async fn excel_path(State(st): State<AppState>, Json(payload): Json<PathScanPayload>) -> Response {
    let p = PathBuf::from(&payload.file_path);
    let p_clone = p.clone();
    let sheet = payload.sheet_name.clone();
    let parsed = tokio::task::spawn_blocking(move || parse_excel_file(&p_clone, sheet.as_deref())).await;
    match parsed {
        Ok(Ok(res)) => Json(store_excel_catalog(&st, p, res)).into_response(),
        Ok(Err(err)) => (StatusCode::BAD_REQUEST, Json(json!({"detail": err}))).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": err.to_string()}))).into_response(),
    }
}

async fn excel_sheet(State(st): State<AppState>, Json(payload): Json<SheetSwitchPayload>) -> Response {
    let last = st.lumiscan.last_excel_path.lock().unwrap().clone();
    let Some(p) = last else {
        return (StatusCode::BAD_REQUEST, Json(json!({"detail": "Chưa nạp file Excel nào."}))).into_response();
    };
    let p_clone = p.clone();
    let sheet = payload.sheet_name.clone();
    let parsed = tokio::task::spawn_blocking(move || parse_excel_file(&p_clone, Some(&sheet))).await;
    match parsed {
        Ok(Ok(res)) => Json(store_excel_catalog(&st, p, res)).into_response(),
        Ok(Err(err)) => (StatusCode::BAD_REQUEST, Json(json!({"detail": err}))).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": err.to_string()}))).into_response(),
    }
}

async fn excel_filter(State(st): State<AppState>, Query(q): Query<FilterQuery>) -> Json<Value> {
    let cat = st.lumiscan.excel_catalog.lock().unwrap();
    let q_norm = strip_accents(&q.query).to_lowercase();
    let cg_norm = q.class_group.trim().to_lowercase();
    let limit = q.limit.clamp(1, 2000);
    let mut matched = Vec::new();
    let mut total = 0usize;
    for c in cat.iter() {
        if !cg_norm.is_empty() && !c.class_group.to_lowercase().contains(&cg_norm) {
            continue;
        }
        if q.day >= 2 && !c.sessions.iter().any(|s| s.day == q.day) {
            continue;
        }
        if !q_norm.is_empty() {
            let hay = strip_accents(&format!("{} {} {} {}", c.code, c.name, c.lecturer, c.class_group))
                .to_lowercase();
            if !hay.contains(&q_norm) {
                continue;
            }
        }
        total += 1;
        if matched.len() < limit {
            matched.push(c.clone());
        }
    }
    Json(json!({ "courses": matched, "total": total }))
}

async fn excel_by_ids(State(st): State<AppState>, Json(payload): Json<IdsPayload>) -> Json<Value> {
    let cat = st.lumiscan.excel_catalog.lock().unwrap();
    let set: std::collections::HashSet<&str> = payload.ids.iter().map(String::as_str).collect();
    let out: Vec<CourseItem> = cat
        .iter()
        .filter(|c| set.contains(c.id.as_str()))
        .cloned()
        .collect();
    Json(json!({ "courses": out }))
}

fn build_preview_data_url(filename: &str, bytes: &[u8]) -> String {
    use base64::Engine;
    let ext = filename.rsplit('.').next().unwrap_or("png").to_lowercase();
    let mime = match ext.as_str() {
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "bmp" => "image/bmp",
        "gif" => "image/gif",
        _ => "image/png",
    };
    format!(
        "data:{};base64,{}",
        mime,
        base64::engine::general_purpose::STANDARD.encode(bytes)
    )
}

async fn capture_upload(State(st): State<AppState>, mut multipart: Multipart) -> Response {
    while let Ok(Some(field)) = multipart.next_field().await {
        let fname = field.file_name().unwrap_or("capture.png").to_string();
        if let Ok(bytes) = field.bytes().await {
            let ocr = st.ocr.clone();
            let raw_vec = bytes.to_vec();
            let file_size = raw_vec.len();
            let preview_url = build_preview_data_url(&fname, &raw_vec);
            let res = tokio::task::spawn_blocking(move || ocr.scan_image_bytes(&raw_vec)).await;
            return match res {
                Ok(Ok(mut val)) => {
                    st.lumiscan.polish_ocr_courses(&mut val);
                    if let Some(obj) = val.as_object_mut() {
                        obj.insert("source_name".to_string(), json!(fname));
                        obj.insert("filename".to_string(), json!(fname));
                        obj.insert("file_size".to_string(), json!(file_size));
                        obj.insert("preview_data_url".to_string(), json!(preview_url));
                    }
                    Json(val).into_response()
                }
                Ok(Err(err)) => (StatusCode::BAD_REQUEST, Json(json!({"detail": err}))).into_response(),
                Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": err.to_string()}))).into_response(),
            };
        }
    }
    (StatusCode::BAD_REQUEST, Json(json!({"detail": "Không nhận được ảnh để quét OCR."}))).into_response()
}

async fn capture_path(State(st): State<AppState>, Json(payload): Json<PathScanPayload>) -> Response {
    let p = PathBuf::from(&payload.file_path);
    let fname = p
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("capture.png")
        .to_string();
    let del = payload.delete_after;
    let ocr = st.ocr.clone();
    let fname_c = fname.clone();
    let res = tokio::task::spawn_blocking(move || {
        let raw_bytes = std::fs::read(&p)
            .map_err(|e| format!("Không thể đọc file ảnh {}: {}", p.display(), e))?;
        let file_size = raw_bytes.len();
        let preview_url = build_preview_data_url(&fname_c, &raw_bytes);
        let r = ocr.scan_image_bytes(&raw_bytes);
        if del {
            let _ = std::fs::remove_file(&p);
        }
        r.map(|v| (v, file_size, preview_url))
    })
    .await;
    match res {
        Ok(Ok((mut val, file_size, preview_url))) => {
            st.lumiscan.polish_ocr_courses(&mut val);
            if let Some(obj) = val.as_object_mut() {
                obj.insert("source_name".to_string(), json!(fname));
                obj.insert("filename".to_string(), json!(fname));
                obj.insert("file_size".to_string(), json!(file_size));
                obj.insert("preview_data_url".to_string(), json!(preview_url));
            }
            Json(val).into_response()
        }
        Ok(Err(err)) => (StatusCode::BAD_REQUEST, Json(json!({"detail": err}))).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, Json(json!({"detail": err.to_string()}))).into_response(),
    }
}

async fn schedule_preview(Json(payload): Json<SchedulePreviewPayload>) -> Json<Value> {
    let sessions = parse_dut_text_schedule(&payload.schedule_text);
    let weeks = parse_weeks(&payload.weeks_text);
    Json(json!({
        "sessions": sessions,
        "weeks": weeks,
        "schedule_formatted": format_sessions(&sessions),
        "weeks_formatted": format_weeks(&weeks),
    }))
}

async fn courses_save(State(st): State<AppState>, Json(payload): Json<SaveCoursesPayload>) -> Json<Value> {
    let mut profiles = st.lumiscan.storage.load_profiles();
    if let Some(p) = profiles.iter_mut().find(|p| p.id == payload.profile_id) {
        if payload.mode == "replace" {
            p.courses = payload.courses.into_iter().map(CourseItem::normalize).collect();
        } else {
            p.courses = merge_courses(&p.courses, &payload.courses);
        }
        // Learn official course names into local course_dict.json
        {
            let mut dict = st.lumiscan.course_dict.lock().unwrap();
            let mut changed = false;
            for c in &p.courses {
                if c.code.len() >= 7 && c.code.chars().take(7).all(|ch| ch.is_ascii_digit()) && !c.name.is_empty() {
                    let prefix = c.code[..7].to_string();
                    if !dict.contains_key(&prefix) {
                        dict.insert(prefix, c.name.clone());
                        changed = true;
                    }
                }
            }
            if changed {
                let _ = st.lumiscan.storage.save_course_dict(&dict);
            }
        }
        let _ = st.lumiscan.storage.save_profiles(&profiles);
    }
    Json(st.lumiscan.get_app_state())
}

async fn courses_upsert(State(st): State<AppState>, Json(payload): Json<UpsertCoursePayload>) -> Json<Value> {
    let mut profiles = st.lumiscan.storage.load_profiles();
    if let Some(p) = profiles.iter_mut().find(|p| p.id == payload.profile_id) {
        let c = payload.course.normalize();
        if let Some(idx) = p.courses.iter().position(|x| x.id == c.id) {
            p.courses[idx] = c;
        } else {
            p.courses.push(c);
        }
        let _ = st.lumiscan.storage.save_profiles(&profiles);
    }
    Json(st.lumiscan.get_app_state())
}

async fn courses_delete(
    State(st): State<AppState>,
    AxumPath((profile_id, course_id)): AxumPath<(String, String)>,
) -> Json<Value> {
    let mut profiles = st.lumiscan.storage.load_profiles();
    if let Some(p) = profiles.iter_mut().find(|p| p.id == profile_id) {
        p.courses.retain(|c| c.id != course_id);
        let _ = st.lumiscan.storage.save_profiles(&profiles);
    }
    Json(st.lumiscan.get_app_state())
}

async fn profiles_create(State(st): State<AppState>, Json(payload): Json<ProfilePayload>) -> Json<Value> {
    let mut profiles = st.lumiscan.storage.load_profiles();
    let aw = payload.anchor_week.unwrap_or(1).max(1);
    let w1 = if !payload.anchor_date.trim().is_empty() {
        compute_week1_monday(&payload.anchor_date, aw)
    } else {
        normalize_to_monday(&payload.week1_monday)
    };
    let prof = ScheduleProfile {
        id: uuid::Uuid::new_v4().to_string()[..8].to_string(),
        name: payload.name.trim().to_string(),
        week1_monday: w1,
        anchor_week: aw,
        period_times: payload
            .period_times
            .as_deref()
            .map(sanitize_period_times)
            .unwrap_or_default(),
        courses: Vec::new(),
    };
    let new_id = prof.id.clone();
    profiles.push(prof);
    let _ = st.lumiscan.storage.save_profiles(&profiles);
    let mut settings = st.lumiscan.storage.load_settings();
    settings.active_profile_id = new_id;
    let _ = st.lumiscan.storage.save_settings(&settings);
    Json(st.lumiscan.get_app_state())
}

async fn profiles_update(
    State(st): State<AppState>,
    AxumPath(profile_id): AxumPath<String>,
    Json(payload): Json<ProfilePayload>,
) -> Json<Value> {
    let mut profiles = st.lumiscan.storage.load_profiles();
    if let Some(p) = profiles.iter_mut().find(|p| p.id == profile_id) {
        if !payload.name.trim().is_empty() {
            p.name = payload.name.trim().to_string();
        }
        let aw = payload.anchor_week.unwrap_or(p.anchor_week).max(1);
        p.anchor_week = aw;
        if !payload.anchor_date.trim().is_empty() {
            p.week1_monday = compute_week1_monday(&payload.anchor_date, aw);
        } else if !payload.week1_monday.trim().is_empty() {
            p.week1_monday = normalize_to_monday(&payload.week1_monday);
        }
        if let Some(pt) = payload.period_times {
            p.period_times = sanitize_period_times(&pt);
        }
        let _ = st.lumiscan.storage.save_profiles(&profiles);
    }
    Json(st.lumiscan.get_app_state())
}

async fn profiles_delete(State(st): State<AppState>, AxumPath(profile_id): AxumPath<String>) -> Response {
    let mut profiles = st.lumiscan.storage.load_profiles();
    if profiles.len() <= 1 {
        return (StatusCode::BAD_REQUEST, Json(json!({"detail": "Không thể xóa học kỳ duy nhất."}))).into_response();
    }
    profiles.retain(|p| p.id != profile_id);
    let _ = st.lumiscan.storage.save_profiles(&profiles);
    let mut settings = st.lumiscan.storage.load_settings();
    if settings.active_profile_id == profile_id {
        settings.active_profile_id = profiles[0].id.clone();
        let _ = st.lumiscan.storage.save_settings(&settings);
    }
    Json(st.lumiscan.get_app_state()).into_response()
}

async fn profiles_switch(State(st): State<AppState>, AxumPath(profile_id): AxumPath<String>) -> Json<Value> {
    let mut settings = st.lumiscan.storage.load_settings();
    settings.active_profile_id = profile_id;
    let _ = st.lumiscan.storage.save_settings(&settings);
    Json(st.lumiscan.get_app_state())
}

async fn settings_update(State(st): State<AppState>, Json(patch): Json<Value>) -> Json<Value> {
    let mut s = st.lumiscan.storage.load_settings();
    if let Some(t) = patch.get("theme").and_then(|v| v.as_str()) {
        s.theme = if t == "dark" { "dark" } else { "light" }.to_string();
    }
    if let Some(n) = patch.get("notify_enabled").and_then(|v| v.as_bool()) {
        s.notify_enabled = n;
    }
    if let Some(m) = patch
        .get("notify_lead_minutes")
        .or_else(|| patch.get("notify_minutes_before"))
        .and_then(|v| v.as_u64())
    {
        s.notify_lead_minutes = (m as u32).clamp(5, 60);
    }
    if let Some(snd) = patch.get("notify_sound").and_then(|v| v.as_bool()) {
        s.notify_sound = snd;
    }
    if let Some(pt) = patch.get("period_times") {
        if let Ok(slots) = serde_json::from_value::<Vec<PeriodSlot>>(pt.clone()) {
            let clean = sanitize_period_times(&slots);
            if !clean.is_empty() {
                s.period_times = clean;
            }
        }
    }
    let _ = st.lumiscan.storage.save_settings(&s);
    Json(st.lumiscan.get_app_state())
}

async fn settings_reset_periods(State(st): State<AppState>) -> Json<Value> {
    let mut s = st.lumiscan.storage.load_settings();
    s.period_times = default_period_slots();
    let _ = st.lumiscan.storage.save_settings(&s);
    Json(st.lumiscan.get_app_state())
}

async fn notify_test(State(st): State<AppState>) -> Json<Value> {
    let app_state = st.lumiscan.get_app_state();
    let has_next = app_state["time_info"]["can_evaluate_today"]
        .as_bool()
        .unwrap_or(false)
        && app_state["time_info"]["next_session"].is_object();

    let (title, msg) = if has_next {
        let name = app_state["time_info"]["next_session"]["course_name"]
            .as_str()
            .unwrap_or("Môn học");
        let room = app_state["time_info"]["next_session"]["room"]
            .as_str()
            .unwrap_or("")
            .trim();
        let st_t = app_state["time_info"]["next_session"]["start_time"]
            .as_str()
            .unwrap_or("");
        (
            "LumiScan · Sắp vào học".to_string(),
            format!(
                "Sắp tới: {}{} lúc {}",
                name,
                if room.is_empty() {
                    String::new()
                } else {
                    format!(" · Phòng {}", room)
                },
                st_t
            ),
        )
    } else {
        (
            "LumiScan · Thử thông báo".to_string(),
            "Thông báo Windows đã hoạt động! (Hôm nay không có lịch học — hệ thống sẽ chỉ tự nhắc khi có tiết.)".to_string(),
        )
    };

    let t_clone = title.clone();
    let m_clone = msg.clone();
    let sent = tokio::task::spawn_blocking(move || crate::win_sys::send_windows_toast(&t_clone, &m_clone))
        .await
        .unwrap_or(false);

    Json(json!({
        "ok": sent,
        "sent": sent,
        "message": if sent {
            msg
        } else {
            "Không gửi được thông báo Windows. Hãy kiểm tra cài đặt Notifications (Do Not Disturb) trong Windows Settings.".to_string()
        }
    }))
}

async fn export_profile(
    State(st): State<AppState>,
    AxumPath((profile_id, fmt)): AxumPath<(String, String)>,
) -> Response {
    let profiles = st.lumiscan.storage.load_profiles();
    let settings = st.lumiscan.storage.load_settings();
    let Some(prof) = profiles.into_iter().find(|p| p.id == profile_id) else {
        return (StatusCode::NOT_FOUND, Json(json!({"detail": "Không tìm thấy học kỳ."}))).into_response();
    };
    match fmt.to_lowercase().as_str() {
        "csv" => {
            let body = export_csv(&prof);
            (
                [
                    (header::CONTENT_TYPE, "text/csv; charset=utf-8"),
                    (header::CONTENT_DISPOSITION, "attachment; filename=\"lumiscan_schedule.csv\""),
                ],
                body,
            )
                .into_response()
        }
        "ics" => {
            let body = export_ics(&prof, &settings.period_times);
            (
                [
                    (header::CONTENT_TYPE, "text/calendar; charset=utf-8"),
                    (header::CONTENT_DISPOSITION, "attachment; filename=\"lumiscan_schedule.ics\""),
                ],
                body,
            )
                .into_response()
        }
        _ => {
            let body = serde_json::to_string_pretty(&prof).unwrap_or_default();
            (
                [
                    (header::CONTENT_TYPE, "application/json; charset=utf-8"),
                    (header::CONTENT_DISPOSITION, "attachment; filename=\"lumiscan_schedule.json\""),
                ],
                body,
            )
                .into_response()
        }
    }
}
