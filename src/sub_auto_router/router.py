from __future__ import annotations

from datetime import datetime
from typing import Collection, Mapping

from sub_auto_router.models import (
    Candidate,
    ProviderStatus,
    QuotaWindow,
    RouteDecision,
    RouterConfig,
    SkipReason,
    format_utc,
    parse_utc,
    utc_now,
)

# Minimum clamp for remaining reset time (60 seconds) to keep urgency finite.
_MIN_RESET_SECONDS = 60.0
# Fallback horizon (30 days) when a window has neither resets_at nor window_seconds.
_UNKNOWN_RESET_HORIZON_SECONDS = 30.0 * 24.0 * 3600.0


def _relevant_windows(candidate: Candidate, status: ProviderStatus) -> list[QuotaWindow]:
    """Return quota windows relevant to the candidate's model group.

    Providers like Antigravity expose independent quota groups using
    ``<Group Name>/<window>`` (e.g. ``Gemini Models/weekly`` vs
    ``Claude and GPT models/weekly``). Exhausting one group must not block
    models belonging to another group.
    """
    if not status.windows or not any("/" in w.name for w in status.windows):
        return list(status.windows)

    model_lower = (candidate.model or "").strip().lower()
    if not model_lower:
        return list(status.windows)

    matched: list[QuotaWindow] = []
    for window in status.windows:
        if "/" not in window.name:
            matched.append(window)
            continue
        group_lower = window.name.split("/", 1)[0].strip().lower()
        if "gemini" in model_lower and "gemini" in group_lower:
            matched.append(window)
        elif (
            model_lower.startswith(("claude", "gpt", "o1", "o3", "o4"))
            and ("claude" in group_lower or "gpt" in group_lower)
        ):
            matched.append(window)

    return matched if matched else list(status.windows)


def evaluate_candidate(
    candidate: Candidate,
    config: RouterConfig,
    statuses: Mapping[str, ProviderStatus],
    now: datetime,
    *,
    exclude_providers: Collection[str] = (),
    supported_providers: Collection[str] | None = None,
) -> SkipReason | None:
    """Return a SkipReason if candidate is hard-skipped, or None if eligible."""
    if candidate.provider in exclude_providers:
        return SkipReason(candidate.provider, candidate.model, "excluded_provider")
    if supported_providers is not None and candidate.provider not in supported_providers:
        return SkipReason(candidate.provider, candidate.model, "unsupported_execution")
    provider_cfg = config.providers.get(candidate.provider)
    if provider_cfg is None:
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason="provider_not_configured",
        )

    if not provider_cfg.enabled:
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason="provider_disabled",
        )

    status = statuses.get(candidate.provider)
    if status is None:
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason="status_unavailable",
        )

    if not status.installed:
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason="not_installed",
        )

    if not status.authenticated:
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason="not_authenticated",
        )

    if not status.healthy:
        reason = f"unhealthy: {status.error}" if status.error else "unhealthy"
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason=reason,
        )

    cooldown_until = parse_utc(status.cooldown_until)
    if cooldown_until is not None and cooldown_until > now:
        reason = (
            f"cooldown: {status.cooldown_reason}"
            if status.cooldown_reason
            else "cooldown"
        )
        return SkipReason(
            provider=candidate.provider,
            model=candidate.model,
            reason=reason,
        )

    reserve_pct = float(provider_cfg.reserve_pct)
    for window in _relevant_windows(candidate, status):
        if float(window.remaining_pct) <= reserve_pct:
            return SkipReason(
                provider=candidate.provider,
                model=candidate.model,
                reason=(
                    f"quota_low: {window.name}={float(window.remaining_pct):.1f}% "
                    f"<= {reserve_pct:.1f}%"
                ),
            )

    return None


def _window_urgency(window: QuotaWindow, now: datetime) -> float:
    """Compute deterministic burn-first urgency (% remaining per hour until reset)."""
    remaining_pct = max(0.0, float(window.remaining_pct))
    resets_at = parse_utc(window.resets_at)
    if resets_at is not None:
        seconds_left = max(_MIN_RESET_SECONDS, (resets_at - now).total_seconds())
    elif window.window_seconds is not None and window.window_seconds > 0:
        seconds_left = max(_MIN_RESET_SECONDS, float(window.window_seconds))
    else:
        seconds_left = _UNKNOWN_RESET_HORIZON_SECONDS
    hours_left = seconds_left / 3600.0
    return remaining_pct / hours_left


def score_burn_first(
    status: ProviderStatus,
    now: datetime,
    *,
    candidate: Candidate | None = None,
) -> float | None:
    """Score an eligible provider for burn-first routing.

    Higher score means more urgent to consume now (higher remaining % and/or
    shorter time until reset). Returns None when the provider has no quota
    window telemetry, placing it behind windowed providers as a fallback.
    """
    windows = _relevant_windows(candidate, status) if candidate is not None else list(status.windows)
    if not windows:
        return None
    return max(_window_urgency(window, now) for window in windows)


def pick_candidate(
    profile_name: str,
    config: RouterConfig,
    statuses: Mapping[str, ProviderStatus],
    now: datetime | None = None,
    *,
    exclude_providers: Collection[str] = (),
    supported_providers: Collection[str] | None = None,
) -> RouteDecision:
    """Deterministically select a candidate for the given profile."""
    profile = config.profiles.get(profile_name)
    if profile is None:
        raise KeyError(f"Unknown profile: {profile_name}")

    current = utc_now() if now is None else (parse_utc(now) or utc_now())
    decided_at = format_utc(current)
    strategy = profile.strategy

    if strategy == "fallback":
        skipped: list[SkipReason] = []
        for candidate in profile.candidates:
            skip = evaluate_candidate(
                candidate, config, statuses, current, exclude_providers=exclude_providers,
                supported_providers=supported_providers,
            )
            if skip is not None:
                skipped.append(skip)
                continue
            return RouteDecision(
                profile=profile_name,
                strategy=strategy,
                selected=candidate,
                skipped=skipped,
                decided_at=decided_at,
            )
        return RouteDecision(
            profile=profile_name,
            strategy=strategy,
            selected=None,
            skipped=skipped,
            decided_at=decided_at,
        )

    if strategy == "burn-first":
        skipped = []
        eligible: list[tuple[int, Candidate, float | None]] = []
        for idx, candidate in enumerate(profile.candidates):
            skip = evaluate_candidate(
                candidate, config, statuses, current, exclude_providers=exclude_providers,
                supported_providers=supported_providers,
            )
            if skip is not None:
                skipped.append(skip)
                continue
            status = statuses[candidate.provider]
            eligible.append((idx, candidate, score_burn_first(status, current, candidate=candidate)))

        if not eligible:
            return RouteDecision(
                profile=profile_name,
                strategy=strategy,
                selected=None,
                skipped=skipped,
                decided_at=decided_at,
            )

        # Sort key:
        # 1. Providers with window telemetry first (0) before windowless fallback (1).
        # 2. Higher urgency score first (-score).
        # 3. Original candidate order breaks exact ties (idx ascending).
        eligible.sort(
            key=lambda item: (
                0 if item[2] is not None else 1,
                -(item[2] if item[2] is not None else 0.0),
                item[0],
            )
        )
        return RouteDecision(
            profile=profile_name,
            strategy=strategy,
            selected=eligible[0][1],
            skipped=skipped,
            decided_at=decided_at,
        )

    raise ValueError(f"Unsupported routing strategy: {strategy!r}")
