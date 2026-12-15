use axum::{
    body::{Body, to_bytes},
    extract::Request,
    http::{Method, StatusCode, header},
    response::Response,
};
use futures_util::stream;

use crate::{
    event::is_overload,
    server::{Proxy, Result, Transport, strip_hop_headers},
    sse,
};

pub async fn forward(
    proxy: &Proxy,
    request: Request,
    url: String,
    responses: bool,
) -> Result<Response> {
    let (mut parts, body) = request.into_parts();
    strip_hop_headers(&mut parts.headers);
    parts.headers.remove(header::HOST);
    parts.headers.remove(header::ACCEPT_ENCODING);

    let can_replay = parts.method == Method::POST && responses;
    let upstream = proxy
        .client
        .request(parts.method, url)
        .headers(parts.headers);
    if !can_replay {
        let response = upstream
            .body(reqwest::Body::wrap_stream(body.into_data_stream()))
            .send()
            .await?;
        return Ok(stream_response(response, None));
    }

    let body = to_bytes(body, usize::MAX).await?;
    let upstream = upstream.body(body);
    let mut attempts = 0;
    loop {
        let mut response = upstream
            .try_clone()
            .expect("buffered request body")
            .send()
            .await?;

        if response.status() == StatusCode::SERVICE_UNAVAILABLE {
            let mut headers = response.headers().clone();
            let bytes = response.bytes().await?;
            if is_overload(&bytes) && proxy.retry(&mut attempts, Transport::Http).await {
                continue;
            }

            strip_hop_headers(&mut headers);
            let mut downstream = Response::new(Body::from(bytes));
            *downstream.status_mut() = StatusCode::SERVICE_UNAVAILABLE;
            *downstream.headers_mut() = headers;
            return Ok(downstream);
        }

        if response.status() == StatusCode::OK && is_sse(&response) {
            let (overloaded, prefix) = sse::inspect(&mut response).await?;
            if overloaded && proxy.retry(&mut attempts, Transport::Http).await {
                continue;
            }
            return Ok(stream_response(response, Some(prefix)));
        }

        return Ok(stream_response(response, None));
    }
}

fn is_sse(response: &reqwest::Response) -> bool {
    response
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| {
            let media = value.split_once(';').map_or(value, |(media, _)| media);
            media.trim().eq_ignore_ascii_case("text/event-stream")
        })
}

fn stream_response(response: reqwest::Response, prefix: Option<bytes::Bytes>) -> Response {
    use futures_util::StreamExt;

    let mut response: axum::http::Response<reqwest::Body> = response.into();
    strip_hop_headers(response.headers_mut());
    response.map(|body| match prefix {
        Some(prefix) if !prefix.is_empty() => {
            let rest = Body::new(body).into_data_stream();
            Body::from_stream(stream::once(async { Ok(prefix) }).chain(rest))
        }
        _ => Body::new(body),
    })
}
