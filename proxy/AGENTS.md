# AGENTS.md

This directory contains `codex-api-proxy`, which retries Codex requests that receive `server_is_overloaded` before the Responses API starts output. See [README.md](README.md) for usage.

## Modules

| Module | What it does |
|---|---|
| `src/main.rs` | Parses command-line flags and starts listening. |
| `src/server.rs` | Routes requests, counts retries and serves the health check. |
| `src/http_proxy.rs` | Forwards HTTP requests and retries overloaded POSTs. |
| `src/sse.rs` | Inspects the SSE preamble for overload errors. |
| `src/websocket.rs` | Relays WebSockets and replays overloaded turns. |
| `src/event.rs` | Classifies Responses events as create, preamble or overload. |
| `tests/proxy.rs` | Declares the `http`, `websocket` and `support` test modules. |
| `tests/support.rs` | Starts the proxy binary as a subprocess for tests. |
| `install.py` | Builds the proxy and installs its LaunchAgent on macOS. |
| [LaunchAgent template](launch-agents/local.codex-api-proxy.plist) | Provides the proxy's macOS service configuration. |

## Checks

| Check | Command(s) |
|---|---|
| test | `cargo test --locked --manifest-path proxy/Cargo.toml` from the repository root<br>`cargo test --locked --manifest-path proxy/Cargo.toml --test proxy` runs the integration tests<br>`cargo test --locked --manifest-path proxy/Cargo.toml --test proxy <test-name>` runs one test |
| build | `cargo build --locked --release --manifest-path proxy/Cargo.toml --target-dir proxy/target` from the repository root |

## Tools

### Install

See [README.md](README.md#install) for the proxy installer.

## Development

- The root [Build](../AGENTS.md#build) and [Install](../AGENTS.md#install) steps do not build, test or install this proxy; run the checks above separately after a change.
