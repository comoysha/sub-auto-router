#!/bin/bash
set -euo pipefail
export TZ=Asia/Shanghai
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

repo="$(cd "$(dirname "$0")/.." && pwd)"
label="${SUB_ROUTER_SERVICE_LABEL:-io.github.sub-auto-router}"
domain="gui/$(id -u)"
port="${SUB_ROUTER_PORT:-8787}"
agents="$HOME/Library/LaunchAgents"
target="$agents/$label.plist"
if [[ ! "$label" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "Invalid SUB_ROUTER_SERVICE_LABEL" >&2
    exit 1
fi
if [[ -e "$target" || -L "$target" ]] || launchctl print "$domain/$label" >/dev/null 2>&1; then
    echo "Service label already exists. Use status or uninstall the existing installation first." >&2
    exit 1
fi
if [[ ! "$port" =~ ^[1-9][0-9]{0,4}$ ]] || (( port > 65535 )); then
    echo "SUB_ROUTER_PORT must be between 1 and 65535" >&2
    exit 1
fi
if lsof -nP -iTCP:"$port" -sTCP:LISTEN; then
    echo "Port $port is occupied. Set SUB_ROUTER_PORT to an available port." >&2
    exit 1
fi
command -v uv >/dev/null
launchctl print "$domain" >/dev/null
umask 077
mkdir -p "$agents"
staged="$(mktemp "$agents/.$label.XXXXXXXX")"
trap 'rm -f "$staged"' EXIT
python3 - "$repo" "$label" "$port" "$staged" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

repo, label, port, output = sys.argv[1:]
repo = Path(repo)
env = os.environ
def absolute(var, default):
    return Path(env.get(var) or default).expanduser().resolve()

state_dir = absolute("SUB_ROUTER_STATE_DIR", "~/.local/state/sub-auto-router")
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
        path = absolute(key, "")
        if not path.is_file():
            sys.exit(f"{key} must point to an existing file")
        settings[key] = str(path)
with open(output, "wb") as handle:
    plistlib.dump(plist, handle)
PY
plutil -lint "$staged"
ln "$staged" "$target"
launchctl enable "$domain/$label"
if ! launchctl bootstrap "$domain" "$target"; then
    if ! launchctl print "$domain/$label" >/dev/null 2>&1; then
        rm -f "$target"
    fi
    exit 1
fi
exec_status="$repo/launchd_script/status_service.sh"
"$exec_status"
