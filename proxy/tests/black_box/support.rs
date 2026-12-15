use std::{
    io::Write,
    net::{Ipv4Addr, SocketAddr},
    process::Stdio,
    time::Duration,
};

use axum::{
    Json, Router,
    body::{Body, Bytes},
    http::{HeaderMap, StatusCode, header},
    response::{IntoResponse, Response},
};
use flate2::{Compression, write::GzEncoder};
use futures_util::stream;
use reqwest::Client;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    net::TcpListener,
    process::{Child, Command},
    task::JoinHandle,
    time::timeout,
};

pub const RESPONSES: &str = "/backend-api/codex/responses";
pub const OVERLOAD: &str = "server_is_overloaded";
pub const TIMEOUT: Duration = Duration::from_secs(5);

pub struct Proxy {
    pub base_url: String,
    pub client: Client,
    _process: Child,
    upstream: JoinHandle<()>,
}

impl Proxy {
    pub async fn start(router: Router, max_retries: usize) -> Self {
        let (address, upstream) = serve(router).await;
        let mut process = Command::new(env!("CARGO_BIN_EXE_overload-retry-proxy"))
            .args([
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--upstream",
                &format!("http://{address}"),
                "--max-retries",
                &max_retries.to_string(),
            ])
            .stderr(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();

        let stderr = process.stderr.take().unwrap();
        let address = timeout(TIMEOUT, read_address(BufReader::new(stderr)))
            .await
            .expect("proxy must bind before startup deadline");
        let client = Client::builder()
            .no_proxy()
            .timeout(TIMEOUT)
            .build()
            .unwrap();

        Self {
            base_url: format!("http://{address}"),
            client,
            _process: process,
            upstream,
        }
    }

    pub async fn health(&self) -> Value {
        let response = self
            .client
            .get(format!("{}/_proxy/health", self.base_url))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        read_json(response).await
    }

    pub async fn post(&self, payload: &'static str) -> reqwest::Response {
        self.client
            .post(format!("{}{RESPONSES}", self.base_url))
            .header(header::CONTENT_TYPE, "application/json")
            .body(payload)
            .send()
            .await
            .unwrap()
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.upstream.abort();
    }
}

async fn serve(router: Router) -> (SocketAddr, JoinHandle<()>) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).await.unwrap();
    let address = listener.local_addr().unwrap();
    let task = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    (address, task)
}

async fn read_address(stderr: BufReader<tokio::process::ChildStderr>) -> SocketAddr {
    let mut lines = stderr.lines();
    let mut startup = Vec::new();
    while let Some(line) = lines.next_line().await.unwrap() {
        if let Some(address) = line
            .split_whitespace()
            .find_map(|field| field.strip_prefix("address="))
        {
            return address.parse().unwrap();
        }
        startup.push(line);
    }

    panic!("proxy exited before listening:\n{}", startup.join("\n"));
}

pub async fn read_json(response: reqwest::Response) -> Value {
    serde_json::from_slice(&response.bytes().await.unwrap()).unwrap()
}

pub fn error(code: &str) -> Value {
    json!({"error": {"code": code}})
}

pub fn reject(status: StatusCode, code: &str) -> Response {
    (status, Json(error(code))).into_response()
}

pub fn send_sse(events: Vec<Value>) -> Response {
    let chunks = events
        .into_iter()
        .map(|event| Bytes::from(format!("data: {event}\n\n")))
        .collect::<Vec<_>>();
    let headers =
        HeaderMap::from_iter([(header::CONTENT_TYPE, "text/event-stream".parse().unwrap())]);
    (headers, stream_body(chunks)).into_response()
}

pub fn stream_body(chunks: Vec<Bytes>) -> Body {
    Body::from_stream(stream::iter(
        chunks.into_iter().map(Ok::<_, std::convert::Infallible>),
    ))
}

pub async fn read_sse(response: reqwest::Response) -> Vec<Value> {
    assert_eq!(response.status(), StatusCode::OK);
    response
        .text()
        .await
        .unwrap()
        .lines()
        .filter_map(|line| line.strip_prefix("data:"))
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

pub fn event_types(events: &[Value]) -> Vec<&str> {
    events
        .iter()
        .map(|event| event["type"].as_str().unwrap())
        .collect()
}

pub fn gzip(data: &[u8]) -> Vec<u8> {
    let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
    encoder.write_all(data).unwrap();
    encoder.finish().unwrap()
}
