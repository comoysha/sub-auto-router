#!/bin/bash
set -euo pipefail
export TZ=Asia/Shanghai
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

replace=0
for arg in "$@"; do
    case "$arg" in
        --replace|--reinstall)
            replace=1
            ;;
        -h|--help)
            cat <<'USAGE'
Usage: install_and_start_service.sh [--replace|--reinstall]

Install and start the sub-auto-router macOS LaunchAgent.
Preserves logical paths (such as .../current) so symlink upgrades take effect on restart.

Options:
  --replace, --reinstall  Atomically replace an existing LaunchAgent plist with the same label.
  -h, --help              Show this help message.
USAGE
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

script_root="$(cd "$(dirname "$0")/.." && pwd -L)"
repo="${SUB_ROUTER_SERVICE_ROOT:-$script_root}"
label="${SUB_ROUTER_SERVICE_LABEL:-io.github.sub-auto-router}"
domain="gui/$(id -u)"
port="${SUB_ROUTER_PORT:-8787}"
agents="${SUB_ROUTER_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
target="$agents/$label.plist"
skip_launchd="${SUB_ROUTER_SKIP_LAUNCHD:-0}"

if [[ ! "$label" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "Invalid SUB_ROUTER_SERVICE_LABEL" >&2
    exit 1
fi
if [[ ! "$port" =~ ^[1-9][0-9]{0,4}$ ]] || (( port > 65535 )); then
    echo "SUB_ROUTER_PORT must be between 1 and 65535" >&2
    exit 1
fi

exists=0
if [[ -e "$target" || -L "$target" ]]; then
    exists=1
fi
if [[ "$skip_launchd" != "1" ]] && launchctl print "$domain/$label" >/dev/null 2>&1; then
    exists=1
fi
if (( exists == 1 && replace == 0 )); then
    echo "Service label already exists. Use --replace, status, or uninstall the existing installation first." >&2
    exit 1
fi

if [[ ! -x "$repo/.venv/bin/sub-auto-router" ]]; then
    command -v uv >/dev/null
fi
if [[ "$skip_launchd" != "1" ]]; then
    launchctl print "$domain" >/dev/null
fi

if (( replace == 0 )) && [[ "$skip_launchd" != "1" ]]; then
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN; then
        echo "Port $port is occupied. Set SUB_ROUTER_PORT to an available port." >&2
        exit 1
    fi
fi

umask 077
mkdir -p "$agents"
staged="$(mktemp "$agents/.$label.XXXXXXXX")"
trap 'rm -f "$staged"' EXIT

python3 - "$repo" "$label" "$port" "$staged" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

repo_arg, label, port, output = sys.argv[1:]
# Preserve logical paths (e.g. ~/.local/share/sub-auto-router/current) without realpath/resolve.
repo = Path(os.path.abspath(os.path.expanduser(repo_arg)))
env = os.environ

def absolute_logical(var, default):
    raw = env.get(var) or default
    return Path(os.path.abspath(os.path.expanduser(raw)))

state_dir = absolute_logical("SUB_ROUTER_STATE_DIR", "~/.local/state/sub-auto-router")
logs = state_dir / "logs" / label
logs.mkdir(parents=True, exist_ok=True)
template = repo / "launchd" / "io.github.sub-auto-router.plist.template"
with template.open("rb") as handle:
    plist = plistlib.load(handle)
plist.update(
    Label=label,
    ProgramArguments=[str(repo / "scripts" / "run_router_foreground.sh")],
    WorkingDirectory=str(repo),
    StandardOutPath=str(logs / "stdout.log"),
    StandardErrorPath=str(logs / "stderr.log"),
)
settings = plist["EnvironmentVariables"]
settings.update(
    SUB_ROUTER_HOST=env.get("SUB_ROUTER_HOST") or "127.0.0.1",
    SUB_ROUTER_PORT=port,
    SUB_ROUTER_STATE_DIR=str(state_dir),
)
for key in ("SUB_ROUTER_CONFIG", "SUB_ROUTER_SERVICE_ENV_FILE"):
    if env.get(key):
        path = absolute_logical(key, "")
        if not path.is_file():
            sys.exit(f"{key} must point to an existing file")
        settings[key] = str(path)
with open(output, "wb") as handle:
    plistlib.dump(plist, handle)
PY

if command -v plutil >/dev/null 2>&1; then
    plutil -lint "$staged"
elif [[ "$skip_launchd" != "1" ]]; then
    echo "plutil is required to validate LaunchAgent plist" >&2
    exit 1
fi

if [[ "$skip_launchd" == "1" ]]; then
    if (( replace == 1 )); then
        mv -f "$staged" "$target"
    else
        ln "$staged" "$target"
    fi
    exit 0
fi

if (( replace == 1 )) && launchctl print "$domain/$label" >/dev/null 2>&1; then
    launchctl bootout "$domain/$label" || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if ! lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
            break
        fi
        sleep 0.5
    done
fi

if lsof -nP -iTCP:"$port" -sTCP:LISTEN; then
    echo "Port $port is occupied. Set SUB_ROUTER_PORT to an available port." >&2
    exit 1
fi

if (( replace == 1 )); then
    mv -f "$staged" "$target"
else
    ln "$staged" "$target"
fi

launchctl enable "$domain/$label"
if ! launchctl bootstrap "$domain" "$target"; then
    if (( replace == 0 )) && ! launchctl print "$domain/$label" >/dev/null 2>&1; then
        rm -f "$target"
    fi
    exit 1
fi
exec_status="$repo/launchd_script/status_service.sh"
"$exec_status"
