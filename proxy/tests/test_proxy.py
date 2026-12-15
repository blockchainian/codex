"""Black-box tests of the proxy against HTTP and WebSocket servers on loopback."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import socket
import unittest
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

PROXY_DIR = Path(__file__).resolve().parents[1]
PROXY_BIN = Path(os.environ.get(
    "PROXY_BIN", PROXY_DIR / "target/release/overload-retry-proxy",
)).resolve()
OVERLOAD_ERROR_CODE = "server_is_overloaded"
RESPONSES_PATH = "/backend-api/codex/responses"


def _sse_event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode("utf-8")


def _parse_sse_events(body: bytes) -> list[dict[str, Any]]:
    return [
        json.loads(line.removeprefix(b"data:"))
        for line in body.splitlines()
        if line.startswith(b"data:")
    ]


class _ProxyTestBase(unittest.IsolatedAsyncioTestCase):
    async def start_servers(
        self,
        upstream_app: web.Application,
        *,
        max_retries: int = 0,
    ) -> str:
        upstream = web.AppRunner(upstream_app, shutdown_timeout=1)
        await upstream.setup()
        self.addAsyncCleanup(upstream.cleanup)
        await web.TCPSite(upstream, "127.0.0.1", 0).start()
        upstream_port = upstream.addresses[0][1]

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            proxy_port = listener.getsockname()[1]

        process = await asyncio.create_subprocess_exec(
            str(PROXY_BIN),
            "--host", "127.0.0.1",
            "--port", str(proxy_port),
            "--upstream", f"http://127.0.0.1:{upstream_port}",
            "--max-retries", str(max_retries),
            "--log-level", "error",
            stdout=asyncio.subprocess.DEVNULL,
        )
        self.addAsyncCleanup(self.stop, process)
        self._client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5))
        self.addAsyncCleanup(self._client.close)
        proxy_url = f"http://127.0.0.1:{proxy_port}"

        async with asyncio.timeout(5):
            while True:
                if process.returncode is not None:
                    self.fail(f"Proxy exited with status {process.returncode}")
                try:
                    await self.read_health(proxy_url)
                    break
                except aiohttp.ClientConnectorError:
                    await asyncio.sleep(0.01)

        return proxy_url

    async def stop(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            process.kill()
            await process.wait()

    async def read_health(self, proxy_url: str) -> dict[str, Any]:
        async with self._client.get(f"{proxy_url}/_proxy/health") as response:
            response.raise_for_status()
            return await response.json()

    def connect(self, url: str):
        return self._client.ws_connect(
            url, timeout=aiohttp.ClientWSTimeout(ws_receive=5, ws_close=1),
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
        proxy_url = await self.start_servers(upstream)

        payload = b'{"model":"gpt-5","input":"hello"}'
        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", data=payload) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(
            [event["type"] for event in events],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual(received_bodies, [payload, payload, payload])
        stats = await self.read_health(proxy_url)
        self.assertEqual(stats["http_retries"], 2)
        self.assertEqual(stats["retries_total"], 2)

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
        proxy_url = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(attempt, 3)
        self.assertEqual(events[0], {"type": "response.created", "attempt": 3})
        self.assertEqual(
            [event["type"] for event in events],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual((await self.read_health(proxy_url))["http_retries"], 2)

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
        proxy_url = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "a"}) as resp1:
            self.assertEqual(resp1.status, 503)
            self.assertEqual(await resp1.json(), {"error": {"code": "service_unavailable"}})

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "b"}) as resp2:
            self.assertEqual(resp2.status, 429)
            self.assertEqual(await resp2.json(), {"error": {"code": "rate_limit_exceeded"}})

        self.assertEqual(calls, 2)
        self.assertEqual((await self.read_health(proxy_url))["http_retries"], 0)

    async def test_retry_limit_returns_last_overload(self) -> None:
        calls = 0

        async def handle_responses(request: web.Request) -> web.Response:
            nonlocal calls
            await request.read()
            calls += 1
            return web.json_response(
                {"error": {"code": OVERLOAD_ERROR_CODE}, "attempt": calls},
                status=503,
            )

        upstream = web.Application()
        upstream.router.add_post(RESPONSES_PATH, handle_responses)
        proxy_url = await self.start_servers(upstream, max_retries=1)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 503)
            self.assertEqual(
                await resp.json(), {"error": {"code": OVERLOAD_ERROR_CODE}, "attempt": 2},
            )

        self.assertEqual(calls, 2)
        self.assertEqual((await self.read_health(proxy_url))["http_retries"], 1)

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
        proxy_url = await self.start_servers(upstream)

        async with self._client.post(f"{proxy_url}{RESPONSES_PATH}", json={"input": "hi"}) as resp:
            self.assertEqual(resp.status, 200)
            events = _parse_sse_events(await resp.read())

        self.assertEqual(calls, 1)
        self.assertEqual((await self.read_health(proxy_url))["http_retries"], 0)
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
        proxy_url = await self.start_servers(upstream)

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
        proxy_url = await self.start_servers(upstream)

        async with self._client.get(f"{proxy_url}/backend-api/models?client=codex") as resp:
            self.assertEqual(resp.status, 503)
            body = await resp.json()

        self.assertEqual(calls, 1)
        self.assertEqual(body["query"], {"client": "codex"})
        self.assertEqual((await self.read_health(proxy_url))["http_retries"], 0)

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
        proxy_url = await self.start_servers(upstream)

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
            overload = {"error": {"code": OVERLOAD_ERROR_CODE}}
            if handshake_attempts == 1:
                return web.json_response(overload, status=503)
            if handshake_attempts == 2:
                body = gzip.compress(json.dumps(overload).encode())
                response = web.StreamResponse(status=503, headers={
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                })
                await response.prepare(request)
                await response.write(body[:12])
                await response.write_eof(body[12:])
                return response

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
        proxy_url = await self.start_servers(upstream)

        async with self.connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "hello"})
            received = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(handshake_attempts, 3)
        self.assertEqual(
            [frame["type"] for frame in received],
            ["response.created", "response.output_text.delta", "response.completed"],
        )
        self.assertEqual((await self.read_health(proxy_url))["ws_retries"], 2)

    async def test_protocol_headers_and_close_code(self) -> None:
        received_headers: dict[str, str] = {}

        async def handle_ws(request: web.Request) -> web.WebSocketResponse:
            received_headers.update(request.headers)
            ws = web.WebSocketResponse(protocols=("responses",))
            await ws.prepare(request)
            await ws.send_bytes(await ws.receive_bytes())
            await ws.close(code=1008)
            return ws

        upstream = web.Application()
        upstream.router.add_get(RESPONSES_PATH, handle_ws)
        proxy_url = await self.start_servers(upstream)

        async with self._client.ws_connect(
            f"{proxy_url}{RESPONSES_PATH}",
            protocols=("codex", "responses"),
            headers={"Authorization": "Bearer test-only", "Origin": "http://localhost"},
            autoclose=False,
            timeout=aiohttp.ClientWSTimeout(ws_receive=5, ws_close=1),
        ) as ws:
            self.assertEqual(ws.protocol, "responses")
            await ws.send_bytes(b"binary")
            self.assertEqual(await ws.receive_bytes(), b"binary")
            close = await ws.receive()
            self.assertEqual((close.type, close.data), (WSMsgType.CLOSE, 1008))

        self.assertEqual(received_headers["Authorization"], "Bearer test-only")
        self.assertEqual(received_headers["Origin"], "http://localhost")
        self.assertEqual((await self.read_health(proxy_url))["ws_retries"], 0)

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
        proxy_url = await self.start_servers(upstream)

        async with self.connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "retry-me"})
            received = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(connections, 2)
        self.assertEqual(turn_attempts, 4)
        self.assertEqual(received[0], {"type": "response.created", "attempt": 4})
        self.assertEqual(received[1]["delta"], "recovered")
        self.assertEqual(received[2]["type"], "response.completed")
        self.assertEqual((await self.read_health(proxy_url))["ws_retries"], 3)

    async def test_retry_window_resets_for_each_turn(self) -> None:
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
                    await ws.send_json({
                        "type": "error",
                        "error": {"code": OVERLOAD_ERROR_CODE},
                    })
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
        proxy_url = await self.start_servers(upstream, max_retries=1)

        async with self.connect(f"{proxy_url}{RESPONSES_PATH}") as ws:
            await ws.send_json({"type": "response.create", "input": "turn-1"})
            turn1_events = [await ws.receive_json() for _ in range(3)]

            await ws.send_json({"type": "response.create", "input": "turn-2"})
            turn2_events = [await ws.receive_json() for _ in range(3)]

        self.assertEqual(turn1_events[1]["delta"], "one")
        self.assertEqual(turn1_events[2]["error"]["code"], OVERLOAD_ERROR_CODE)
        self.assertEqual(turn2_events[1]["delta"], "two")
        self.assertEqual(seen_inputs, ["turn-1", "turn-2", "turn-2"])
        self.assertEqual((await self.read_health(proxy_url))["ws_retries"], 1)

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
        proxy_url = await self.start_servers(upstream)

        with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
            async with self.connect(f"{proxy_url}/handshake/responses"):
                pass
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(handshake_calls, 1)

        async with self.connect(f"{proxy_url}/frame/responses") as ws:
            await ws.send_json({"type": "response.create", "input": "hello"})
            frame = await ws.receive_json()

        self.assertEqual(frame["error"]["code"], "rate_limit_exceeded")
        self.assertEqual((await self.read_health(proxy_url))["ws_retries"], 0)


if __name__ == "__main__":
    unittest.main()
