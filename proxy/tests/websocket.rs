use std::sync::{
    Arc, Mutex,
    atomic::{AtomicUsize, Ordering::Relaxed},
};

use axum::{
    Router,
    body::Bytes,
    extract::ws::{CloseFrame, Message, WebSocket, WebSocketUpgrade},
    http::{HeaderMap, StatusCode, header},
    response::IntoResponse,
    routing::get,
};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use tokio::{net::TcpStream, time::timeout};
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async,
    tungstenite::{
        Error, Message as Frame, client::IntoClientRequest, protocol::frame::coding::CloseCode,
    },
};

use super::support::{
    OVERLOAD, Proxy, RESPONSES, TIMEOUT, error, event_types, gzip, reject, stream_body,
};

type ClientSocket = WebSocketStream<MaybeTlsStream<TcpStream>>;

const OUTPUT_EVENTS: [&str; 3] = [
    "response.created",
    "response.output_text.delta",
    "response.completed",
];

#[tokio::test]
async fn retries_plain_and_chunked_gzip_overload_handshakes() {
    let attempts = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(
        RESPONSES,
        get({
            let attempts = attempts.clone();
            move |upgrade: WebSocketUpgrade| async move {
                match attempts.fetch_add(1, Relaxed) {
                    0 => reject(StatusCode::SERVICE_UNAVAILABLE, OVERLOAD),
                    1 => {
                        let compressed = Bytes::from(gzip(error(OVERLOAD).to_string().as_bytes()));
                        (
                            StatusCode::SERVICE_UNAVAILABLE,
                            [
                                (header::CONTENT_TYPE, "application/json"),
                                (header::CONTENT_ENCODING, "gzip"),
                            ],
                            stream_body(vec![compressed.slice(..12), compressed.slice(12..)]),
                        )
                            .into_response()
                    }
                    _ => upgrade.on_upgrade(|mut socket| async move {
                        assert_eq!(read_create(&mut socket).await, "hello");
                        send_output(&mut socket, "connected", 1).await;
                    }),
                }
            }
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;
    let mut socket = connect(&proxy, RESPONSES).await;

    create(&mut socket, "hello").await;
    let frames = read_events(&mut socket, 3).await;

    assert_eq!(attempts.load(Relaxed), 3);
    assert_eq!(event_types(&frames), OUTPUT_EVENTS);
    assert_eq!(frames[1]["delta"], "connected");
    assert_eq!(proxy.health().await["ws_retries"], 2);
}

#[tokio::test]
async fn forwards_websocket_protocol_headers_binary_and_close_code() {
    let upstream = Router::new().route(
        RESPONSES,
        get(|headers: HeaderMap, upgrade: WebSocketUpgrade| async move {
            assert_eq!(headers[header::AUTHORIZATION], "Bearer test-only");
            assert_eq!(headers[header::ORIGIN], "http://localhost");
            upgrade
                .protocols(["responses"])
                .on_upgrade(|mut socket| async move {
                    let Some(Ok(Message::Binary(payload))) = socket.recv().await else {
                        panic!("expected binary frame");
                    };
                    socket.send(Message::Binary(payload)).await.unwrap();
                    socket
                        .send(Message::Close(Some(CloseFrame {
                            code: 1008,
                            reason: "policy".into(),
                        })))
                        .await
                        .unwrap();
                })
        }),
    );
    let proxy = Proxy::start(upstream, 0).await;
    let mut request = websocket_url(&proxy, RESPONSES)
        .into_client_request()
        .unwrap();
    request.headers_mut().extend([
        (
            header::SEC_WEBSOCKET_PROTOCOL,
            "codex, responses".parse().unwrap(),
        ),
        (header::AUTHORIZATION, "Bearer test-only".parse().unwrap()),
        (header::ORIGIN, "http://localhost".parse().unwrap()),
    ]);
    let (mut socket, handshake) = timeout(TIMEOUT, connect_async(request))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        handshake.headers()[header::SEC_WEBSOCKET_PROTOCOL],
        "responses"
    );

    socket
        .send(Frame::Binary(Bytes::from_static(b"binary")))
        .await
        .unwrap();
    assert_eq!(
        read_frame(&mut socket).await,
        Frame::Binary(Bytes::from_static(b"binary"))
    );
    let Frame::Close(Some(close)) = read_frame(&mut socket).await else {
        panic!("expected close frame");
    };
    assert_eq!(close.code, CloseCode::Policy);
    assert_eq!(proxy.health().await["ws_retries"], 0);
}

#[tokio::test]
async fn replays_each_overload_format_and_reconnects_when_upstream_closes() {
    let connections = Arc::new(AtomicUsize::new(0));
    let attempts = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new().route(RESPONSES, get({
        let connections = connections.clone();
        let attempts = attempts.clone();
        move |upgrade: WebSocketUpgrade| async move {
            connections.fetch_add(1, Relaxed);
            upgrade.on_upgrade(move |mut socket| async move {
                loop {
                    assert_eq!(read_create(&mut socket).await, "retry-me");
                    match attempts.fetch_add(1, Relaxed) + 1 {
                        1 => {
                            send(&mut socket, json!({"type": "response.created", "attempt": 1})).await;
                            send(&mut socket, json!({"type": "error", "error": {"code": OVERLOAD}})).await;
                        }
                        2 => {
                            send(&mut socket, json!({"type": "error", "status": 503, "error": {"code": OVERLOAD}})).await;
                            socket.send(Message::Close(None)).await.unwrap();
                            break;
                        }
                        3 => {
                            send(&mut socket, json!({"type": "response.created", "attempt": 3})).await;
                            send(&mut socket, json!({"type": "response.in_progress", "attempt": 3})).await;
                            send(&mut socket, json!({"type": "response.failed", "response": error(OVERLOAD)})).await;
                        }
                        attempt => {
                            send(&mut socket, json!({"type": "response.created", "attempt": attempt})).await;
                            send(&mut socket, json!({"type": "response.output_text.delta", "delta": "recovered"})).await;
                            send(&mut socket, json!({"type": "response.completed"})).await;
                            break;
                        }
                    }
                }
            })
        }
    }));
    let proxy = Proxy::start(upstream, 0).await;
    let mut socket = connect(&proxy, RESPONSES).await;

    create(&mut socket, "retry-me").await;
    let frames = read_events(&mut socket, 3).await;

    assert_eq!(connections.load(Relaxed), 2);
    assert_eq!(attempts.load(Relaxed), 4);
    assert_eq!(frames[0], json!({"type": "response.created", "attempt": 4}));
    assert_eq!(frames[1]["delta"], "recovered");
    assert_eq!(frames[2]["type"], "response.completed");
    assert_eq!(proxy.health().await["ws_retries"], 3);
}

#[tokio::test]
async fn forwards_late_overload_and_starts_a_new_retry_window_on_the_same_connection() {
    let inputs = Arc::new(Mutex::new(Vec::new()));
    let upstream = Router::new().route(
        RESPONSES,
        get({
            let inputs = inputs.clone();
            move |upgrade: WebSocketUpgrade| async move {
                upgrade.on_upgrade(move |mut socket| async move {
                    let input = read_create(&mut socket).await;
                    inputs.lock().unwrap().push(input);
                    send(&mut socket, json!({"type": "response.created", "turn": 1})).await;
                    send(
                        &mut socket,
                        json!({"type": "response.output_text.delta", "delta": "one"}),
                    )
                    .await;
                    send(
                        &mut socket,
                        json!({"type": "error", "error": {"code": OVERLOAD}}),
                    )
                    .await;

                    let input = read_create(&mut socket).await;
                    inputs.lock().unwrap().push(input);
                    send(
                        &mut socket,
                        json!({"type": "error", "error": {"code": OVERLOAD}}),
                    )
                    .await;

                    let input = read_create(&mut socket).await;
                    inputs.lock().unwrap().push(input);
                    send_output(&mut socket, "two", 2).await;
                })
            }
        }),
    );
    let proxy = Proxy::start(upstream, 1).await;
    let mut socket = connect(&proxy, RESPONSES).await;

    create(&mut socket, "turn-1").await;
    let first = read_events(&mut socket, 3).await;
    create(&mut socket, "turn-2").await;
    let second = read_events(&mut socket, 3).await;

    assert_eq!(first[1]["delta"], "one");
    assert_eq!(first[2]["error"]["code"], OVERLOAD);
    assert_eq!(second[1]["delta"], "two");
    assert_eq!(*inputs.lock().unwrap(), ["turn-1", "turn-2", "turn-2"]);
    assert_eq!(proxy.health().await["ws_retries"], 1);
}

#[tokio::test]
async fn forwards_unrelated_handshake_and_frame_errors() {
    let calls = Arc::new(AtomicUsize::new(0));
    let upstream = Router::new()
        .route(
            "/handshake/responses",
            get({
                let calls = calls.clone();
                move || async move {
                    calls.fetch_add(1, Relaxed);
                    reject(StatusCode::SERVICE_UNAVAILABLE, "service_unavailable")
                }
            }),
        )
        .route(
            "/frame/responses",
            get(|upgrade: WebSocketUpgrade| async move {
                upgrade.on_upgrade(|mut socket| async move {
                    assert_eq!(read_create(&mut socket).await, "hello");
                    send(
                        &mut socket,
                        json!({"type": "error", "error": {"code": "rate_limit_exceeded"}}),
                    )
                    .await;
                })
            }),
        );
    let proxy = Proxy::start(upstream, 0).await;

    let rejection = timeout(
        TIMEOUT,
        connect_async(websocket_url(&proxy, "/handshake/responses")),
    )
    .await
    .unwrap()
    .unwrap_err();
    let Error::Http(response) = rejection else {
        panic!("expected an HTTP rejection, got {rejection}");
    };
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(calls.load(Relaxed), 1);

    let mut socket = connect(&proxy, "/frame/responses").await;
    create(&mut socket, "hello").await;
    let frames = read_events(&mut socket, 1).await;

    assert_eq!(frames[0]["error"]["code"], "rate_limit_exceeded");
    assert_eq!(proxy.health().await["ws_retries"], 0);
}

fn websocket_url(proxy: &Proxy, path: &str) -> String {
    let authority = proxy.base_url.strip_prefix("http://").unwrap();
    format!("ws://{authority}{path}")
}

async fn connect(proxy: &Proxy, path: &str) -> ClientSocket {
    let (socket, _) = timeout(TIMEOUT, connect_async(websocket_url(proxy, path)))
        .await
        .unwrap()
        .unwrap();
    socket
}

async fn create(socket: &mut ClientSocket, input: &str) {
    let payload = json!({"type": "response.create", "input": input});
    socket
        .send(Frame::Text(payload.to_string().into()))
        .await
        .unwrap();
}

async fn read_frame(socket: &mut ClientSocket) -> Frame {
    timeout(TIMEOUT, socket.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap()
}

async fn read_events(socket: &mut ClientSocket, count: usize) -> Vec<Value> {
    let mut events = Vec::new();
    for _ in 0..count {
        let Frame::Text(text) = read_frame(socket).await else {
            panic!("expected text frame");
        };
        events.push(serde_json::from_str(text.as_str()).unwrap());
    }
    events
}

async fn read_create(socket: &mut WebSocket) -> String {
    let Some(Ok(Message::Text(text))) = socket.recv().await else {
        panic!("expected response.create");
    };
    let event: Value = serde_json::from_str(text.as_str()).unwrap();
    assert_eq!(event["type"], "response.create");
    event["input"].as_str().unwrap().to_owned()
}

async fn send(socket: &mut WebSocket, event: Value) {
    socket
        .send(Message::Text(event.to_string().into()))
        .await
        .unwrap();
}

async fn send_output(socket: &mut WebSocket, delta: &str, turn: usize) {
    send(socket, json!({"type": "response.created", "turn": turn})).await;
    send(
        socket,
        json!({"type": "response.output_text.delta", "delta": delta}),
    )
    .await;
    send(socket, json!({"type": "response.completed"})).await;
}
