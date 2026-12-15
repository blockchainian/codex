#!/usr/bin/env bash
set -Eeuo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(cd "$script_dir/.." && pwd -P)"
fail() { echo "FAILED: $*; inspect the build worktree" >&2; exit 1; }
trap 'status=$?; echo "FAILED: command exited with $status; inspect the build worktree" >&2; exit "$status"' ERR

[[ $# -eq 1 && -n "$1" ]] || fail "usage: finish-deploy.sh BUILD_WORKTREE"
worktree="$(cd "$1" && pwd -P)"
[[ "$worktree" == "$repo_root/.worktrees/build" ]] || fail "unexpected build worktree: $worktree"

cd "$repo_root/official"
official_common="$(git rev-parse --path-format=absolute --git-common-dir)"
cd "$repo_root"
commit="$(git rev-parse HEAD:official)"
cd "$worktree"
[[ "$(git rev-parse --path-format=absolute --git-common-dir)" == "$official_common" ]] || fail "build worktree does not belong to official"
[[ "$(git rev-parse HEAD)" == "$commit" ]] || fail "build worktree does not match the committed official pointer"
[[ -z "$(git ls-files --others --exclude-standard)" ]] || fail "untracked files preserved"

git restore --source=HEAD --staged --worktree -- .
[[ -z "$(git status --porcelain --untracked-files=all)" ]] || fail "worktree is still dirty"
echo "COMPLETE: publication finished and build source is clean"
