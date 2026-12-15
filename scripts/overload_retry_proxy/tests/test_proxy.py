"""Unit and integration tests for the overload-retry reverse proxy."""

from __future__ import annotations

import gzip
import json
import sys
import unittest
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[2])
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from overload_retry_proxy import (  # noqa: E402
    OVERLOAD_ERROR_CODE,
    ProxyConfig,
    ProxyStats,
    create_app,
    is_event_overload,
    is_http_overload,
    parse_sse_block,
)

RESPONSES_PATH = "/backend-api/codex/responses"


def _sse_event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode("utf-8")


def _parse_sse_events(raw_body: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw_body.split(b"\n\n"):
        if not block.strip():
            continue
        has_data, parsed = parse_sse_block(block + b"\n\n")
        if has_data and parsed is not None:
            events.append(parsed)
    return events


class _ProxyTestBase(unittest.IsolatedAsyncioTestCase):
    """Starts a real upstream aiohttp server and a real proxy server on localhost."""

    async def start_servers(
        self,
        upstream_app: web.Application,
        *,
        max_retries: int = 0,
        retry_delay_ms: int = 0,
    ) -> tuple[str, ProxyStats]:
        self._runners: list[web.AppRunner] = []

        upstream_runner = web.AppRunner(upstream_app)
        await upstream_runner.setup()
        self._runners.append(upstream_runner)
        upstream_site = web.TCPSite(upstream_runner, "127.0.0.1", 0)
        await upstream_site.start()
        upstream_port = upstream_site._server.sockets[0].getsockname()[1]

        stats = ProxyStats()
        proxy_app = create_app(
            ProxyConfig(
                upstream=f"http://127.0.0.1:{upstream_port}",
                host="127.0.0.1",
                port=0,
                retry_delay_ms=retry_delay_ms,
                max_retries=max_retries,
                log_level="error",
            ),
            stats=stats,
        )
        proxy_runner = web.AppRunner(proxy_app)
        await proxy_runner.setup()
        self._runners.append(proxy_runner)
        proxy_site = web.TCPSite(proxy_runner, "127.0.0.1", 0)
        await proxy_site.start()
        proxy_port = proxy_site._server.sockets[0].getsockname()[1]

        self._client = aiohttp.ClientSession()
        return f"http://127.0.0.1:{proxy_port}", stats

    async def asyncTearDown(self) -> None:
        client = getattr(self, "_client", None)
        if client is not None and not client.closed:
            await client.close()

        for runner in reversed(getattr(self, "_runners", [])):
            await runner.cleanup()


class DetectOverloadTests(unittest.TestCase):
    """Unit tests for all four overload wire formats and negative cases."""

    def test_format_a_http_503_overload(self) -> None:
        body = json.dumps({
            "error": {"code": OVERLOAD_ERROR_CODE, "message": "Try again later"},
        }).encode("utf-8")
        self.assertTrue(is_http_overload(503, body))
        self.assertTrue(is_http_overload(503, body.decode("utf-8")))

    def test_format_b_sse_or_ws_error_event(self) -> None:
        event = {
            "type": "error",
            "error": {"code": OVERLOAD_ERROR_CODE, "message": "Overloaded"},
        }
        self.assertTrue(is_event_overload(event))
        self.assertTrue(is_event_overload(json.dumps(event)))
        self.assertTrue(is_event_overload(json.dumps(event).encode("utf-8")))

    def test_format_c_ws_status_503_error_event(self) -> None:
        with_status = {
            "type": "error",
            "status": 503,
            "error": {"code": OVERLOAD_ERROR_CODE},
        }
        with_status_code = {
            "type": "error",
            "status_code": 503,
            "error": {"code": OVERLOAD_ERROR_CODE},
        }
        self.assertTrue(is_event_overload(with_status))
        self.assertTrue(is_event_overload(with_status_code))

    def test_format_d_response_failed_event(self) -> None:
        event = {
            "type": "response.failed",
            "response": {
                "id": "resp_123",
                "error": {"code": OVERLOAD_ERROR_CODE, "message": "Busy"},
            },
        }
        self.assertTrue(is_event_overload(event))

    def test_negative_cases(self) -> None:
        overload_http = json.dumps({"error": {"code": OVERLOAD_ERROR_CODE}})
        self.assertFalse(is_http_overload(500, overload_http))
        self.assertFalse(is_http_overload(429, overload_http))
        self.assertFalse(is_http_overload(503, '{"error": {"code": "rate_limit_exceeded"}}'))
        self.assertFalse(is_http_overload(503, "not-json"))
        self.assertFalse(is_http_overload(503, None))

        self.assertFalse(
            is_event_overload({
                "type": "error",
                "status": 500,
                "error": {"code": OVERLOAD_ERROR_CODE},
            })
        )
        self.assertFalse(
            is_event_overload({
                "type": "error",
                "status_code": 429,
                "error": {"code": OVERLOAD_ERROR_CODE},
            })
        )
        self.assertFalse(
            is_event_overload({
                "type": "error",
                "error": {"code": "rate_limit_exceeded"},
            })
        )
        self.assertFalse(
            is_event_overload({
                "type": "response.failed",
                "response": {"error": {"code": "server_error"}},
            })
        )
        self.assertFalse(is_event_overload({"type": "response.failed", "response": "bad"}))
        self.assertFalse(is_event_overload({"type": "response.completed"}))
        self.assertFalse(is_event_overload("[1, 2, 3]"))
        self.assertFalse(is_event_overload(None))

    def test_parse_sse_block_variants(self) -> None:
        self.assertEqual(parse_sse_block(b": keepalive\n\n"), (False, None))
        self.assertEqual(parse_sse_block(b"data: [DONE]\n\n"), (True, None))
        self.assertEqual(
            parse_sse_block(b'data: {"type":"response.created"}\n\n'),
            (True, {"type": "response.created"}),
        )


class HttpProxyTests(_ProxyTestBase):
    """Integration tests for HTTP/SSE overload retries and passthrough behavior."""

    async def test_format_a_503_retries_until_200_sse(self) -> None:
        received_bodies: list[bytes] = []

        async def handle_responses(request: web.Request) -> web.StreamResponse:
            received_bodies.append(await request.read())
            if len(received_bodies) <= 2:
                return web.json_response(
                    {"error": {"code": OVERLOAD_ERROR_CODE, "message": "busy"}},
                    status=503,
                )

            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            await resp.write(_sse_event({"type": "response.created"}))
            await resp.write(_sse_event({"type": "response.output_text.delta", "delta": "hi"}))
            await resp.write(_sse_event({"type": "response.completed"}))
            await resp.write_eof()
            return resp

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, stats = await self.start_servers(upstream)

        payload = b'{"model":"gpt-5","input":"hello"}'
        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", data=payload) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(
            [event["type"] for event in events],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual(received_bodies, [payload, payload, payload])
        self.assertEqual(stats.http_retries, 2)
        self.assertEqual(stats.retries_total, 2)

    async def test_format_b_and_d_pre_output_sse_retries(self) -> None:
        attempt = 0

        async def handle_responses(request: web.Request) -> web.StreamResponse:
            nonlocal attempt
            attempt += 1
            await request.read()

            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)

            if attempt == 1:
                await resp.write(_sse_event({"type": "response.created", "attempt": 1}))
                await resp.write(_sse_event({"type": "response.in_progress", "attempt": 1}))
                await resp.write(
                    _sse_event({
                        "type": "error",
                        "error": {"code": OVERLOAD_ERROR_CODE},
                    })
                )
            elif attempt == 2:
                await resp.write(_sse_event({"type": "response.created", "attempt": 2}))
                await resp.write(
                    _sse_event({
                        "type": "response.failed",
                        "response": {"error": {"code": OVERLOAD_ERROR_CODE}},
                    })
                )
            else:
                await resp.write(_sse_event({"type": "response.created", "attempt": 3}))
                await resp.write(_sse_event({"type": "response.output_text.delta", "delta": "ok"}))
                await resp.write(_sse_event({"type": "response.completed"}))

            await resp.write_eof()
            return resp

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(attempt, 3)
        self.assertEqual(events[0], {"type": "response.created", "attempt": 3})
        self.assertEqual(
            [event["type"] for event in events],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual(stats.http_retries, 2)

    async def test_non_overload_passthrough(self) -> None:
        calls = 0

        async def handle_responses(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            await request.read()
            if calls == 1:
                return web.json_response(
                    {"error": {"code": "service_unavailable"}},
                    status=503,
                )
            return web.json_response(
                {"error": {"code": "rate_limit_exceeded"}},
                status=429,
            )

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "a"}) as resp1:
            self.assertEqual(resp1.status, 503)
            self.assertEqual(await resp1.json(), {"error": {"code": "service_unavailable"}})

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "b"}) as resp2:
            self.assertEqual(resp2.status, 429)
            self.assertEqual(await resp2.json(), {"error": {"code": "rate_limit_exceeded"}})

        self.assertEqual(calls, 2)
        self.assertEqual(stats.http_retries, 0)

    async def test_mid_stream_overload_passthrough(self) -> None:
        calls = 0

        async def handle_responses(request: web.Request) -> web.StreamResponse:
            nonlocal calls
            calls += 1
            await request.read()

            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            await resp.write(_sse_event({"type": "response.created"}))
            await resp.write(_sse_event({"type": "response.output_text.delta", "delta": "partial"}))
            await resp.write(
                _sse_event({
                    "type": "error",
                    "error": {"code": OVERLOAD_ERROR_CODE},
                })
            )
            await resp.write_eof()
            return resp

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(calls, 1)
        self.assertEqual(stats.http_retries, 0)
        self.assertEqual(
            [event["type"] for event in events],
            ["response.created", "response.output_text.delta", "error"],
        )

    async def test_compressed_request_strips_content_encoding_on_forward(self) -> None:
        captured_headers: dict[str, str] = {}
        captured_body = b""

        async def handle_responses(request: web.Request) -> web.Response:
            nonlocal captured_headers, captured_body
            captured_headers = {k.lower(): v for k, v in request.headers.items()}
            captured_body = await request.read()
            return web.json_response({"ok": True})

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, _ = await self.start_servers(upstream)

        raw_payload = b'{"model":"gpt-5","input":"compressed"}'
        compressed_payload = gzip.compress(raw_payload)

        async with self._client.post(
            f"{proxy_url}{RESPONSES_PATH}",
            data=compressed_payload,
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.json(), {"ok": True})

        self.assertNotIn("content-encoding", captured_headers)
        self.assertEqual(captured_body, raw_payload)

    async def test_non_responses_path_passthrough(self) -> None:
        calls = 0

        async def handle_models(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            return web.json_response(
                {"error": {"code": OVERLOAD_ERROR_CODE}, "query": dict(request.query)},
                status=503,
            )

        upstream = web.Application()
        upstream.router.add_get("/backend-api/models", handle_models)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.get(f"{proxy_url}/backend-api/models?client=codex") as resp:
            self.assertEqual(resp.status, 503)
            body = await resp.json()

        self.assertEqual(calls, 1)
        self.assertEqual(body["query"], {"client": "codex"})
        self.assertEqual(stats.http_retries, 0)

    async def test_health_endpoint_reports_stats(self) -> None:
        calls = 0

        async def handle_responses(request: web.Request) -> web.Response:
            nonlocal calls
            calls += 1
            await request.read()
            if calls == 1:
                return web.json_response(
                    {"error": {"code": OVERLOAD_ERROR_CODE}},
                    status=503,
                )
            return web.json_response({"ok": True})

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url, _ = await self.start_servers(upstream)

        async with self._client.get(f"{proxy_url}/_proxy/health") as initial_resp:
            self.assertEqual(initial_resp.status, 200)
            self.assertEqual(
                await initial_resp.json(),
                {
                    "status": "ok",
                    "requests_total": 0,
                    "retries_total": 0,
                    "http_retries": 0,
                    "ws_retries": 0,
                },
            )

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 200)

        async with self._client.get(f"{proxy_url}/_proxy/health") as after_resp:
            self.assertEqual(after_resp.status, 200)
            self.assertEqual(
                await after_resp.json(),
                {
                    "status": "ok",
                    "requests_total": 1,
                    "retries_total": 1,
                    "http_retries": 1,
                    "ws_retries": 0,
                },
            )


