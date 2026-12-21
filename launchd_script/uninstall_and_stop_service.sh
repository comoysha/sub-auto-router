#!/bin/bash
set -euo pipefail
export TZ=Asia/Shanghai
label="${SUB_ROUTER_SERVICE_LABEL:-io.github.sub-auto-router}"
if [[ ! "$label" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "Invalid SUB_ROUTER_SERVICE_LABEL" >&2
    exit 1
fi
domain="gui/$(id -u)"
agents="${SUB_ROUTER_LAUNCH_AGENTS_DIR:-$HOME/Library/LaunchAgents}"
target="$agents/$label.plist"
skip_launchd="${SUB_ROUTER_SKIP_LAUNCHD:-0}"
if [[ ! -f "$target" ]]; then
    echo "No installed plist for $label"
    exit 1
fi
runner="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$target")"
script_root="$(cd "$(dirname "$0")/.." && pwd -L)"
repo="${SUB_ROUTER_SERVICE_ROOT:-$script_root}"
if [[ "$runner" != "$repo/scripts/run_router_foreground.sh" ]]; then
    echo "This service belongs to another checkout" >&2
    exit 1
fi
if [[ "$skip_launchd" != "1" ]] && launchctl print "$domain/$label" >/dev/null 2>&1; then
    launchctl bootout "$domain/$label"
fi
rm -f "$target"
