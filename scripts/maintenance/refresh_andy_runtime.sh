#!/usr/bin/env bash
set -euo pipefail

# Rebase Andy's small runtime patch queue onto current upstream/main.
# Usage: scripts/maintenance/refresh_andy_runtime.sh [--push] [--tests]

push=false
run_tests=false
for arg in "$@"; do
  case "$arg" in
    --push) push=true ;;
    --tests) run_tests=true ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done

repo=$(git rev-parse --show-toplevel)
cd "$repo"
branch=$(git branch --show-current)
if [[ "$branch" != "andy-runtime" ]]; then
  echo "refusing: expected branch andy-runtime, found ${branch:-detached HEAD}" >&2
  exit 2
fi
if [[ -n $(git status --porcelain) ]]; then
  echo "refusing: worktree is not clean" >&2
  exit 2
fi

git fetch upstream main --prune
old_head=$(git rev-parse HEAD)
upstream_head=$(git rev-parse upstream/main)
if git merge-base --is-ancestor "$upstream_head" HEAD; then
  echo "andy-runtime already contains upstream/main ($upstream_head)"
else
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  backup="backup/andy-runtime-before-refresh-$stamp"
  git branch "$backup" "$old_head"
  echo "backup: $backup -> $old_head"
  if ! git rebase upstream/main; then
    echo "rebase stopped on a conflict; resolve and continue, or run: git rebase --abort" >&2
    exit 1
  fi
fi

if $run_tests; then
  "$repo/scripts/run_tests.sh" \
    tests/gateway/test_line_plugin.py \
    tests/gateway/test_email_custom_notifications.py \
    tests/test_bitwarden_encrypted_cache_fail_closed.py \
    tests/gateway/test_mattermost_token_scope.py \
    tests/scripts/test_candidate_deploy_safety.py
fi

new_head=$(git rev-parse HEAD)
echo "andy-runtime refreshed: $old_head -> $new_head"
if $push; then
  git push --force-with-lease andy andy-runtime
  echo "pushed andy/andy-runtime"
else
  echo "not pushed; publish with: git push --force-with-lease andy andy-runtime"
fi
