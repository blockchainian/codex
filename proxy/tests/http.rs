use std::sync::{
    Arc, Mutex,
    atomic::{AtomicUsize, Ordering::Relaxed},
};

use axum::{
    Json, Router,
    body::Bytes,
    http::{HeaderMap, StatusCode, Uri, header},
    response::IntoResponse,
    routing::{get, post},
};
use serde_json::json;

use super::support::{
    OVERLOAD, Proxy, RESPONSES, error, event_types, gzip, read_json, read_sse, reject, send_sse,
};

const INPUT: &str = r#"{"model":"gpt-5","input":"hello"}"#;
const OUTPUT_EVENTS: [&str; 3] = [
    "response.created",
    "response.output_text.delta",
    "response.completed",
];

#[tokio::test]
async fn replays_the_body_on_503_overload() {
    let requests = Arc::new(Mutex::new(Vec::new()));
    let upstream = Router::new().route(
        RESPONSES,
        post({
            let requests = requests.clone();
            move |body: Bytes| async move {
                let mut requests = requests.lock().unwrap();
                requests.push(body);
                if requests.len() <= 2 {
                    return reject(StatusCode::SERVICE_UNAVAILABLE, OVERLOAD);
                }

                send_sse(vec![
                    json!({"type": "response.created"}),
                    json!({"type": "response.output_text.delta", "delta": "hi"}),
                    json!({"type": "response.completed"}),
                ])
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let events = read_sse(proxy.post(INPUT).await).await;

    assert_eq!(event_types(&events), OUTPUT_EVENTS);
    assert_eq!(
        *requests.lock().unwrap(),
        vec![Bytes::from_static(INPUT.as_bytes()); 3]
    );
    let health = proxy.health().await;
    assert_eq!(health["http_retries"], 2);
    assert_eq!(health["retries_total"], 2);
}

#[tokio::test]
async fn retries_overload_frames_and_discards_failed_preambles() {
    let attempts = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        post({
            let attempts = attempts.clone();
            move || async move {
                let attempt = attempts.fetch_add(1, Relaxed) + 1;
                let created = json!({"type": "response.created", "attempt": attempt});
                send_sse(match attempt {
                    1 => vec![
                        created,
                        json!({"type": "response.in_progress", "attempt": attempt}),
                        json!({"type": "error", "error": {"code": OVERLOAD}}),
                    ],
                    2 => vec![
                        created,
                        json!({"type": "response.failed", "response": error(OVERLOAD)}),
                    ],
                    _ => vec![
                        created,
                        json!({"type": "response.output_text.delta", "delta": "ok"}),
                        json!({"type": "response.completed"}),
                    ],
                })
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let events = read_sse(proxy.post(INPUT).await).await;

    assert_eq!(attempts.load(Relaxed), 3);
    assert_eq!(events[0], json!({"type": "response.created", "attempt": 3}));
    assert_eq!(event_types(&events), OUTPUT_EVENTS);
    assert_eq!(proxy.health().await["http_retries"], 2);
}

#[tokio::test]
async fn forwards_unrelated_503_and_429_errors() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        post({
            let calls = calls.clone();
            move || async move {
                if calls.fetch_add(1, Relaxed) == 0 {
                    reject(StatusCode::SERVICE_UNAVAILABLE, "service_unavailable")
                } else {
                    reject(StatusCode::TOO_MANY_REQUESTS, "rate_limit_exceeded")
                }
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let response = proxy.post(INPUT).await;
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(read_json(response).await, error("service_unavailable"));

    let response = proxy.post(INPUT).await;
    assert_eq!(response.status(), StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(read_json(response).await, error("rate_limit_exceeded"));

    assert_eq!(calls.load(Relaxed), 2);
    assert_eq!(proxy.health().await["http_retries"], 0);
}

#[tokio::test]
async fn returns_the_last_overload_when_the_retry_limit_is_reached() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        post({
            let calls = calls.clone();
            move || async move {
                let attempt = calls.fetch_add(1, Relaxed) + 1;
                (
                    StatusCode::SERVICE_UNAVAILABLE,
                    Json(json!({"error": {"code": OVERLOAD}, "attempt": attempt})),
                )
            }
        }),
    );
    let proxy = Proxy::start(upstream, 1).await;

    let response = proxy.post(INPUT).await;
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        read_json(response).await,
        json!({"error": {"code": OVERLOAD}, "attempt": 2}),
    );

    assert_eq!(calls.load(Relaxed), 2);
    assert_eq!(proxy.health().await["http_retries"], 1);
}

#[tokio::test]
async fn forwards_overload_after_sse_output() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        post({
            let calls = calls.clone();
            move || async move {
                calls.fetch_add(1, Relaxed);
                send_sse(vec![
                    json!({"type": "response.created"}),
                    json!({"type": "response.output_text.delta", "delta": "partial"}),
                    json!({"type": "error", "error": {"code": OVERLOAD}}),
                ])
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let events = read_sse(proxy.post(INPUT).await).await;

    assert_eq!(calls.load(Relaxed), 1);
    assert_eq!(proxy.health().await["http_retries"], 0);
    assert_eq!(
        event_types(&events),
        ["response.created", "response.output_text.delta", "error"]
    );
    assert_eq!(events[2]["error"]["code"], OVERLOAD);
}

#[tokio::test]
async fn decompresses_the_request_and_strips_the_encoding_header() {
    let upstream = Router::new().route(
        RESPONSES,
        post(|headers: HeaderMap, body: Bytes| async move {
            assert!(!headers.contains_key(header::CONTENT_ENCODING));
            assert_eq!(body, INPUT.as_bytes());
            Json(json!({"ok": true}))
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let response = proxy
        .client
        .post(format!("{}{RESPONSES}", proxy.base_url))
        .header(header::CONTENT_ENCODING, "gzip")
        .header(header::CONTENT_TYPE, "application/json")
        .body(gzip(INPUT.as_bytes()))
        .send()
        .await
        .unwrap();

    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(read_json(response).await, json!({"ok": true}));
}

#[tokio::test]
async fn passes_other_paths_and_queries_through_without_retry() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        "/backend-api/models",
        get({
            let calls = calls.clone();
            move |uri: Uri| async move {
                calls.fetch_add(1, Relaxed);
                (
                    StatusCode::SERVICE_UNAVAILABLE,
                    Json(json!({"error": {"code": OVERLOAD}, "query": uri.query()})),
                )
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    let response = proxy
        .client
        .get(format!(
            "{}/backend-api/models?client=codex",
            proxy.base_url
        ))
        .send()
        .await
        .unwrap();

    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(
        read_json(response).await,
        json!({"error": {"code": OVERLOAD}, "query": "client=codex"}),
    );
    assert_eq!(calls.load(Relaxed), 1);
    assert_eq!(proxy.health().await["http_retries"], 0);
}

#[tokio::test]
async fn reports_requests_and_retries_in_health() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        post(move || async move {
            if calls.fetch_add(1, Relaxed) == 0 {
                reject(StatusCode::SERVICE_UNAVAILABLE, OVERLOAD)
            } else {
                Json(json!({"ok": true})).into_response()
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;

    assert_eq!(
        proxy.health().await,
        json!({
            "status": "ok", "requests_total": 0, "retries_total": 0,
            "http_retries": 0, "ws_retries": 0,
        }),
    );
    assert_eq!(proxy.post(INPUT).await.status(), StatusCode::OK);
    assert_eq!(
        proxy.health().await,
        json!({
            "status": "ok", "requests_total": 1, "retries_total": 1,
            "http_retries": 1, "ws_retries": 0,
        }),
    );
}
