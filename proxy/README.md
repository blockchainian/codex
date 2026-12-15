# codex-api-proxy

A local proxy that retries Codex requests when the server returns `server_is_overloaded` before output starts.

## Install

You need macOS, Git, Rust, and Python 3.

```sh
git clone https://github.com/blockchainian/codex.git
cd codex
python3 proxy/install.py
```

The installer builds the proxy and starts it on `127.0.0.1:20000`. It runs at login and restarts on exit. To upgrade, rerun the installer after updating the checkout.

## Connect Codex

Set `openai_base_url` at the top level of `~/.codex/config.toml`, above any table, and restart Codex.

```toml
openai_base_url = "http://127.0.0.1:20000/backend-api/codex"
```

Check the proxy's status and retry counts:

```sh
curl http://127.0.0.1:20000/_proxy/health
```

Logs are in `~/.local/state/codex-customized/codex-api-proxy.log`.

## Options

| Flag | What it changes | Default |
|---|---|---|
| `--host` | Listen address | `127.0.0.1` |
| `--port` | Listen port | `20000` |
| `--upstream` | Forward requests to this URL | `https://chatgpt.com` |
| `--retry-delay-ms` | Wait between retries in milliseconds | `0` |
| `--max-retries` | Maximum retries per request or turn | `0` for unlimited |
| `--log-level` | Log verbosity | `info` |
