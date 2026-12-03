from __future__ import annotations

import inspect
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from sub_auto_router.models import (
    ProviderStatus,
    RouteDecision,
    RouteEvent,
    RouterConfig,
    format_utc,
)
from sub_auto_router.providers import PROVIDERS, BaseProvider, probe_all
from sub_auto_router.providers.base import apply_cooldown_overlay
from sub_auto_router.router import pick_candidate
from sub_auto_router.state import StateStore

DEFAULT_COOLDOWN_SECONDS = 900.0


@dataclass
class ExecutionResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class RunAttempt:
    attempt: int
    provider: str
    model: str
    command: list[str]
    returncode: int
    rate_limited: bool = False
    stdout: str = ""
    stderr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "provider": self.provider,
            "model": self.model,
            "command": list(self.command),
            "returncode": self.returncode,
            "rate_limited": self.rate_limited,
            "stdout": self.stdout,
            "stderr": self.stderr,
        }


@dataclass
class RunResult:
    profile: str
    decision: RouteDecision
    command: list[str] | None
    returncode: int
    dry_run: bool = False
    attempts: list[RunAttempt] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "dry_run": self.dry_run,
            "returncode": self.returncode,
            "command": list(self.command) if self.command is not None else None,
            "decision": self.decision.to_dict(),
            "attempts": [item.to_dict() for item in self.attempts],
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error": self.error,
        }


ExecutorResultLike = ExecutionResult | subprocess.CompletedProcess[Any] | tuple[int, str, str] | int
ExecutorFn = Callable[[list[str]], ExecutorResultLike]
ProbeFn = Callable[..., Mapping[str, ProviderStatus]]


def _normalize_execution_result(raw: ExecutorResultLike) -> ExecutionResult:
    if isinstance(raw, ExecutionResult):
        return raw
    if isinstance(raw, subprocess.CompletedProcess):
        return ExecutionResult(
            returncode=int(raw.returncode),
            stdout=str(raw.stdout or ""),
            stderr=str(raw.stderr or ""),
        )
    if isinstance(raw, tuple) and len(raw) == 3:
        rc, out, err = raw
        return ExecutionResult(
            returncode=int(rc),
            stdout=str(out or ""),
            stderr=str(err or ""),
        )
    if isinstance(raw, int) and not isinstance(raw, bool):
        return ExecutionResult(returncode=raw)
    raise TypeError(f"Unsupported executor return value: {type(raw).__name__}")


def _default_executor(command: list[str]) -> ExecutionResult:
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return ExecutionResult(
            returncode=int(proc.returncode),
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
        )
    except FileNotFoundError as exc:
        return ExecutionResult(returncode=127, stdout="", stderr=str(exc))
    except OSError as exc:
        return ExecutionResult(returncode=126, stdout="", stderr=str(exc))


def _resolve_cooldown_seconds(config: RouterConfig) -> float:
    raw = config.defaults.get(
        "default_cooldown_seconds",
        config.defaults.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS),
    )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_COOLDOWN_SECONDS
    return value if value > 0 else DEFAULT_COOLDOWN_SECONDS


def _invoke_probe_fn(
    probe_fn: ProbeFn,
    config: RouterConfig,
    state_store: StateStore,
    *,
    refresh: bool,
    provider_names: Sequence[str],
) -> Mapping[str, ProviderStatus]:
    sig = inspect.signature(probe_fn)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)

    pos_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kw_names = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }

    kwargs: dict[str, Any] = {}
    if has_var_kw or "refresh" in kw_names:
        kwargs["refresh"] = refresh
    if has_var_kw or "provider_names" in kw_names:
        kwargs["provider_names"] = list(provider_names)

    if has_var_pos:
        return probe_fn(config, state_store, **kwargs)
    if len(pos_params) >= 2:
        return probe_fn(config, state_store, **kwargs)
    if len(pos_params) == 1:
        return probe_fn(config, **kwargs)
    return probe_fn(**kwargs)


def _overlay_live_cooldowns(
    statuses: Mapping[str, ProviderStatus],
    state_store: StateStore,
) -> dict[str, ProviderStatus]:
    active_cooldowns = state_store.get_active_cooldowns()
    return {
        name: apply_cooldown_overlay(status, active_cooldowns.get(name))
        for name, status in statuses.items()
    }


