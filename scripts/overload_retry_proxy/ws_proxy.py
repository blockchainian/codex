"""WebSocket reverse proxy with immediate server_is_overloaded retry."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web
from multidict import CIMultiDict, CIMultiDictProxy

from .detect import (
    extract_event_type,
    is_event_overload,
    is_http_overload,
    is_pre_output_event,
    is_terminal_event,
    parse_json_object,
)
from .http_proxy import (
    build_upstream_url,
    filter_request_headers,
    filter_response_headers,
)

logger = logging.getLogger(__name__)

WS_HANDSHAKE_STRIP_HEADERS = frozenset({
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
})


class WsHandshakeFailure(Exception):
    """Raised when an upstream WebSocket handshake returns a non-101 HTTP response."""

    def __init__(self, status: int, headers: CIMultiDictProxy[str], body: bytes) -> None:
        super().__init__(f"WebSocket handshake failed with HTTP {status}")
        self.status = status
        self.headers = headers
        self.body = body


class WsHandshakeClientResponse(aiohttp.ClientResponse):
    """ClientResponse subclass that preserves the error body on failed WS handshakes."""

    async def start(self, connection: Any) -> aiohttp.ClientResponse:
        resp = await super().start(connection)
        if (
            self.status != 101
            and self.request_info.headers.get("Upgrade", "").lower() == "websocket"
        ):
            body = await self.read()
            raise WsHandshakeFailure(self.status, self.headers, body)
        return resp


@dataclass
class TurnState:
    """Tracks the current Responses API turn on a persistent WebSocket."""

    last_create_frame: str | None = None
    buffered_frames: list[str] = field(default_factory=list)
    output_forwarded: bool = False
    in_turn: bool = False
    retries_used: int = 0
    pending_retry_resend: bool = False

    def start_turn(self, create_frame: str) -> None:
        self.last_create_frame = create_frame
        self.buffered_frames.clear()
        self.output_forwarded = False
        self.in_turn = True
        self.retries_used = 0
        self.pending_retry_resend = False

    def reset_turn(self) -> None:
        self.buffered_frames.clear()
        self.output_forwarded = False
        self.in_turn = False
        self.pending_retry_resend = False


class _UpstreamHolder:
    """Synchronizes access to the active upstream WebSocket across reconnects."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.lock = asyncio.Lock()


def _can_retry(attempt: int, max_retries: int) -> bool:
    return max_retries == 0 or attempt < max_retries


def _parse_client_protocols(headers: CIMultiDictProxy[str]) -> tuple[str, ...]:
    raw = headers.get("Sec-WebSocket-Protocol", "")
    if not raw:
        return ()

    return tuple(proto.strip() for proto in raw.split(",") if proto.strip())


