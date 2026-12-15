use std::sync::Arc;

use axum::{
    body::Body,
    extract::Request,
    http::{HeaderValue, Method, StatusCode, Version, header},
    response::{IntoResponse, Response},
};
use futures_util::{SinkExt, StreamExt};
use hyper_util::rt::TokioIo;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio_tungstenite::{
    WebSocketStream,
    tungstenite::{
        Message, Utf8Bytes,
        handshake::{client::generate_key, derive_accept_key},
        protocol::{Role, WebSocketConfig},
    },
};

use crate::{
    event::{Event, classify, is_overload},
    server::{MAX_PREAMBLE_BYTES, Proxy, Result, Transport, has_token, strip_hop_headers, tokens},
};

type Upstream = WebSocketStream<reqwest::Upgraded>;

#[derive(Default)]
struct Turn {
    create: Utf8Bytes,
    preamble: Vec<Message>,
    preamble_bytes: usize,
    attempts: usize,
    resent: bool,
}

pub async fn forward(proxy: Arc<Proxy>, mut request: Request, url: String) -> Result<Response> {
    let headers = request.headers();
    let Some(key) = headers.get(header::SEC_WEBSOCKET_KEY) else {
        return Ok(StatusCode::BAD_REQUEST.into_response());
    };
    if request.method() != Method::GET
        || !has_token(headers, header::CONNECTION, "upgrade")
        || headers.get(header::SEC_WEBSOCKET_VERSION) != Some(&HeaderValue::from_static("13"))
    {
        return Ok(StatusCode::BAD_REQUEST.into_response());
    }

    let accept = derive_accept_key(key.as_bytes());
    let protocols = headers.get_all(header::SEC_WEBSOCKET_PROTOCOL);
    let mut upstream_headers = headers.clone();
    strip_hop_headers(&mut upstream_headers);
    for name in [
        header::HOST,
        header::CONTENT_LENGTH,
        header::SEC_WEBSOCKET_KEY,
        header::SEC_WEBSOCKET_VERSION,
        header::SEC_WEBSOCKET_EXTENSIONS,
        header::SEC_WEBSOCKET_PROTOCOL,
    ] {
        upstream_headers.remove(name);
    }
    for protocol in protocols {
        upstream_headers.append(header::SEC_WEBSOCKET_PROTOCOL, protocol.clone());
    }

    let upstream_request = proxy
        .client
        .get(url)
        .version(Version::HTTP_11)
        .headers(upstream_headers)
        .header(header::CONNECTION, "upgrade")
        .header(header::UPGRADE, "websocket")
        .header(header::SEC_WEBSOCKET_VERSION, "13")
        .build()?;
    let (upstream, protocol) = match connect(&proxy, &upstream_request).await? {
        Ok(socket) => socket,
        Err(response) => return Ok(response),
    };

    let upgrade = hyper::upgrade::on(&mut request);
    let mut downstream = StatusCode::SWITCHING_PROTOCOLS.into_response();
    let headers = downstream.headers_mut();
    headers.insert(header::CONNECTION, HeaderValue::from_static("upgrade"));
    headers.insert(header::UPGRADE, HeaderValue::from_static("websocket"));
    headers.insert(header::SEC_WEBSOCKET_ACCEPT, accept.parse()?);
    if let Some(protocol) = &protocol {
        headers.insert(header::SEC_WEBSOCKET_PROTOCOL, protocol.clone());
    }

    tokio::spawn(async move {
        if let Ok(io) = upgrade.await {
            let client =
                WebSocketStream::from_raw_socket(TokioIo::new(io), Role::Server, Some(config()))
                    .await;
            if relay(&proxy, &upstream_request, protocol, client, upstream)
                .await
                .is_err()
            {
                tracing::debug!("WebSocket relay ended with an error");
            }
        }
    });
    Ok(downstream)
}

async fn connect(
    proxy: &Proxy,
    request: &reqwest::Request,
) -> Result<std::result::Result<(Upstream, Option<HeaderValue>), Response>> {
    let mut attempts = 0;
    loop {
        let key = generate_key();
        let mut handshake = request
            .try_clone()
            .expect("WebSocket handshake has no body");
        handshake
            .headers_mut()
            .insert(header::SEC_WEBSOCKET_KEY, key.parse()?);
        let response = proxy.client.execute(handshake).await?;
        let status = response.status();
        if status != StatusCode::SWITCHING_PROTOCOLS {
            let mut headers = response.headers().clone();
            let body = response.bytes().await?;
            if status == StatusCode::SERVICE_UNAVAILABLE
                && is_overload(&body)
                && proxy.retry(&mut attempts, Transport::WebSocket).await
            {
                continue;
            }
            strip_hop_headers(&mut headers);
            let mut downstream = Response::new(Body::from(body));
            *downstream.status_mut() = status;
            *downstream.headers_mut() = headers;
            return Ok(Err(downstream));
        }

        let headers = response.headers();
        let expected = derive_accept_key(key.as_bytes());
        if !has_token(headers, header::CONNECTION, "upgrade")
            || !has_token(headers, header::UPGRADE, "websocket")
            || headers
                .get(header::SEC_WEBSOCKET_ACCEPT)
                .map(HeaderValue::as_bytes)
                != Some(expected.as_bytes())
            || headers.contains_key(header::SEC_WEBSOCKET_EXTENSIONS)
        {
            return Err("invalid upstream WebSocket handshake".into());
        }

        let protocol = headers.get(header::SEC_WEBSOCKET_PROTOCOL).cloned();
        if let Some(protocol) = &protocol
            && !tokens(request.headers(), header::SEC_WEBSOCKET_PROTOCOL)
                .any(|offered| offered.as_bytes() == protocol.as_bytes())
        {
            return Err("upstream selected an unoffered WebSocket protocol".into());
        }

        let socket = WebSocketStream::from_raw_socket(
            response.upgrade().await?,
            Role::Client,
            Some(config()),
        )
        .await;
        return Ok(Ok((socket, protocol)));
    }
}

