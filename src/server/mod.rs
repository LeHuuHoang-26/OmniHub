//! Unified Axum HTTP Router combining all 6 OmniHub modules and static UI bundles.

pub mod bots;
pub mod companion;
pub mod hub;
pub mod lnkscan;
pub mod lumiscan;
pub mod telegram;

use crate::paths::paths;
use crate::state::AppState;
use axum::extract::Request;
use axum::http::header;
use axum::middleware::{self, Next};
use axum::response::Response;
use axum::Router;
use tower_http::services::ServeDir;

async fn cache_control_middleware(req: Request, next: Next) -> Response {
    let path = req.uri().path().to_string();
    let has_v = req
        .uri()
        .query()
        .map(|q| q.split('&').any(|kv| kv.starts_with("v=")))
        .unwrap_or(false);
    let mut resp = next.run(req).await;
    resp.headers_mut().insert(
        header::HeaderName::from_static("origin-agent-cluster"),
        header::HeaderValue::from_static("?1"),
    );
    if path == "/" || path == "/modules/lumiscan/" || path == "/modules/telegram/" {
        resp.headers_mut().insert(
            header::CACHE_CONTROL,
            "no-cache, must-revalidate".parse().unwrap(),
        );
    } else if path.starts_with("/static/") || path.starts_with("/modules/") {
        let val = if has_v {
            "public, max-age=31536000, immutable"
        } else {
            "no-cache, must-revalidate"
        };
        resp.headers_mut()
            .insert(header::CACHE_CONTROL, val.parse().unwrap());
    }
    resp
}

pub fn build_router(state: AppState) -> Router {
    let p = paths();
    Router::new()
        .merge(hub::router())
        .merge(lumiscan::router())
        .merge(bots::router())
        .merge(companion::router())
        .merge(lnkscan::router())
        .merge(telegram::router())
        .nest_service("/static", ServeDir::new(&p.web_dir))
        .nest_service("/modules/lumiscan/static", ServeDir::new(&p.lumi_static_dir))
        .nest_service("/modules/telegram/static", ServeDir::new(&p.tg_static_dir))
        .layer(middleware::from_fn(cache_control_middleware))
        .with_state(state)
}
