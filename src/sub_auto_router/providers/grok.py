from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from sub_auto_router.models import (
    Candidate,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
    utc_now,
)
from sub_auto_router.providers.base import BaseProvider

API_BASE = "https://api2.cursor.sh/aiserver.v1.DashboardService"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
WEEKLY_WINDOW_SECONDS = 7 * 86400

JsonPostFn = Callable[[str, str, float], dict[str, Any]]


def _resolve_grok_auth_path() -> Path:
    grok_home = os.environ.get("GROK_HOME", "").strip()
    if grok_home:
        return Path(grok_home).expanduser() / "auth.json"
    return Path.home() / ".grok" / "auth.json"


def _read_grok_session_token(auth_path: Path | None = None) -> str | None:
    """Read Grok Build CLI session JWT from ~/.grok/auth.json (READ ONLY)."""
    path = auth_path or _resolve_grok_auth_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    session = data.get("cursor::session")
    if not isinstance(session, dict) or not isinstance(session.get("key"), str):
        session = next(
            (
                v
                for v in data.values()
                if isinstance(v, dict)
                and isinstance(v.get("key"), str)
                and "cursor" in str(v.get("oidc_issuer", "")).lower()
            ),
            None,
        )
    tok = ((session or {}).get("key") or "").strip()
    if not tok or tok.count(".") != 2:
        return None
    return tok


def _post_json(url: str, token: str, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Connect-Protocol-Version": "1",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def _ms_to_iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        ms = float(value)
    except (TypeError, ValueError):
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            return format_utc(datetime.fromisoformat(raw).astimezone(timezone.utc))
        except Exception:
            return None
    if ms > 1e12:
        ms /= 1000.0
    return format_utc(datetime.fromtimestamp(ms, timezone.utc))


def parse_grok_usage(period: dict[str, Any], plan: dict[str, Any] | None = None) -> list[QuotaWindow]:
    usage = (period or {}).get("planUsage") or {}
    used = usage.get("totalPercentUsed")
    if used is None:
        used = usage.get("autoPercentUsed")
    if used is None:
        return []
    try:
        used_pct = float(used)
    except (TypeError, ValueError):
        return []

    remaining_pct = max(0.0, min(100.0, round(100.0 - used_pct, 2)))
    plan_info = (plan or {}).get("planInfo") or {}
    resets_at = _ms_to_iso(plan_info.get("includedUsageResetsAt")) or _ms_to_iso(
        (period or {}).get("billingCycleEnd")
    )
    return [
        QuotaWindow(
            name="weekly",
            remaining_pct=remaining_pct,
            resets_at=resets_at,
            window_seconds=WEEKLY_WINDOW_SECONDS,
        )
    ]


class GrokProvider(BaseProvider):
    """Adapter for Grok Build CLI with read-only ~/.grok/auth.json quota probe."""

    name = "grok"
    default_binary = "grok"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_exceeded", re.IGNORECASE),
        re.compile(r"monthly\s+spending\s+limit", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        auth_path: Path | None = None,
        post_fn: JsonPostFn | None = None,
    ) -> None:
        self._auth_path = auth_path
        self._post_fn = post_fn or _post_json

    def probe(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 10,
    ) -> ProviderStatus:
        checked_at = format_utc(utc_now())
        try:
            binary_path = self.find_binary(config)
            if not binary_path:
                return ProviderStatus(
                    provider=self.name,
                    installed=False,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=f"CLI binary not found: {self.resolve_binary(config)}",
                    checked_at=checked_at,
                )

            token = _read_grok_session_token(self._auth_path)
            if not token:
                # Fall back to windowless healthy mode when no local session JWT is present.
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[],
                    error=None,
                    checked_at=checked_at,
                )

            try:
                period = self._post_fn(f"{API_BASE}/GetCurrentPeriodUsage", token, timeout)
                try:
                    plan = self._post_fn(f"{API_BASE}/GetPlanInfo", token, timeout)
                except Exception:
                    plan = {}
                windows = parse_grok_usage(period, plan)
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=windows,
                    error=None,
                    checked_at=checked_at,
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    return ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=False,
                        healthy=False,
                        windows=[],
                        error=f"Grok session unauthorized (HTTP {exc.code})",
                        checked_at=checked_at,
                    )
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=f"Grok usage API error (HTTP {exc.code})",
                    checked_at=checked_at,
                )
            except Exception as exc:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=f"Grok usage probe failed: {type(exc).__name__}",
                    checked_at=checked_at,
                )
        except Exception as exc:
            return self.make_error_status(
                f"Grok probe failed: {exc}",
                installed=False,
                authenticated=False,
            )

    def build_command(
        self,
        candidate: Candidate,
        args: Sequence[str] = (),
        *,
        config: ProviderConfig | RouterConfig | None = None,
    ) -> list[str]:
        cmd = [self.resolve_binary(config)]
        if candidate.model:
            cmd.extend(["--model", candidate.model])
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
