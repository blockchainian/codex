"""Command-line interface for the overload retry reverse proxy."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from .server import ProxyConfig, run_server


def parse_args(argv: Sequence[str] | None = None) -> ProxyConfig:
    """Parse CLI arguments into a ProxyConfig."""
    parser = argparse.ArgumentParser(
        prog="overload-retry-proxy",
        description="Local reverse proxy that retries OpenAI/ChatGPT server_is_overloaded errors.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8787,
        help="Bind port; 0 picks an ephemeral port (default: 8787)",
    )
    parser.add_argument(
        "--upstream",
        default="https://chatgpt.com",
        help="Upstream base URL (default: https://chatgpt.com)",
    )
    parser.add_argument(
        "--retry-delay-ms",
        type=int,
        default=0,
        help="Delay in milliseconds before retrying overload errors (default: 0)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=0,
        help="Maximum retries per request/turn; 0 means unlimited (default: 0)",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="Logging verbosity (default: info)",
    )

    args = parser.parse_args(argv)
    return ProxyConfig(
        host=args.host,
        port=args.port,
        upstream=args.upstream,
        retry_delay_ms=max(0, args.retry_delay_ms),
        max_retries=max(0, args.max_retries),
        log_level=args.log_level,
    )


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entry point."""
    config = parse_args(argv)
    run_server(config)


if __name__ == "__main__":
    main()