async fn relay(
    proxy: &Proxy,
    request: &reqwest::Request,
    protocol: Option<HeaderValue>,
    mut client: WebSocketStream<impl AsyncRead + AsyncWrite + Unpin>,
    mut upstream: Upstream,
) -> Result<()> {
    let mut turn: Option<Turn> = None;

    loop {
        let frame = tokio::select! {
            frame = client.next() => {
                match frame.transpose()? {
                    Some(Message::Close(close)) => {
                        let _ = upstream.send(Message::Close(close)).await;
                        let _ = client.flush().await;
                        return Ok(());
                    }
                    Some(Message::Ping(_)) => client.flush().await?,
                    Some(frame @ (Message::Text(_) | Message::Binary(_))) => {
                        if let Message::Text(text) = &frame
                            && classify(text.as_bytes()) == Event::Create
                        {
                            turn = Some(Turn { create: text.clone(), ..Turn::default() });
                        }
                        upstream.send(frame).await?;
                    }
                    Some(_) => {}
                    None => return Ok(()),
                }
                continue;
            }
            frame = upstream.next() => frame,
        };

        match frame {
            Some(Ok(Message::Ping(_))) => upstream.flush().await?,
            Some(Ok(Message::Pong(_) | Message::Frame(_))) => {}
            Some(Ok(frame @ (Message::Text(_) | Message::Binary(_)))) => {
                if let Some(active) = &mut turn {
                    active.resent = false;
                    if let Message::Text(text) = &frame {
                        match classify(text.as_bytes()) {
                            Event::Preamble
                                if active.preamble_bytes + text.len() < MAX_PREAMBLE_BYTES =>
                            {
                                active.preamble_bytes += text.len();
                                active.preamble.push(frame);
                                continue;
                            }
                            Event::Overload
                                if proxy
                                    .retry(&mut active.attempts, Transport::WebSocket)
                                    .await =>
                            {
                                active.preamble.clear();
                                active.preamble_bytes = 0;
                                let replay = Message::Text(active.create.clone());
                                if upstream.send(replay.clone()).await.is_ok() {
                                    active.resent = true;
                                    continue;
                                }
                                upstream = reconnect(proxy, request, &protocol, replay).await?;
                                continue;
                            }
                            _ => {}
                        }
                    }
                }

                if let Some(active) = turn.take() {
                    for pending in active.preamble {
                        client.feed(pending).await?;
                    }
                }
                client.send(frame).await?;
            }
            closed => {
                if let Some(active) = &mut turn
                    && active.resent
                {
                    if matches!(closed, Some(Ok(Message::Close(_)))) {
                        let _ = upstream.flush().await;
                    }
                    upstream = reconnect(
                        proxy,
                        request,
                        &protocol,
                        Message::Text(active.create.clone()),
                    )
                    .await?;
                    active.resent = false;
                    continue;
                }

                if let Some(active) = turn.take() {
                    for pending in active.preamble {
                        client.feed(pending).await?;
                    }
                }
                let close = match closed {
                    Some(Ok(Message::Close(close))) => {
                        let _ = upstream.flush().await;
                        close
                    }
                    _ => None,
                };
                client.send(Message::Close(close)).await?;
                return Ok(());
            }
        }
    }
}

async fn reconnect(
    proxy: &Proxy,
    request: &reqwest::Request,
    protocol: &Option<HeaderValue>,
    replay: Message,
) -> Result<Upstream> {
    let Ok((mut upstream, selected)) = connect(proxy, request).await? else {
        return Err("upstream rejected WebSocket reconnect".into());
    };
    if &selected != protocol {
        return Err("upstream changed WebSocket protocol on reconnect".into());
    }
    upstream.send(replay).await?;
    Ok(upstream)
}

fn config() -> WebSocketConfig {
    WebSocketConfig::default()
        .read_buffer_size(8 * 1024)
        .max_message_size(None)
        .max_frame_size(None)
}