class WsProxyTests(_ProxyTestBase):
    """Integration tests for WebSocket handshake/frame retries and multi-turn behavior."""

    async def test_format_a_handshake_503_retries(self) -> None:
        handshake_attempts = 0

        async def handle_ws(request: web.Request) -> web.StreamResponse:
            nonlocal handshake_attempts
            handshake_attempts += 1
            if handshake_attempts <= 2:
                return web.json_response(
                    {"error": {"code": OVERLOAD_ERROR_CODE}},
                    status=503,
                )

            ws = web.WebSocketResponse()
            await ws.prepare(request)
            msg = await ws.receive_json()
            self.assertEqual(msg["type"], "response.create")
            await ws.send_json({"type": "response.created"})
            await ws.send_json({"type": "response.output_text.delta", "delta": "connected"})
            await ws.send_json({"type": "response.completed"})
            await ws.close()
            return ws

        upstream = web.Application()
        upstream.router.add_get(RESPONSES_PATH, handle_ws)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.ws_connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "hello"})
            received = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(handshake_attempts, 3)
        self.assertEqual(
            [frame["type"] for frame in received],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual(stats.ws_retries, 2)

    async def test_format_b_c_d_frame_retries_and_reconnect_after_close(self) -> None:
        connections = 0
        turn_attempts = 0

        async def handle_ws(request: web.Request) -> web.WebSocketResponse:
            nonlocal connections, turn_attempts
            connections += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                turn_attempts += 1
                if turn_attempts == 1:
                    await ws.send_json({"type": "response.created", "attempt": 1})
                    await ws.send_json({
                        "type": "error",
                        "error": {"code": OVERLOAD_ERROR_CODE},
                    })
                elif turn_attempts == 2:
                    await ws.send_json({
                        "type": "error",
                        "status": 503,
                        "error": {"code": OVERLOAD_ERROR_CODE},
                    })
                    await ws.close()
                    break
                elif turn_attempts == 3:
                    await ws.send_json({"type": "response.created", "attempt": 3})
                    await ws.send_json({"type": "response.in_progress", "attempt": 3})
                    await ws.send_json({
                        "type": "response.failed",
                        "response": {"error": {"code": OVERLOAD_ERROR_CODE}},
                    })
                else:
                    await ws.send_json({"type": "response.created", "attempt": 4})
                    await ws.send_json({"type": "response.output_text.delta", "delta": "recovered"})
                    await ws.send_json({"type": "response.completed"})
                    await ws.close()
                    break

            return ws

        upstream = web.Application()
        upstream.router.add_get(RESPONSES_PATH, handle_ws)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.ws_connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "retry-me"})
            received = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(connections, 2)
        self.assertEqual(turn_attempts, 4)
        self.assertEqual(received[0], {"type": "response.created", "attempt": 4})
        self.assertEqual(received[1]["delta"], "recovered")
        self.assertEqual(received[2]["type"], "response.completed")
        self.assertEqual(stats.ws_retries, 3)

    async def test_multi_turn_on_same_ws(self) -> None:
        seen_inputs: list[str] = []

        async def handle_ws(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            turn2_attempts = 0
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                payload = json.loads(msg.data)
                seen_inputs.append(payload["input"])

                if payload["input"] == "turn-1":
                    await ws.send_json({"type": "response.created", "turn": 1})
                    await ws.send_json({"type": "response.output_text.delta", "delta": "one"})
                    await ws.send_json({"type": "response.completed", "turn": 1})
                else:
                    turn2_attempts += 1
                    if turn2_attempts == 1:
                        await ws.send_json({
                            "type": "error",
                            "error": {"code": OVERLOAD_ERROR_CODE},
                        })
                    else:
                        await ws.send_json({"type": "response.created", "turn": 2})
                        await ws.send_json({"type": "response.output_text.delta", "delta": "two"})
                        await ws.send_json({"type": "response.completed", "turn": 2})
                        await ws.close()
                        break

            return ws

        upstream = web.Application()
        upstream.router.add_get(RESPONSES_PATH, handle_ws)
        proxy_url, stats = await self.start_servers(upstream)

        async with self._client.ws_connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "turn-1"})
            turn1_events = [await ws.receive_json() for _ in range(3)]

            await ws.send_json({"type": "response.create", "input": "turn-2"})
            turn2_events = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(turn1_events[1]["delta"], "one")
        self.assertEqual(turn2_events[1]["delta"], "two")
        self.assertEqual(seen_inputs, ["turn-1", "turn-2", "turn-2"])
        self.assertEqual(stats.ws_retries, 1)

    async def test_non_overload_passthrough(self) -> None:
        handshake_calls = 0

        async def handle_ws_handshake_error(request: web.Request) -> web.Response:
            nonlocal handshake_calls
            handshake_calls += 1
            return web.json_response(
                {"error": {"code": "service_unavailable"}},
                status=503,
            )

        async def handle_ws_frame_error(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json()
            await ws.send_json({
                "type": "error",
                "error": {"code": "rate_limit_exceeded"},
            })
            await ws.close()
            return ws

        upstream = web.Application()
        upstream.router.add_get("/handshake/responses", handle_ws_handshake_error)
        upstream.router.add_get("/frame/responses", handle_ws_frame_error)
        proxy_url, stats = await self.start_servers(upstream)

        with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
            async with self._client.ws_connect(f"{proxy_url}/handshake/responses"):
                pass
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(handshake_calls, 1)

        async with self._client.ws_connect(f"{proxy_url}/frame/responses") as ws:
            await ws.send_json({"type": "response.create", "input": "hello"})
            frame = await ws.receive_json()

        self.assertEqual(frame["error"]["code"], "rate_limit_exceeded")
        self.assertEqual(stats.ws_retries, 0)


if __name__ == "__main__":
    unittest.main()
