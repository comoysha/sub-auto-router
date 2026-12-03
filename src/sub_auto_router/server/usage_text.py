from __future__ import annotations

from datetime import datetime
from typing import Mapping

from sub_auto_router.models import (
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    parse_utc,
    utc_now,
)


def _format_duration(seconds: float) -> str:
    """Format a positive duration in seconds into a compact human-readable string."""
    total = int(max(0.0, seconds))
    if total < 60:
        return "<1m"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h" if hours > 0 else f"{days}d"
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes > 0 else f"{hours}h"
    return f"{minutes}m"


def _format_window(window: QuotaWindow, now: datetime) -> str:
    pct = f"{float(window.remaining_pct):.0f}%"
    resets_at = parse_utc(window.resets_at)
    if resets_at is not None:
        delta = (resets_at - now).total_seconds()
        if delta > 0:
            return f"{window.name} {pct} (reset {_format_duration(delta)})"
        return f"{window.name} {pct} (resetting)"
    return f"{window.name} {pct}"


def format_mobile_usage(
    statuses: Mapping[str, ProviderStatus],
    config: RouterConfig,
    now: datetime | None = None,
) -> str:
    """Format provider quota and health statuses as a compact plain-text summary.

    Designed for direct display in iPhone Shortcuts or Tailscale `/usage` endpoints.
    """
    current = utc_now() if now is None else (parse_utc(now) or utc_now())
    header_ts = current.strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = [f"Sub Auto Router | {header_ts}"]

    provider_names: list[str] = list(config.providers.keys())
    for extra in statuses.keys():
        if extra not in config.providers:
            provider_names.append(extra)

    if not provider_names:
        lines.append("(no providers configured)")
        return "\n".join(lines) + "\n"

    for name in provider_names:
        provider_cfg = config.providers.get(name)
        status = statuses.get(name)

        if provider_cfg is not None and not provider_cfg.enabled:
            lines.append(f"- {name}: DISABLED")
            continue

        if status is None:
            lines.append(f"- {name}: NO DATA")
            continue

        cooldown_note = ""
        cooldown_until = parse_utc(status.cooldown_until)
        if cooldown_until is not None and cooldown_until > current:
            cd_left = _format_duration((cooldown_until - current).total_seconds())
            reason = f" - {status.cooldown_reason}" if status.cooldown_reason else ""
            cooldown_note = f" [COOLDOWN {cd_left}{reason}]"

        if not status.installed:
            state_str = "NOT INSTALLED"
        elif not status.authenticated:
            state_str = "NOT AUTH"
        elif not status.healthy:
            err = f": {status.error}" if status.error else ""
            state_str = f"UNHEALTHY{err}"
        else:
            state_str = "OK"

        if status.windows:
            windows_str = ", ".join(_format_window(w, current) for w in status.windows)
            lines.append(f"- {name}: {state_str} | {windows_str}{cooldown_note}")
        else:
            lines.append(f"- {name}: {state_str}{cooldown_note}")

    return "\n".join(lines) + "\n"
