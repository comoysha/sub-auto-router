"""额度预警、巡检异常与故障切换通知逻辑。"""

from __future__ import annotations

import json
import os
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .feishu import WEBHOOK_ENV, Poster, notify_card

DEFAULT_WARN_REMAINING_PCT = 15.0
DEFAULT_DEDUP_SECONDS = 3600
ALERT_STATE_FILENAME = "alert_state.json"


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """兼容 dict 与对象属性读取。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _now_timestamp(now: Optional[float | int | datetime]) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        return now.timestamp()
    return float(now)


def _extract_alert_settings(config: Any) -> Dict[str, Any]:
    alerts_cfg = _get(config, "alerts")
    return {
        "enabled": bool(_get(alerts_cfg, "enabled", True)),
        "warn_remaining_pct": float(
            _get(alerts_cfg, "warn_remaining_pct", DEFAULT_WARN_REMAINING_PCT)
        ),
        "dedup_seconds": float(
            _get(alerts_cfg, "dedup_seconds", DEFAULT_DEDUP_SECONDS)
        ),
        "webhook_url": _get(alerts_cfg, "webhook_url")
        or _get(alerts_cfg, "feishu_webhook_url")
        or _get(config, "feishu_webhook_url"),
        "webhook_env": _get(alerts_cfg, "webhook_env")
        or _get(alerts_cfg, "feishu_webhook_env")
        or WEBHOOK_ENV,
    }


def _resolve_alert_state_path(state_store: Any) -> Optional[Path]:
    if state_store is None:
        return None
    if isinstance(state_store, (str, Path)):
        return Path(state_store) / ALERT_STATE_FILENAME
    for attr in ("state_dir", "base_dir", "dir", "root", "path"):
        val = _get(state_store, attr)
        if val:
            p = Path(val)
            return p / ALERT_STATE_FILENAME if p.suffix != ".json" else p.parent / ALERT_STATE_FILENAME
    return None


def _load_alert_state(path: Optional[Path]) -> Dict[str, float]:
    if path is None or not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            result: Dict[str, float] = {}
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, (int, float)):
                    result[k] = float(v)
            return result
    except (OSError, ValueError):
        pass
    return {}


def _save_alert_state(path: Optional[Path], state: Dict[str, float]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


def _iter_statuses(statuses: Any) -> Iterable[Tuple[str, Any]]:
    if isinstance(statuses, dict):
        for key, item in statuses.items():
            provider = str(_get(item, "provider") or _get(item, "name") or key)
            yield provider, item
    else:
        for item in statuses or []:
            provider = str(_get(item, "provider") or _get(item, "name") or "unknown")
            yield provider, item


def _provider_enabled(provider: str, status: Any, config: Any) -> bool:
    status_enabled = _get(status, "enabled")
    if status_enabled is not None:
        return bool(status_enabled)
    providers_cfg = _get(config, "providers")
    if isinstance(providers_cfg, dict) and provider in providers_cfg:
        cfg_enabled = _get(providers_cfg[provider], "enabled")
        if cfg_enabled is not None:
            return bool(cfg_enabled)
    return True


def evaluate_alerts(
    statuses: Any,
    config: Any,
    state_store: Any,
    *,
    now: Optional[float | int | datetime] = None,
    notify: bool = True,
    poster: Optional[Poster] = None,
) -> List[Dict[str, Any]]:
    """评估供应商状态并按去重窗口触发告警。

    触发条件：
    1. 额度预警：已启用供应商的激活窗口 remaining_pct <= config.alerts.warn_remaining_pct
    2. 巡检异常：已启用且已安装的供应商 healthy=False
    """
    settings = _extract_alert_settings(config)
    if not settings["enabled"]:
        return []

    warn_pct = settings["warn_remaining_pct"]

    candidates: List[Dict[str, Any]] = []

    for provider, status in _iter_statuses(statuses):
        if not _provider_enabled(provider, status, config):
            continue

        installed = _get(status, "installed", True)
        healthy = _get(status, "healthy", True)

        if installed and healthy is False:
            reason = _get(status, "error") or _get(status, "message") or "探测失败"
            candidates.append(
                {
                    "key": f"unhealthy:{provider}",
                    "type": "unhealthy",
                    "provider": provider,
                    "level": "error",
                    "title": f"巡检异常：{provider}",
                    "message": f"**供应商**：{provider}\n**状态**：探测失败\n**原因**：{reason}",
                    "reason": str(reason),
                }
            )

        windows = _get(status, "windows") or []
        for idx, win in enumerate(windows):
            if _get(win, "active", True) is False:
                continue
            rem = _get(win, "remaining_pct")
            if rem is None:
                continue
            try:
                rem_val = float(rem)
            except (TypeError, ValueError):
                continue

            if rem_val <= warn_pct:
                win_name = str(
                    _get(win, "name") or _get(win, "label") or _get(win, "id") or f"window-{idx}"
                )
                reset_at = _get(win, "reset_at") or _get(win, "resets_at") or ""
                level = "error" if rem_val <= 5.0 else "warning"
                lines = [
                    f"**供应商**：{provider}",
                    f"**窗口**：{win_name}",
                    f"**剩余额度**：{rem_val:.1f}%（阈值 ≤ {warn_pct:.1f}%）",
                ]
                if reset_at:
                    lines.append(f"**重置时间**：{reset_at}")
                candidates.append(
                    {
                        "key": f"low_quota:{provider}:{win_name}",
                        "type": "low_quota",
                        "provider": provider,
                        "window": win_name,
                        "remaining_pct": rem_val,
                        "level": level,
                        "title": f"额度预警：{provider} ({win_name})",
                        "message": "\n".join(lines),
                    }
                )

    return _dispatch_alerts(candidates, settings, state_store, now, notify, poster)


def _dispatch_alerts(candidates, settings, state_store, now, notify, poster):
    if not candidates:
        return []
    lock = getattr(state_store, "locked", None)
    with lock("alerts") if lock else nullcontext():
        return _dispatch_locked(candidates, settings, state_store, now, notify, poster)


def _dispatch_locked(candidates, settings, state_store, now, notify, poster):
    now_ts = _now_timestamp(now)
    dedup_seconds = settings["dedup_seconds"]
    state_path = _resolve_alert_state_path(state_store)
    alert_state = _load_alert_state(state_path)
    state_changed = False
    triggered: List[Dict[str, Any]] = []
    for alert in candidates:
        key = alert["key"]
        last_sent = alert_state.get(key)
        if last_sent is not None and (now_ts - last_sent) < dedup_seconds:
            continue

        notified = False
        if notify:
            notified = notify_card(
                title=alert["title"],
                markdown=alert["message"],
                level=alert["level"],
                note=f"去重窗口：{int(dedup_seconds)}s",
                webhook_url=settings["webhook_url"],
                webhook_env=settings["webhook_env"],
                poster=poster,
            )
            if notified:
                alert_state[key] = now_ts
                state_changed = True

        alert["notified"] = notified
        triggered.append(alert)

    if state_changed:
        _save_alert_state(state_path, alert_state)

    return triggered


def notify_runtime_failure(profile, provider, outcome, config, state_store):
    """Send deduplicated subscription execution alerts through the existing Feishu channel."""
    titles = {
        "rate_limit": "运行限流",
        "quota_exhausted": "额度耗尽",
        "auth_expired": "登录失效",
    }
    if not config.alerts.feishu_enabled or outcome not in titles:
        return False
    title = titles[outcome]
    results = _dispatch_alerts(
        [{
            "key": f"runtime:{provider}:{outcome}",
            "title": f"{title}：{provider}",
            "message": f"**供应商**：{provider}\n**场景**：{profile}\n**状态**：{title}",
            "level": "error" if outcome == "auth_expired" else "warning",
        }],
        _extract_alert_settings(config), state_store, None, True, None,
    )
    return any(item["notified"] for item in results)


def notify_failover(
    profile: str,
    from_provider: str,
    to_provider: str,
    reason: str,
    config: Any = None,
    *,
    poster: Optional[Poster] = None,
) -> bool:
    """发送故障切换通知卡片。"""
    settings = _extract_alert_settings(config)
    markdown = (
        f"**场景**：{profile}\n"
        f"**切换路径**：{from_provider} → {to_provider}\n"
        f"**原因**：{reason}"
    )
    return notify_card(
        title=f"故障切换：{from_provider} → {to_provider}",
        markdown=markdown,
        level="warning",
        note=f"Profile: {profile}",
        webhook_url=settings["webhook_url"],
        webhook_env=settings["webhook_env"],
        poster=poster,
    )


def run_watch(
    config: Any,
    state_store: Any,
    statuses: Any,
    *,
    notify: bool = True,
    poster: Optional[Poster] = None,
    now: Optional[float | int | datetime] = None,
) -> Dict[str, Any]:
    """供 CLI `watch` 子命令调用的巡检告警入口。"""
    alerts = evaluate_alerts(
        statuses,
        config,
        state_store,
        now=now,
        notify=notify,
        poster=poster,
    )
    return {
        "alerts": alerts,
        "triggered": len(alerts),
        "notified": sum(1 for item in alerts if item.get("notified")),
    }
