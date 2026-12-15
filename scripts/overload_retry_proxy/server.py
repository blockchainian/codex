"""Proxy server application, configuration, health endpoint, and stats."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from .http_proxy import handle_http_proxy, is_responses_path
from .ws_proxy import WsHandshakeClientResponse, handle_ws_proxy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProxyConfig:
    """Runtime configuration for the overload retry proxy."""

    upstream: str = "https://chatgpt.com"
    host: str = "127.0.0.1"
    port: int = 8787
    retry_delay_ms: int = 0
    max_retries: int = 0
    log_level: str = "info"


@dataclass
class ProxyStats:
    """In-memory request and retry counters."""

    requests_total: int = 0
    retries_total: int = 0
    http_retries: int = 0
    ws_retries: int = 0

    def record_request(self) -> None:
        self.requests_total += 1

    def record_http_retry(self) -> None:
        self.http_retries += 1
        self.retries_total += 1

    def record_ws_retry(self) -> None:
        self.ws_retries += 1
        self.retries_total += 1

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "ok",
            "requests_total": self.requests_total,
            "retries_total": self.retries_total,
            "http_retries": self.http_retries,
            "ws_retries": self.ws_retries,
        }


APP_CONFIG_KEY: web.AppKey[ProxyConfig] = web.AppKey("proxy_config", ProxyConfig)
APP_STATS_KEY: web.AppKey[ProxyStats] = web.AppKey("proxy_stats", ProxyStats)
APP_SESSION_KEY: web.AppKey[aiohttp.ClientSession] = web.AppKey(
    "proxy_session",
    aiohttp.ClientSession,
)


def _is_websocket_upgrade(request: web.Request) -> bool:
    return request.headers.get("Upgrade", "").lower() == "websocket"


async def _handle_health(request: web.Request) -> web.Response:
    stats = request.app[APP_STATS_KEY]
    return web.json_response(stats.to_dict())


async def _handle_proxy(request: web.Request) -> web.StreamResponse:
    config = request.app[APP_CONFIG_KEY]
    stats = request.app[APP_STATS_KEY]
    session = request.app[APP_SESSION_KEY]

    stats.record_request()

    if _is_websocket_upgrade(request) and is_responses_path(request.path):
        return await handle_ws_proxy(
            request,
            session,
            upstream=config.upstream,
            retry_delay_ms=config.retry_delay_ms,
            max_retries=config.max_retries,
            on_retry=stats.record_ws_retry,
        )

    return await handle_http_proxy(
        request,
        session,
        upstream=config.upstream,
        retry_delay_ms=config.retry_delay_ms,
        max_retries=config.max_retries,
        on_retry=stats.record_http_retry,
    )


async def _on_startup(app: web.Application) -> None:
    app[APP_SESSION_KEY] = aiohttp.ClientSession(
        response_class=WsHandshakeClientResponse,
        auto_decompress=True,
        timeout=aiohttp.ClientTimeout(total=None),
    )


async def _on_cleanup(app: web.Application) -> None:
    session = app.get(APP_SESSION_KEY)
    if session is not None and not session.closed:
        await session.close()


def create_app(
    config: ProxyConfig,
    *,
    stats: ProxyStats | None = None,
) -> web.Application:
    """Build the aiohttp web application for the overload retry proxy."""
    app = web.Application(client_max_size=0)
    app[APP_CONFIG_KEY] = config
    app[APP_STATS_KEY] = stats if stats is not None else ProxyStats()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)

    app.router.add_get("/_proxy/health", _handle_health)
    app.router.add_route("*", "/{tail:.*}", _handle_proxy)
    return app


def run_server(config: ProxyConfig) -> None:
    """Configure logging and run the reverse proxy server."""
    level = getattr(logging, config.log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    logger.info(
        "Starting overload-retry-proxy on %s:%d -> %s (retry_delay_ms=%d, max_retries=%d)",
        config.host,
        config.port,
        config.upstream,
        config.retry_delay_ms,
        config.max_retries,
    )
    web.run_app(create_app(config), host=config.host, port=config.port)
