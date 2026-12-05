from __future__ import annotations

import math
import re
from typing import Any

from sub_auto_router.models import RouteEvent, RouterConfig, format_utc
from sub_auto_router.notify.alerts import notify_runtime_failure
from sub_auto_router.providers.base import BaseProvider
from sub_auto_router.state import StateStore

COOLDOWN_OUTCOMES = frozenset({"quota_exhausted", "rate_limit", "auth_expired"})
OUTCOMES = COOLDOWN_OUTCOMES | {"success", "execution_error"}
MAX_RETRY_AFTER_SECONDS = 7 * 24 * 60 * 60

_QUOTA_ERROR = re.compile(
    r"\b(?:quota (?:exceeded|exhausted|reached)|out of quota|insufficient_quota|"
    r"usage limit(?: (?:reached|exceeded))?|hit your (?:usage )?limit)\b", re.I,
)
_AUTH_ERROR = re.compile(
    r"\b(?:HTTP(?: status)?\s+401|401\s+Unauthorized|invalid[_ ](?:api[_ ]key|grant|auth|token)|"
    r"token[_ ]expired|expired (?:access )?token|not (?:logged|signed) in|"
    r"please (?:log|sign) in|login required|authentication (?:required|failed)|"
    r"credentials? (?:expired|invalid)|auth[_ ]expired|auth[_ ]required)\b", re.I,
)


def classify_failure(adapter: BaseProvider, returncode: int, stdout: str, stderr: str) -> str:
    if returncode == 0:
        return "success"
    diagnostics = f"{stderr}\n{stdout}"
    if _AUTH_ERROR.search(diagnostics):
        return "auth_expired"
    if _QUOTA_ERROR.search(diagnostics):
        return "quota_exhausted"
    if returncode == 429 or adapter.is_rate_limit_error(returncode, stdout, stderr):
        return "rate_limit"
    return "execution_error"


def cooldown_seconds(config: RouterConfig) -> float:
    raw = config.defaults.get("default_cooldown_seconds", config.defaults.get("cooldown_seconds", 900))
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 900
    return value if math.isfinite(value) and 0 < value <= MAX_RETRY_AFTER_SECONDS else 900


def report_outcome(
    config: RouterConfig,
    store: StateStore,
    *,
    profile: str,
    provider: str,
    outcome: str,
    model: str | None = None,
    retry_after_seconds: int | None = None,
    event_kind: str = "execution_report",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    chain = config.profiles.get(profile)
    if chain is None:
        raise KeyError(profile)
    candidates = [
        item for item in chain.candidates
        if item.provider == provider and (model is None or item.model == model)
    ]
    if provider not in config.providers or not candidates:
        raise ValueError("Provider/model must belong to this profile")
    if outcome not in OUTCOMES:
        raise ValueError("Unsupported outcome")
    if retry_after_seconds is not None and (
        outcome not in COOLDOWN_OUTCOMES
        or type(retry_after_seconds) is not int
        or not 1 <= retry_after_seconds <= MAX_RETRY_AFTER_SECONDS
    ):
        raise ValueError(f"retry_after_seconds must be an integer from 1 to {MAX_RETRY_AFTER_SECONDS} for a cooldown outcome")

    event_details = dict(details or {})
    record = None
    if outcome in COOLDOWN_OUTCOMES:
        seconds = retry_after_seconds if retry_after_seconds is not None else cooldown_seconds(config)
        record = store.set_cooldown(provider, seconds, reason=outcome, keep_longer=True)
        event_details.update(cooldown_seconds=seconds, cooldown_until=record["until"])
    store.append_event(RouteEvent(
        timestamp=format_utc(), kind=event_kind, profile=profile, provider=provider,
        model=model if model is not None else (candidates[0].model if len(candidates) == 1 else ""),
        reason=outcome, details=event_details,
    ))
    notified = notify_runtime_failure(profile, provider, outcome, config, store)
    return {"outcome": outcome, "cooldown": record, "notified": notified}