def run_profile(
    profile_name: str,
    extra_args: Sequence[str],
    config: RouterConfig,
    state_store: StateStore,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    executor: ExecutorFn | None = None,
    probe_fn: ProbeFn | None = None,
    refresh: bool = False,
    providers: Mapping[str, BaseProvider] | None = None,
) -> RunResult:
    """Route and execute a profile CLI command with automatic rate-limit failover."""
    profile = config.profiles.get(profile_name)
    if profile is None:
        raise KeyError(f"Unknown profile: {profile_name}")
    if isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError(f"max_retries must be >= 0, got {max_retries!r}")

    registry = PROVIDERS if providers is None else providers
    run_cmd = executor or _default_executor
    cooldown_seconds = _resolve_cooldown_seconds(config)
    profile_provider_names = list(dict.fromkeys(c.provider for c in profile.candidates))

    attempts: list[RunAttempt] = []
    retries_used = 0
    attempt_no = 1

    while True:
        should_refresh = refresh and attempt_no == 1
        if probe_fn is None:
            statuses: Mapping[str, ProviderStatus] = probe_all(
                config,
                state_store=state_store,
                refresh=should_refresh,
                provider_names=profile_provider_names,
                providers=registry,
            )
        else:
            raw_statuses = _invoke_probe_fn(
                probe_fn,
                config,
                state_store,
                refresh=should_refresh,
                provider_names=profile_provider_names,
            )
            statuses = _overlay_live_cooldowns(raw_statuses, state_store)

        decision = pick_candidate(profile_name, config, statuses)

        if decision.selected is None:
            state_store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="route_exhausted",
                    profile=profile_name,
                    reason="no_eligible_candidate",
                    details={
                        "attempt": attempt_no,
                        "dry_run": dry_run,
                        "skipped": [item.to_dict() for item in decision.skipped],
                    },
                )
            )
            error_msg = (
                "No eligible candidate available after failover"
                if attempts
                else "No eligible candidate available"
            )
            return RunResult(
                profile=profile_name,
                decision=decision,
                command=None,
                returncode=1,
                dry_run=dry_run,
                attempts=attempts,
                error=error_msg,
            )

        selected = decision.selected
        provider = registry.get(selected.provider)
        if provider is None:
            error_msg = f"No provider adapter registered for '{selected.provider}'"
            state_store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="route_error",
                    profile=profile_name,
                    provider=selected.provider,
                    model=selected.model,
                    reason="unknown_provider_adapter",
                    details={"attempt": attempt_no, "error": error_msg},
                )
            )
            return RunResult(
                profile=profile_name,
                decision=decision,
                command=None,
                returncode=1,
                dry_run=dry_run,
                attempts=attempts,
                error=error_msg,
            )

        command = provider.build_command(selected, list(extra_args), config=config)

        state_store.append_event(
            RouteEvent(
                timestamp=format_utc(),
                kind="route",
                profile=profile_name,
                provider=selected.provider,
                model=selected.model,
                reason="dry_run" if dry_run else decision.strategy,
                details={
                    "attempt": attempt_no,
                    "dry_run": dry_run,
                    "command": list(command),
                    "skipped": [item.to_dict() for item in decision.skipped],
                },
            )
        )

        if dry_run:
            return RunResult(
                profile=profile_name,
                decision=decision,
                command=command,
                returncode=0,
                dry_run=True,
                attempts=attempts,
            )

        exec_res = _normalize_execution_result(run_cmd(command))
        rate_limited = provider.is_rate_limit_error(
            exec_res.returncode,
            exec_res.stdout,
            exec_res.stderr,
        )
        attempts.append(
            RunAttempt(
                attempt=attempt_no,
                provider=selected.provider,
                model=selected.model,
                command=list(command),
                returncode=exec_res.returncode,
                rate_limited=rate_limited,
                stdout=exec_res.stdout,
                stderr=exec_res.stderr,
            )
        )

        if not rate_limited:
            return RunResult(
                profile=profile_name,
                decision=decision,
                command=command,
                returncode=exec_res.returncode,
                dry_run=False,
                attempts=attempts,
                stdout=exec_res.stdout,
                stderr=exec_res.stderr,
            )

        cooldown_record = state_store.set_cooldown(
            selected.provider,
            cooldown_seconds,
            reason="rate_limit",
        )
        state_store.append_event(
            RouteEvent(
                timestamp=format_utc(),
                kind="failover",
                profile=profile_name,
                provider=selected.provider,
                model=selected.model,
                reason="rate_limit",
                details={
                    "attempt": attempt_no,
                    "returncode": exec_res.returncode,
                    "cooldown_seconds": cooldown_seconds,
                    "cooldown_until": cooldown_record["until"],
                },
            )
        )

        if retries_used >= max_retries:
            return RunResult(
                profile=profile_name,
                decision=decision,
                command=command,
                returncode=exec_res.returncode if exec_res.returncode != 0 else 1,
                dry_run=False,
                attempts=attempts,
                stdout=exec_res.stdout,
                stderr=exec_res.stderr,
                error=f"Rate limit retries exhausted (max_retries={max_retries})",
            )

        retries_used += 1
        attempt_no += 1
