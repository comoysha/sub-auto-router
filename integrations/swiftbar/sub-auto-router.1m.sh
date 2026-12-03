#!/usr/bin/env bash
# <bitbar.title>Sub Auto Router</bitbar.title>
# <bitbar.version>v0.1.0</bitbar.version>
# <bitbar.author>sub-auto-router</bitbar.author>
# <bitbar.desc>Display AI subscription CLI quota and routing status from local Sub Auto Router service.</bitbar.desc>
# <swiftbar.hideAbout>true</swiftbar.hideAbout>
# <swiftbar.hideRunInTerminal>true</swiftbar.hideRunInTerminal>
# <swiftbar.hideLastUpdated>false</swiftbar.hideLastUpdated>

set -u

BASE_URL="${SUB_ROUTER_URL:-http://127.0.0.1:8787}"
BASE_URL="${BASE_URL%/}"
STATUS_URL="${BASE_URL}/api/status"

render_offline() {
  echo "⚡ 离线 | color=#888888"
  echo "---"
  echo "Sub Auto Router 服务未启动 | color=#888888"
  echo "请运行: sub-auto-router serve | font=Menlo size=12"
  echo "---"
  echo "打开 Web 面板 | href=${BASE_URL}"
  echo "刷新 | refresh=true"
  exit 0
}

CURL_ARGS=(-fsS --max-time 3)
if [ -n "${SUB_ROUTER_TOKEN:-}" ]; then
  CURL_ARGS+=(-H "Authorization: Bearer ${SUB_ROUTER_TOKEN}")
fi

JSON_PAYLOAD="$(curl "${CURL_ARGS[@]}" "${STATUS_URL}" 2>/dev/null)" || render_offline

if [ -z "${JSON_PAYLOAD}" ]; then
  render_offline
fi

SUB_ROUTER_BASE_URL="${BASE_URL}" python3 -c '
import json
import os
import sys

base_url = os.environ.get("SUB_ROUTER_BASE_URL", "http://127.0.0.1:8787")

try:
    data = json.loads(sys.stdin.read())
except Exception:
    print("⚡ 离线 | color=#888888")
    print("---")
    print("状态解析失败 | color=#888888")
    print("---")
    print(f"打开 Web 面板 | href={base_url}")
    print("刷新 | refresh=true")
    sys.exit(0)

providers_raw = data.get("providers", data) if isinstance(data, dict) else data
providers = []
if isinstance(providers_raw, dict):
    for name, item in providers_raw.items():
        if isinstance(item, dict):
            entry = dict(item)
            entry.setdefault("provider", name)
            providers.append(entry)
elif isinstance(providers_raw, list):
    providers = [p for p in providers_raw if isinstance(p, dict)]

enabled = [p for p in providers if p.get("enabled", True)]
healthy_count = sum(
    1 for p in enabled
    if p.get("installed", True) and p.get("healthy", True) and not p.get("in_cooldown", False)
)
total_count = len(enabled)

min_pct = None
for p in enabled:
    if not p.get("installed", True) or not p.get("healthy", True):
        continue
    for w in p.get("windows") or []:
        if not isinstance(w, dict) or w.get("active", True) is False:
            continue
        rem = w.get("remaining_pct")
        if isinstance(rem, (int, float)):
            if min_pct is None or rem < min_pct:
                min_pct = float(rem)

if min_pct is not None:
    color = "#22c55e" if min_pct > 30 else ("#f59e0b" if min_pct > 15 else "#ef4444")
    print(f"⚡ {healthy_count}/{total_count} · {min_pct:.0f}% | color={color}")
else:
    color = "#22c55e" if healthy_count > 0 else "#ef4444"
    print(f"⚡ {healthy_count}/{total_count} | color={color}")

print("---")

if not providers:
    print("暂无供应商数据 | color=#888888")
else:
    for p in providers:
        name = p.get("provider") or p.get("name") or "unknown"
        is_enabled = p.get("enabled", True)
        is_installed = p.get("installed", True)
        is_healthy = p.get("healthy", True)
        cooldown_until = p.get("cooldown_until")
        in_cooldown = bool(p.get("in_cooldown") or cooldown_until)

        if not is_enabled:
            icon = "⚪"
            state_label = "已禁用"
        elif not is_installed:
            icon = "⚪"
            state_label = "未安装"
        elif not is_healthy:
            icon = "🔴"
            state_label = p.get("error") or "异常"
        elif in_cooldown:
            icon = "🟡"
            state_label = f"冷却中 ({cooldown_until})" if cooldown_until else "冷却中"
        else:
            icon = "🟢"
            state_label = "可用"

        print(f"{icon} {name} — {state_label}")

        windows = p.get("windows") or []
        for idx, w in enumerate(windows):
            if not isinstance(w, dict):
                continue
            w_name = w.get("name") or w.get("label") or f"window-{idx}"
            rem = w.get("remaining_pct")
            reset_at = w.get("reset_at") or w.get("resets_at") or ""
            if isinstance(rem, (int, float)):
                detail = f"-- {w_name}: 剩余 {rem:.0f}%"
            else:
                detail = f"-- {w_name}: 未知"
            if reset_at:
                detail += f" (重置 {reset_at})"
            print(f"{detail} | font=Menlo size=12")

print("---")
print(f"打开 Web 面板 | href={base_url}")
print("刷新 | refresh=true")
' <<< "${JSON_PAYLOAD}"
