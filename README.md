# blockchainian/codex

Builds and installs OpenAI Codex with personal patches on macOS. The official source comes from the `official/` submodule. The standalone local overload-retry proxy is described in [proxy/README.md](proxy/README.md).

## Install

Requires macOS, Git, a Rust toolchain, and an Apple code-signing identity.

```sh
git clone --recurse-submodules https://github.com/blockchainian/codex.git
cd codex
```

In an existing clone, fetch the submodule with `git submodule update --init official`.

Then follow [Build](AGENTS.md#build) and [Install](AGENTS.md#install).
