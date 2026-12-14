#!/usr/bin/env bash
# Immutable symlink release script with health-check verification, pruning, and auto-rollback.
set -euo pipefail

DEPLOY_DIR="${DEPLOY_DIR:-/home/agent-memory/daily-bench/current}"
TARGET_REF="${1:-origin/master}"
SERVICE_NAME="${SERVICE_NAME:-mem-eval-workbench.service}"
FEISHU_SERVICE_NAME="${FEISHU_SERVICE_NAME:-mem-eval-feishu-report.service}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8744/healthz}"
READY_URL="${READY_URL:-http://127.0.0.1:8744/readyz}"
PROBE_RETRIES="${PROBE_RETRIES:-15}"
KEEP_RELEASES="${KEEP_RELEASES:-2}"
BUNDLE_PATH="${BUNDLE_PATH:-}"
SHARED_VENV="${SHARED_VENV:-}"

if [[ ! -L "$DEPLOY_DIR" || ! -d "$DEPLOY_DIR" ]]; then
  echo "DEPLOY_DIR must be a current symlink to an existing release" >&2
  exit 2
fi
ROOT="$(cd "$(dirname "$DEPLOY_DIR")" && pwd -P)"
DEPLOY_DIR="$ROOT/$(basename "$DEPLOY_DIR")"
exec 9>"$ROOT/.release.lock"
flock -n 9 || { echo "Another release is in progress" >&2; exit 2; }
PREVIOUS="$(cd "$DEPLOY_DIR" && pwd -P)"
SOURCE="${SOURCE_REPO:-$PREVIOUS}"
if [[ -z "$BUNDLE_PATH" && -n "$(git -C "$SOURCE" status --porcelain)" ]]; then
  echo "Source tree is dirty, refusing release" >&2
  exit 2
fi

mkdir -p "$ROOT/releases"
chmod 755 "$ROOT/releases"
if [[ -n "$BUNDLE_PATH" ]]; then
  [[ -f "$BUNDLE_PATH" ]] || { echo "Missing bundle: $BUNDLE_PATH" >&2; exit 2; }
  STAGING="$(mktemp -d "$ROOT/releases/.staging.XXXXXXXX")"
  trap 'rm -rf "$STAGING"' EXIT
  git clone --no-local "$PREVIOUS" "$STAGING"
  git -C "$STAGING" fetch "$BUNDLE_PATH" "refs/remotes/origin/master:refs/remotes/origin/master"
  COMMIT="$(git -C "$STAGING" rev-parse --verify --end-of-options "${TARGET_REF}^{commit}")"
  RELEASE="$ROOT/releases/$COMMIT"
  if [[ -e "$RELEASE" ]]; then
    RELEASE="$ROOT/releases/${COMMIT}-$(date +%Y%m%d%H%M%S)"
  fi
  mv "$STAGING" "$RELEASE"
  trap - EXIT
  git -C "$RELEASE" checkout --detach "$COMMIT"
else
  git -C "$SOURCE" fetch --prune origin
  COMMIT="$(git -C "$SOURCE" rev-parse --verify --end-of-options "${TARGET_REF}^{commit}")"
  RELEASE="$(mktemp -d "$ROOT/releases/${COMMIT:0:12}.XXXXXXXX")"
  git -C "$SOURCE" worktree add --detach "$RELEASE" "$COMMIT"
fi
# Ensure DynamicUser services (e.g. mem-eval-feishu-report) can traverse and read the release.
chmod -R a+rX "$RELEASE"

if [[ -z "$SHARED_VENV" && -x "$ROOT/env/venv/bin/python" ]] && ! command -v uv >/dev/null 2>&1; then
  SHARED_VENV="$ROOT/env/venv"
fi

if [[ -n "$SHARED_VENV" ]]; then
  (
    cd "$RELEASE"
    PYTHONPATH="$RELEASE" "$SHARED_VENV/bin/python" -c \
      'import mem_eval_workbench.server, mem_eval_workbench.daily.runner'
    test -x "$SHARED_VENV/bin/mem-workbench"
  )
else
  (
    cd "$RELEASE"
    UV_PROJECT_ENVIRONMENT="$RELEASE/.venv" uv sync --frozen --no-dev --python 3.11
    .venv/bin/python -c 'import mem_eval_workbench.server'
    test -x .venv/bin/mem-workbench
  )
fi

activate() {
  local target="$1"
  ln -s "$target" "$ROOT/.current.$$"
  mv -Tf "$ROOT/.current.$$" "$DEPLOY_DIR"
}

verify_service() {
  local i
  for ((i = 1; i <= PROBE_RETRIES; i++)); do
    if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1 \
      && curl -fsS --max-time 3 "$READY_URL" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

verify_feishu() {
  if [[ -z "$FEISHU_SERVICE_NAME" ]] \
    || ! systemctl is-enabled "$FEISHU_SERVICE_NAME" >/dev/null 2>&1; then
    return 0
  fi
  systemctl reset-failed "$FEISHU_SERVICE_NAME" >/dev/null 2>&1 || true
  systemctl restart "$FEISHU_SERVICE_NAME" || return 1
  sleep 2
  systemctl is-active --quiet "$FEISHU_SERVICE_NAME"
}

prune_old_releases() {
  local keep="$KEEP_RELEASES"
  [[ "$keep" =~ ^[0-9]+$ && "$keep" -ge 2 ]] || keep=2
  local kept=0 rel
  while IFS= read -r rel; do
    [[ -n "$rel" && -d "$rel" ]] || continue
    if [[ "$rel" == "$RELEASE" || "$rel" == "$PREVIOUS" ]]; then
      kept=$((kept + 1))
      continue
    fi
    if (( kept < keep )); then
      kept=$((kept + 1))
      continue
    fi
    rm -rf "$rel"
  done < <(ls -1dt "$ROOT"/releases/* 2>/dev/null || true)
}

activate "$RELEASE"
if systemctl restart "$SERVICE_NAME" && verify_service && verify_feishu; then
  prune_old_releases
  echo "Verified $COMMIT. Retaining previous release at $PREVIOUS"
  exit 0
fi

echo "Restart or readiness failed, rolling back to $PREVIOUS" >&2
activate "$PREVIOUS"
if ! systemctl restart "$SERVICE_NAME" || ! verify_service; then
  echo "Rollback readiness failed. Check service logs." >&2
fi
verify_feishu || echo "Feishu service rollback check failed. Check service logs." >&2
exit 1
