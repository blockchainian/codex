use std::{
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering::Relaxed},
    },
    time::Duration,
};

use axum::{
    Json, Router,
    extract::{Request, State},
    http::{HeaderMap, HeaderName, StatusCode, Uri, header},
    response::{IntoResponse, Response},
    routing::get,
};
use reqwest::{Client, Url};
use serde_json::{Value, json};
use tower_http::decompression::RequestDecompressionLayer;

use crate::{http_proxy, websocket};

pub const MAX_PREAMBLE_BYTES: usize = 8 * 1024 * 1024;

pub type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

pub struct Proxy {
    pub client: Client,
    upstream: String,
    max_retries: usize,
    retry_delay: Duration,
    requests: AtomicU64,
    http_retries: AtomicU64,
    ws_retries: AtomicU64,
}

#[derive(Clone, Copy, Debug)]
pub enum Transport {
    Http,
    WebSocket,
}

impl Proxy {
    pub fn url(&self, uri: &Uri) -> String {
        let path = uri.path_and_query().map_or("/", |value| value.as_str());
        format!("{}{path}", self.upstream)
    }

    pub async fn retry(&self, attempts: &mut usize, transport: Transport) -> bool {
        if self.max_retries != 0 && *attempts >= self.max_retries {
            return false;
        }

        *attempts += 1;
        match transport {
            Transport::Http => &self.http_retries,
            Transport::WebSocket => &self.ws_retries,
        }
        .fetch_add(1, Relaxed);
        tracing::debug!(
            ?transport,
            attempt = *attempts,
            "Retrying server_is_overloaded"
        );

        if !self.retry_delay.is_zero() {
            tokio::time::sleep(self.retry_delay).await;
        }
        true
    }
}

pub fn build(mut upstream: Url, max_retries: usize, retry_delay: Duration) -> Result<Router> {
    match upstream.scheme() {
        "http" | "https" => {}
        "ws" => upstream.set_scheme("http").expect("special URL scheme"),
        "wss" => upstream.set_scheme("https").expect("special URL scheme"),
        _ => return Err("upstream URL must use HTTP or HTTPS".into()),
    }
    if !upstream.username().is_empty() || upstream.password().is_some() {
        return Err("upstream URL must not contain credentials".into());
    }
    upstream.set_query(None);
    upstream.set_fragment(None);

    let proxy = Proxy {
        client: Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .build()?,
        upstream: upstream.as_str().trim_end_matches('/').to_owned(),
        max_retries,
        retry_delay,
        requests: AtomicU64::new(0),
        http_retries: AtomicU64::new(0),
        ws_retries: AtomicU64::new(0),
    };

    Ok(Router::new()
        .route("/_proxy/health", get(health))
        .fallback(forward)
        .layer(RequestDecompressionLayer::new())
        .with_state(Arc::new(proxy)))
}

async fn health(State(proxy): State<Arc<Proxy>>) -> Json<Value> {
    let http_retries = proxy.http_retries.load(Relaxed);
    let ws_retries = proxy.ws_retries.load(Relaxed);
    Json(json!({
        "status": "ok",
        "requests_total": proxy.requests.load(Relaxed),
        "retries_total": http_retries + ws_retries,
        "http_retries": http_retries,
        "ws_retries": ws_retries,
    }))
}

async fn forward(State(proxy): State<Arc<Proxy>>, request: Request) -> Response {
    proxy.requests.fetch_add(1, Relaxed);
    let responses = request
        .uri()
        .path()
        .trim_end_matches('/')
        .ends_with("/responses");
    let url = proxy.url(request.uri());

    let result = if responses && has_token(request.headers(), header::UPGRADE, "websocket") {
        websocket::forward(proxy, request, url).await
    } else {
        http_proxy::forward(&proxy, request, url, responses).await
    };

    result.unwrap_or_else(|_| {
        tracing::warn!("Proxy forwarding failed");
        (StatusCode::BAD_GATEWAY, "Proxy forwarding failed").into_response()
    })
}

pub fn has_token(headers: &HeaderMap, name: HeaderName, token: &str) -> bool {
    tokens(headers, name).any(|value| value.eq_ignore_ascii_case(token))
}

pub fn tokens(headers: &HeaderMap, name: HeaderName) -> impl Iterator<Item = &str> {
    headers
        .get_all(name)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(',').map(str::trim))
}

pub fn strip_hop_headers(headers: &mut HeaderMap) {
    // Connection can nominate additional hop-by-hop headers.
    let nominated: Vec<_> = tokens(headers, header::CONNECTION)
        .filter_map(|name| HeaderName::from_bytes(name.as_bytes()).ok())
        .collect();
    for name in nominated {
        headers.remove(name);
    }

    for name in [
        "connection",
        "keep-alive",
        "proxy-connection",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    ] {
        headers.remove(name);
    }
}
