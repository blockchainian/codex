# Codex 过载重试代理

代理转发 Codex 请求，在 Responses API 开始输出前收到 `server_is_overloaded` 时立即重试 HTTP、SSE 和 WebSocket 请求。

SSE 和 WebSocket 会暂存输出前的事件。暂存达到 8 MiB 后开始透传，只有尚未交付给客户端的请求可以重试。

## 前台运行

```sh
cargo run --locked --release --manifest-path proxy/Cargo.toml
```

默认监听 `127.0.0.1:20000`，转发到 `https://chatgpt.com`。可用 `--upstream` 指定上游，或用 `--max-retries` 限制重试次数。默认重试次数不限。

## macOS 常驻

在仓库根目录构建并安装二进制。

```sh
binary="$HOME/.local/share/codex-customized/codex-api-proxy/codex-api-proxy"
cargo build --locked --release --manifest-path proxy/Cargo.toml --target-dir proxy/target
mkdir -p "$(dirname "$binary")"
install -m 755 proxy/target/release/codex-api-proxy "$binary"
```

首次安装时复制 LaunchAgent 配置并填写绝对路径。更改二进制路径时，先用 `launchctl bootout "gui/$(id -u)/local.codex-api-proxy"` 卸载已加载的配置，再执行下面的步骤。

```sh
agent="$HOME/Library/LaunchAgents/local.codex-api-proxy.plist"
log="$HOME/.local/state/codex-customized/codex-api-proxy.log"
mkdir -p "$(dirname "$agent")" "$(dirname "$log")"
cp proxy/local.codex-api-proxy.plist "$agent"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:0 $binary" "$agent"
plutil -replace StandardErrorPath -string "$log" "$agent"
plutil -lint "$agent"
launchctl bootstrap "gui/$(id -u)" "$agent"
```

LaunchAgent 会在登录后启动代理，进程退出后自动重启。以后升级时重新构建并安装二进制，再运行 `launchctl kickstart -k "gui/$(id -u)/local.codex-api-proxy"`。

访问 `http://127.0.0.1:20000/_proxy/health` 查看运行状态和重试计数。日志在 `~/.local/state/codex-customized/codex-api-proxy.log`。

在 `~/.codex/config.toml` 顶层加入以下配置，再重启 Codex。

```toml
openai_base_url = "http://127.0.0.1:20000/backend-api/codex"
```

## 测试

```sh
cargo test --locked --manifest-path proxy/Cargo.toml
```
