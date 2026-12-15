# Codex 过载重试代理

代理转发 Codex 请求，在 Responses API 开始输出前收到 `server_is_overloaded` 时立即重试 HTTP、SSE 和 WebSocket 请求。

SSE 和 WebSocket 会暂存输出前的事件。暂存达到 8 MiB 后开始透传，只有尚未交付给客户端的请求可以重试。

## 前台运行

```sh
cargo run --locked --release --manifest-path proxy/Cargo.toml -- --port 18787
```

默认监听 `127.0.0.1`，转发到 `https://chatgpt.com`。可用 `--upstream` 指定上游，或用 `--max-retries` 限制重试次数。默认重试次数不限。

## macOS 常驻

在仓库根目录运行 `./proxy/install.py`。脚本会构建并安装 Rust 二进制，重载 `local.codex-overload-retry-proxy`，然后检查健康端点。升级时运行同一命令。

在 `~/.codex/config.toml` 顶层加入以下配置，再重启 Codex。

```toml
openai_base_url = "http://127.0.0.1:18787/backend-api/codex"
```

访问 `http://127.0.0.1:18787/_proxy/health` 查看运行状态和重试计数。日志在 `~/.local/state/codex-customized/overload-retry-proxy.log`。

## 测试

在仓库根目录执行以下命令。集成测试需要 Python 和 aiohttp 3.10 或更高版本。

```sh
cargo test --locked --manifest-path proxy/Cargo.toml
cargo build --locked --release --manifest-path proxy/Cargo.toml
python3 -m unittest discover -s proxy/tests -v
```
