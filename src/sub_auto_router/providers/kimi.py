from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sub_auto_router.models import (
    Candidate,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
    parse_utc,
    utc_now,
)
from sub_auto_router.providers.base import (
    BaseProvider,
    clamp_pct,
    parse_reset_timestamp,
)

USAGES_ENDPOINT = "https://www.kimi.com/apiv2/kimi.gateway.billing.v1.BillingService/GetUsages"
SUBSCRIPTION_ENDPOINT = (
    "https://www.kimi.com/apiv2/kimi.gateway.order.v1.SubscriptionService/GetSubscription"
)
ENV_KIMI_CONFIG = "KIMI_DESKTOP_CONFIG"
FIVE_HOUR_MINUTES = 300
DEFAULT_CYCLE_SECONDS = 30 * 86400
TOKEN_EXPIRY_MARGIN_SECONDS = 30

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

HttpPostFn = Callable[[str, Mapping[str, Any], Mapping[str, str], float], tuple[int, Any]]


def _default_kimi_config_paths() -> list[Path]:
    env_path = (os.environ.get(ENV_KIMI_CONFIG) or "").strip()
    if env_path:
        return [Path(env_path).expanduser()]
    home = Path.home()
    return [
        home / "Library" / "Application Support" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json",
        home / ".config" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json",
    ]


