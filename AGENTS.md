# AGENTS.md

This repository contains personal patches for OpenAI Codex, the workflow to build and install them, and an overload-retry proxy. See [README.md](README.md) for usage.

## Modules

| Module | What it does |
|---|---|
| [proxy](proxy/AGENTS.md) | Retries Codex requests that are overloaded before output starts. |
| patches/ | Ordered personal patches. |
| official/ | Official codex repo. Its committed pointer is the build baseline. |
| .worktrees/ | Holds the disposable `build` and `develop` worktrees. |

## Tools

The normal sequence is [Upgrade](#upgrade), [Build](#build), [Install](#install). Run commands from the repository root.

### Upgrade

Fetch the requested `rust-vX.Y.Z` tag in `official/` and check it out detached. Never use `git submodule update --remote`. Once the build passes, commit the new submodule pointer with any patch fixes.

### Build

Create a detached worktree of `official/` at `.worktrees/build` using the requested release tag. For a feature, use the committed `official/` revision from `git rev-parse HEAD:official`.

Apply the numbered patches in filename order with `git apply --index`. If a patch fails, [fix it](#fix-patches) and apply again from a clean baseline.

From `.worktrees/build/codex-rs`, build the release binaries:

```sh
cargo build --release --bin codex --bin codex-code-mode-host
```

If the build needs sandbox V8 artifacts, set `RUSTY_V8_ARCHIVE` and `RUSTY_V8_SRC_BINDING_PATH` to verified upstream artifacts that match the source.

### Install

- Sign `codex` and `codex-code-mode-host` with the existing Apple code-signing identity and verify their signatures.
- Install the binaries in `~/.local/share/codex-customized/bin`.
- Update their symlinks in `~/.local/bin`.
- Verify the installed version with `~/.local/bin/codex --version`.

### Fix patches

- Preserve the patch's intent and keep compatibility changes minimal.
- Amend the existing patch relative to its preceding patched baseline.
- Apply the whole stack again in filename order.

### Develop

Follow this workflow when a feature is requested.

1. In `.worktrees/develop`, use the current committed `official/` revision and commit the existing patches as the baseline.
2. Make the smallest change that implements the feature and export it relative to the patched baseline.
3. Test the feature and commit its patch to this repository.
4. Build the committed patch stack at the same revision and [install](#install) the result.

## Development

- Keep `official/` clean and develop only in `.worktrees/develop`.
- Do not put generated workspace version or lockfile changes into a feature patch.
- Never push personal development commits to the official remote.
- Keep this repository's own checks minimal.
