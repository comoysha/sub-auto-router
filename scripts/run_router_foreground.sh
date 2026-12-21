#!/bin/bash
set -euo pipefail
export TZ=Asia/Shanghai
export PATH="$HOME/.local/bin:$HOME/.kimi-code/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd -L)"
cd "$ROOT_DIR"

if [[ -n "${SUB_ROUTER_SERVICE_ENV_FILE:-}" ]]; then
    readonly SUB_ROUTER_HOST SUB_ROUTER_PORT SUB_ROUTER_STATE_DIR
    set -a
    source "$SUB_ROUTER_SERVICE_ENV_FILE"
    set +a
fi

if [[ -x "$ROOT_DIR/.venv/bin/sub-auto-router" ]]; then
    exec "$ROOT_DIR/.venv/bin/sub-auto-router" serve
fi
exec uv run --locked sub-auto-router serve