def _jwt_expiration(token: str) -> float | None:
    """Decode only the JWT exp claim in memory without logging or verifying signature."""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        segment = parts[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        exp = payload.get("exp")
        if exp is None or isinstance(exp, bool):
            return None
        return float(exp)
    except Exception:
        return None


def _default_http_post(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, Any]:
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers=dict(headers),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", 200))
            try:
                return status, json.loads(raw)
            except json.JSONDecodeError:
                return status, raw
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        return int(exc.code), err_body


def _quota_used_pct(detail: Any) -> float | None:
    if not isinstance(detail, Mapping):
        return None
    try:
        limit_raw = detail.get("limit")
        if limit_raw is None:
            return None
        limit = float(limit_raw)
        if limit <= 0:
            return None
        if detail.get("used") is not None:
            used = float(detail["used"])
        else:
            remaining = float(detail.get("remaining") or 0.0)
            used = limit - remaining
    except (TypeError, ValueError):
        return None
    return clamp_pct((used / limit) * 100.0)


def parse_kimi_windows(
    usages_payload: Any,
    subscription_payload: Any = None,
) -> list[QuotaWindow]:
    """Parse 5h and subscription-cycle quota windows from Kimi API responses."""
    if not isinstance(usages_payload, Mapping):
        return []

    sub = subscription_payload if isinstance(subscription_payload, Mapping) else {}
    purchase = sub.get("purchaseSubscription") or sub.get("subscription") or {}
    if not isinstance(purchase, Mapping):
        purchase = {}

    cycle_start = parse_utc(purchase.get("currentStartTime"))
    sub_cycle_reset_raw = purchase.get("nextBillingTime") or purchase.get("currentEndTime")

    windows: list[QuotaWindow] = []
    usages = usages_payload.get("usages")
    selected_usage: Mapping[str, Any] | None = None
    if isinstance(usages, list):
        for entry in usages:
            if isinstance(entry, Mapping) and entry.get("scope") == "FEATURE_CODING":
                selected_usage = entry
                break
        if selected_usage is None and usages and isinstance(usages[0], Mapping):
            selected_usage = usages[0]

    if selected_usage is not None:
        raw_limits = selected_usage.get("limits") or []
        if isinstance(raw_limits, list):
            for lim in raw_limits:
                if not isinstance(lim, Mapping):
                    continue
                win = lim.get("window")
                if not isinstance(win, Mapping):
                    continue
                try:
                    duration = int(win.get("duration"))
                except (TypeError, ValueError):
                    continue
                unit = win.get("timeUnit")
                if unit not in (None, "TIME_UNIT_MINUTE", "MINUTE"):
                    continue
                if duration != FIVE_HOUR_MINUTES:
                    continue
                used_pct = _quota_used_pct(lim.get("detail"))
                if used_pct is None:
                    continue
                detail = lim.get("detail") if isinstance(lim.get("detail"), Mapping) else {}
                resets_at = parse_reset_timestamp(detail.get("resetTime"))
                windows.append(
                    QuotaWindow(
                        name="5h",
                        remaining_pct=clamp_pct(100.0 - used_pct),
                        resets_at=resets_at,
                        window_seconds=FIVE_HOUR_MINUTES * 60,
                    )
                )
                break

    total_quota = usages_payload.get("totalQuota")
    cycle_used = _quota_used_pct(total_quota)
    if cycle_used is not None:
        raw_reset = (
            total_quota.get("resetTime")
            if isinstance(total_quota, Mapping) and total_quota.get("resetTime")
            else sub_cycle_reset_raw
        )
        cycle_reset_iso = parse_reset_timestamp(raw_reset)
        cycle_reset_dt = parse_utc(cycle_reset_iso)
        window_seconds = DEFAULT_CYCLE_SECONDS
        if cycle_start is not None and cycle_reset_dt is not None:
            span = int((cycle_reset_dt - cycle_start).total_seconds())
            if span > 0:
                window_seconds = span
        windows.append(
            QuotaWindow(
                name="cycle",
                remaining_pct=clamp_pct(100.0 - cycle_used),
                resets_at=cycle_reset_iso,
                window_seconds=window_seconds,
            )
        )

    return windows


class KimiProvider(BaseProvider):
    """Read-only adapter for Kimi Code CLI.

    Strictly read-only: reads only the existing local accessToken without ever
    consuming refreshToken, writing to desktop config files, or logging tokens.
    """

    name = "kimi"
    default_binary = "kimi"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_reached", re.IGNORECASE),
        re.compile(r"额度已用完", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        http_post: HttpPostFn | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self._config_path = Path(config_path).expanduser() if config_path is not None else None
        self._http_post = http_post or _default_http_post
        self._now_fn = now_fn or time.time

    def _read_access_token(self) -> tuple[str | None, str | None]:
        """Read accessToken from local Kimi desktop config without using refreshToken.

        Returns (token, error_message).
        """
        candidates = [self._config_path] if self._config_path is not None else _default_kimi_config_paths()
        existing = next((path for path in candidates if path.is_file()), None)
        if existing is None:
            return None, "Kimi local login config not found"
        try:
            data = json.loads(existing.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, "Failed to read Kimi local login config"
        if not isinstance(data, Mapping):
            return None, "Invalid Kimi local login config format"

        credentials = data.get("credentials")
        kimi_web = credentials.get("kimiWeb") if isinstance(credentials, Mapping) else None
        token = kimi_web.get("accessToken") if isinstance(kimi_web, Mapping) else None
        if not isinstance(token, str) or not token.strip():
            return None, "Kimi access token not found in local login config"

        token = token.strip()
        exp = _jwt_expiration(token)
        if exp is not None and exp <= self._now_fn() + TOKEN_EXPIRY_MARGIN_SECONDS:
            return None, "Kimi access token expired; open Kimi app to refresh"
        return token, None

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

            token, token_error = self._read_access_token()
            if not token:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=token_error or "Kimi credentials unavailable",
                    checked_at=checked_at,
                )

            headers = {
                "Content-Type": "application/json",
                "X-Msh-Platform": "web",
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {token}",
            }

            status_code, usages_data = self._http_post(
                USAGES_ENDPOINT,
                {"scope": ["FEATURE_CODING"]},
                headers,
                float(timeout),
            )
            if status_code in (401, 403):
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=f"Kimi authentication failed (HTTP {status_code})",
                    checked_at=checked_at,
                )
            if status_code != 200 or not isinstance(usages_data, Mapping):
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=f"Kimi usage request failed (HTTP {status_code})",
                    checked_at=checked_at,
                )

            sub_data: Any = None
            try:
                sub_code, sub_payload = self._http_post(
                    SUBSCRIPTION_ENDPOINT,
                    {},
                    headers,
                    float(timeout),
                )
                if sub_code == 200 and isinstance(sub_payload, Mapping):
                    sub_data = sub_payload
            except Exception:
                sub_data = None

            windows = parse_kimi_windows(usages_data, sub_data)
            if not windows:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error="No usable quota windows returned by Kimi API",
                    checked_at=checked_at,
                )

            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=True,
                healthy=True,
                windows=windows,
                error=None,
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Kimi probe failed: {type(exc).__name__}",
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
