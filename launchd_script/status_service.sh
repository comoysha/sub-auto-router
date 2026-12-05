#!/bin/bash
set -euo pipefail
export TZ=Asia/Shanghai
label="${SUB_ROUTER_SERVICE_LABEL:-io.github.sub-auto-router}"
if [[ ! "$label" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "Invalid SUB_ROUTER_SERVICE_LABEL" >&2
    exit 1
fi
exec launchctl print "gui/$(id -u)/$label"