async def _connect_upstream_ws(
    session: aiohttp.ClientSession,
    upstream_url: str,
    headers: CIMultiDict[str],
    protocols: tuple[str, ...],
    *,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> aiohttp.ClientWebSocketResponse:
    attempt = 0

    while True:
        try:
            return await session.ws_connect(
                upstream_url,
                headers=headers,
                protocols=protocols,
                max_msg_size=0,
            )
        except WsHandshakeFailure as exc:
            if is_http_overload(exc.status, exc.body) and _can_retry(attempt, max_retries):
                attempt += 1
                on_retry()
                logger.info(
                    "WS handshake 503 server_is_overloaded on %s; retrying (attempt %d)",
                    upstream_url,
                    attempt,
                )
                if retry_delay_ms > 0:
                    await asyncio.sleep(retry_delay_ms / 1000.0)
                continue
            raise


async def _flush_buffered(
    client_ws: web.WebSocketResponse,
    state: TurnState,
) -> None:
    if not state.buffered_frames:
        return

    for frame in state.buffered_frames:
        await client_ws.send_str(frame)
    state.buffered_frames.clear()


async def _reconnect_and_resend(
    holder: _UpstreamHolder,
    session: aiohttp.ClientSession,
    upstream_url: str,
    headers: CIMultiDict[str],
    protocols: tuple[str, ...],
    create_frame: str,
    *,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> None:
    async with holder.lock:
        old_ws = holder.ws
        if not old_ws.closed:
            await old_ws.close()

        new_ws = await _connect_upstream_ws(
            session,
            upstream_url,
            headers,
            protocols,
            retry_delay_ms=retry_delay_ms,
            max_retries=max_retries,
            on_retry=on_retry,
        )
        holder.ws = new_ws
        await new_ws.send_str(create_frame)


async def _relay_client_to_upstream(
    client_ws: web.WebSocketResponse,
    holder: _UpstreamHolder,
    state: TurnState,
) -> None:
    async for msg in client_ws:
        if msg.type == WSMsgType.TEXT:
            parsed = parse_json_object(msg.data)
            if extract_event_type(parsed) == "response.create":
                state.start_turn(msg.data)

            async with holder.lock:
                if holder.ws.closed:
                    break
                await holder.ws.send_str(msg.data)
        elif msg.type == WSMsgType.BINARY:
            async with holder.lock:
                if holder.ws.closed:
                    break
                await holder.ws.send_bytes(msg.data)
        elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
            break


async def _relay_upstream_to_client(
    client_ws: web.WebSocketResponse,
    holder: _UpstreamHolder,
    state: TurnState,
    session: aiohttp.ClientSession,
    upstream_url: str,
    headers: CIMultiDict[str],
    protocols: tuple[str, ...],
    *,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> None:
    while not client_ws.closed:
        current_ws = holder.ws
        msg = await current_ws.receive()

        if msg.type == WSMsgType.TEXT:
            state.pending_retry_resend = False
            parsed = parse_json_object(msg.data)
            event_type = extract_event_type(parsed)

            if state.in_turn and not state.output_forwarded:
                if (
                    is_event_overload(parsed)
                    and state.last_create_frame is not None
                    and _can_retry(state.retries_used, max_retries)
                ):
                    state.buffered_frames.clear()
                    state.retries_used += 1
                    on_retry()
                    logger.info(
                        "WS event server_is_overloaded on %s; retrying turn (attempt %d)",
                        upstream_url,
                        state.retries_used,
                    )
                    if retry_delay_ms > 0:
                        await asyncio.sleep(retry_delay_ms / 1000.0)

                    resent_on_same_socket = False
                    async with holder.lock:
                        if not holder.ws.closed:
                            try:
                                await holder.ws.send_str(state.last_create_frame)
                                resent_on_same_socket = True
                            except (ConnectionError, RuntimeError):
                                resent_on_same_socket = False

                    if resent_on_same_socket:
                        state.pending_retry_resend = True
                    else:
                        await _reconnect_and_resend(
                            holder,
                            session,
                            upstream_url,
                            headers,
                            protocols,
                            state.last_create_frame,
                            retry_delay_ms=retry_delay_ms,
                            max_retries=max_retries,
                            on_retry=on_retry,
                        )
                        state.pending_retry_resend = False
                    continue

                if is_pre_output_event(event_type):
                    state.buffered_frames.append(msg.data)
                    continue

                await _flush_buffered(client_ws, state)
                await client_ws.send_str(msg.data)
                state.output_forwarded = True

                if is_terminal_event(event_type):
                    state.reset_turn()
                continue

            await client_ws.send_str(msg.data)
            if is_terminal_event(event_type):
                state.reset_turn()
        elif msg.type == WSMsgType.BINARY:
            state.pending_retry_resend = False
            if state.in_turn and not state.output_forwarded:
                await _flush_buffered(client_ws, state)
                state.output_forwarded = True
            await client_ws.send_bytes(msg.data)
        elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
            if state.pending_retry_resend and state.last_create_frame is not None:
                logger.info(
                    "Upstream WS closed after overload retry on %s; reconnecting",
                    upstream_url,
                )
                await _reconnect_and_resend(
                    holder,
                    session,
                    upstream_url,
                    headers,
                    protocols,
                    state.last_create_frame,
                    retry_delay_ms=retry_delay_ms,
                    max_retries=max_retries,
                    on_retry=on_retry,
                )
                state.pending_retry_resend = False
                continue

            await _flush_buffered(client_ws, state)
            if not client_ws.closed:
                close_code = current_ws.close_code or 1000
                await client_ws.close(code=close_code)
            break


async def handle_ws_proxy(
    request: web.Request,
    session: aiohttp.ClientSession,
    *,
    upstream: str,
    retry_delay_ms: int,
    max_retries: int,
    on_retry: Callable[[], None],
) -> web.StreamResponse:
    """Proxy a WebSocket connection on .../responses with overload retry."""
    upstream_url = build_upstream_url(upstream, request.raw_path, websocket=True)
    headers = filter_request_headers(
        request.headers,
        extra_strip=WS_HANDSHAKE_STRIP_HEADERS,
    )
    client_protocols = _parse_client_protocols(request.headers)

    try:
        upstream_ws = await _connect_upstream_ws(
            session,
            upstream_url,
            headers,
            client_protocols,
            retry_delay_ms=retry_delay_ms,
            max_retries=max_retries,
            on_retry=on_retry,
        )
    except WsHandshakeFailure as exc:
        return web.Response(
            status=exc.status,
            headers=filter_response_headers(exc.headers),
            body=exc.body,
        )
    except aiohttp.WSServerHandshakeError as exc:
        return web.Response(
            status=exc.status,
            text=exc.message or "WebSocket handshake failed",
        )

    accepted_protocols = (upstream_ws.protocol,) if upstream_ws.protocol else ()
    client_ws = web.WebSocketResponse(
        protocols=accepted_protocols,
        max_msg_size=0,
    )
    await client_ws.prepare(request)

    holder = _UpstreamHolder(upstream_ws)
    state = TurnState()

    client_task = asyncio.create_task(
        _relay_client_to_upstream(client_ws, holder, state)
    )
    upstream_task = asyncio.create_task(
        _relay_upstream_to_client(
            client_ws,
            holder,
            state,
            session,
            upstream_url,
            headers,
            client_protocols,
            retry_delay_ms=retry_delay_ms,
            max_retries=max_retries,
            on_retry=on_retry,
        )
    )

    try:
        done, pending = await asyncio.wait(
            {client_task, upstream_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

        for task in done:
            exc = task.exception()
            if exc is not None and not isinstance(exc, (asyncio.CancelledError, ConnectionError)):
                logger.warning("WebSocket relay ended with error: %s", exc)
    finally:
        if not holder.ws.closed:
            await holder.ws.close()
        if not client_ws.closed:
            await client_ws.close()

    return client_ws
