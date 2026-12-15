"""HTTP and SSE reverse proxy with immediate server_is_overloaded retry."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from aiohttp import web
from multidict import CIMultiDict, CIMultiDictProxy

from .detect import (
    extract_event_type,
    is_event_overload,
    is_http_overload,
    is_pre_output_event,
    parse_sse_block,
)

logger = logging.getLogger(__name__)

HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})

STRIPPED_REQUEST_HEADERS = HOP_BY_HOP_HEADERS | frozenset({
    "host",
    "content-encoding",
    "content-length",
    "accept-encoding",
})

STRIPPED_RESPONSE_HEADERS = HOP_BY_HOP_HEADERS | frozenset({
    "content-encoding",
    "content-length",
})


def is_responses_path(path: str) -> bool:
    """Return True if the request path targets a Responses API endpoint."""
    normalized = path.rstrip("/")
    return normalized == "/responses" or normalized.endswith("/responses")


def build_upstream_url(base_url: str, raw_path_qs: str, *, websocket: bool = False) -> str:
    """Combine configured upstream base URL with incoming request path and query."""
    parsed = urlsplit(base_url.rstrip("/"))
    scheme = parsed.scheme.lower()

    if websocket:
        if scheme == "https":
            scheme = "wss"
        elif scheme == "http":
            scheme = "ws"
    else:
        if scheme == "wss":
            scheme = "https"
        elif scheme == "ws":
            scheme = "http"

    if "?" in raw_path_qs:
        req_path, req_query = raw_path_qs.split("?", 1)
    else:
        req_path, req_query = raw_path_qs, ""

    base_path = parsed.path.rstrip("/")
    if not req_path.startswith("/"):
        req_path = "/" + req_path

    combined_path = f"{base_path}{req_path}" if base_path else req_path
    return urlunsplit((scheme, parsed.netloc, combined_path, req_query, ""))


def _connection_header_tokens(headers: CIMultiDictProxy[str]) -> set[str]:
    tokens: set[str] = set()
    for value in headers.getall("Connection", ()):
        for token in value.split(","):
            cleaned = token.strip().lower()
            if cleaned:
                tokens.add(cleaned)
    return tokens


def filter_request_headers(
    headers: CIMultiDictProxy[str],
    *,
    extra_strip: frozenset[str] = frozenset(),
) -> CIMultiDict[str]:
    """Copy incoming request headers while stripping hop-by-hop and excluded headers."""
    stripped = STRIPPED_REQUEST_HEADERS | _connection_header_tokens(headers) | extra_strip
    filtered: CIMultiDict[str] = CIMultiDict()

    for key, value in headers.items():
        if key.lower() not in stripped:
            filtered.add(key, value)

    return filtered


def filter_response_headers(headers: CIMultiDictProxy[str]) -> CIMultiDict[str]:
    """Copy upstream response headers while stripping hop-by-hop and encoding headers."""
    stripped = STRIPPED_RESPONSE_HEADERS | _connection_header_tokens(headers)
    filtered: CIMultiDict[str] = CIMultiDict()

    for key, value in headers.items():
        if key.lower() not in stripped:
            filtered.add(key, value)

    return filtered


def _can_retry(attempt: int, max_retries: int) -> bool:
    return max_retries == 0 or attempt < max_retries


def _pop_sse_block(buffer: bytearray) -> bytes | None:
    """Pop one complete SSE event block including its trailing blank line."""
    idx_lf = buffer.find(b"\n\n")
    idx_crlf = buffer.find(b"\r\n\r\n")

    if idx_lf == -1 and idx_crlf == -1:
        return None

    if idx_crlf != -1 and (idx_lf == -1 or idx_crlf < idx_lf):
        end = idx_crlf + 4
    else:
        end = idx_lf + 2

    block = bytes(buffer[:end])
    del buffer[:end]
    return block


async def _stream_upstream_response(
    request: web.Request,
    upstream_resp: aiohttp.ClientResponse,
    *,
    prefix_chunks: list[bytes] | None = None,
) -> web.StreamResponse:
    downstream = web.StreamResponse(
        status=upstream_resp.status,
        reason=upstream_resp.reason,
        headers=filter_response_headers(upstream_resp.headers),
    )
    await downstream.prepare(request)

    if prefix_chunks:
        for chunk in prefix_chunks:
            if chunk:
                await downstream.write(chunk)

    async for chunk in upstream_resp.content.iter_any():
        if chunk:
            await downstream.write(chunk)

    await downstream.write_eof()
    return downstream


async def _handle_passthrough(
    request: web.Request,
    session: aiohttp.ClientSession,
    upstream_url: str,
) -> web.StreamResponse:
    headers = filter_request_headers(request.headers)
    data = request.content if request.can_read_body else None

    async with session.request(
        request.method,
        upstream_url,
        headers=headers,
        data=data,
        allow_redirects=False,
    ) as upstream_resp:
        return await _stream_upstream_response(request, upstream_resp)


async def _handle_responses_post(
    request: web.Request,
    session: aiohttp.ClientSession,
    upstream_url: str,
    *,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> web.StreamResponse:
    headers = filter_request_headers(request.headers)
    body = await request.read()
    attempt = 0

    while True:
        upstream_resp = await session.request(
            request.method,
            upstream_url,
            headers=headers,
            data=body,
            allow_redirects=False,
        )

        try:
            if upstream_resp.status == 503:
                error_body = await upstream_resp.read()
                if is_http_overload(503, error_body) and _can_retry(attempt, max_retries):
                    upstream_resp.close()
                    attempt += 1
                    on_retry()
                    logger.info(
                        "HTTP 503 server_is_overloaded on %s; retrying (attempt %d)",
                        request.path,
                        attempt,
                    )
                    if retry_delay_ms > 0:
                        await asyncio.sleep(retry_delay_ms / 1000.0)
                    continue

                resp_headers = filter_response_headers(upstream_resp.headers)
                upstream_resp.close()
                return web.Response(status=503, headers=resp_headers, body=error_body)

            content_type = upstream_resp.headers.get("Content-Type", "").lower()
            if upstream_resp.status != 200 or "text/event-stream" not in content_type:
                downstream = await _stream_upstream_response(request, upstream_resp)
                upstream_resp.close()
                return downstream

            buffered_blocks: list[bytes] = []
            pending = bytearray()
            retry_needed = False
            commit_block: bytes | None = None

            while True:
                chunk = await upstream_resp.content.readany()
                if not chunk:
                    if pending:
                        final_block = bytes(pending)
                        pending.clear()
                        has_data, parsed = parse_sse_block(final_block)
                        if (
                            has_data
                            and is_event_overload(parsed)
                            and _can_retry(attempt, max_retries)
                        ):
                            retry_needed = True
                        else:
                            buffered_blocks.append(final_block)
                    break

                pending.extend(chunk)
                while (block := _pop_sse_block(pending)) is not None:
                    has_data, parsed = parse_sse_block(block)
                    if not has_data:
                        buffered_blocks.append(block)
                        continue

                    if is_event_overload(parsed) and _can_retry(attempt, max_retries):
                        retry_needed = True
                        break

                    event_type = extract_event_type(parsed)
                    if is_pre_output_event(event_type):
                        buffered_blocks.append(block)
                        continue

                    commit_block = block
                    break

                if retry_needed or commit_block is not None:
                    break

            if retry_needed:
                upstream_resp.close()
                attempt += 1
                on_retry()
                logger.info(
                    "SSE server_is_overloaded on %s; retrying (attempt %d)",
                    request.path,
                    attempt,
                )
                if retry_delay_ms > 0:
                    await asyncio.sleep(retry_delay_ms / 1000.0)
                continue

            prefix_chunks = list(buffered_blocks)
            if commit_block is not None:
                prefix_chunks.append(commit_block)
            if pending:
                prefix_chunks.append(bytes(pending))

            downstream = await _stream_upstream_response(
                request,
                upstream_resp,
                prefix_chunks=prefix_chunks,
            )
            upstream_resp.close()
            return downstream
        except BaseException:
            upstream_resp.close()
            raise


async def handle_http_proxy(
    request: web.Request,
    session: aiohttp.ClientSession,
    *,
    upstream: str,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> web.StreamResponse:
    """Proxy an HTTP/SSE request, retrying POST .../responses on server_is_overloaded."""
    upstream_url = build_upstream_url(upstream, request.raw_path, websocket=False)

    if request.method.upper() == "POST" and is_responses_path(request.path):
        return await _handle_responses_post(
            request,
            session,
            upstream_url,
            retry_delay_ms=retry_delay_ms,
            max_retries=max_retries,
            on_retry=on_retry,
        )

    return await _handle_passthrough(request, session, upstream_url)
