from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sub_auto_router.models import (
    Candidate,
    ModelOption,
    PromptDeliveryRule,
    ProviderConfig,
    ProviderModelCatalog,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
    utc_now,
)
from sub_auto_router.providers.base import (
    BaseProvider,
    clamp_pct,
    parse_reset_timestamp,
)

WINDOW_SECONDS_MAP: dict[str, int] = {
    "5h": 5 * 3600,
    "weekly": 7 * 86400,
}

_UNAUTH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"not\s+logged\s+in", re.IGNORECASE),
    re.compile(r"unauthenticated", re.IGNORECASE),
    re.compile(r"login\s+required", re.IGNORECASE),
    re.compile(r"unauthorized|\b401\b", re.IGNORECASE),
)

_NETWORK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"network|offline|connection\s+(refused|reset|closed|error)", re.IGNORECASE),
    re.compile(r"timed?\s*out|timeout|deadline\s+exceeded", re.IGNORECASE),
    re.compile(r"no\s+such\s+host|dns|unreachable|EOF|dial\s+tcp|tls", re.IGNORECASE),
)

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_command_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=Path.home(),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_antigravity_usage_report(report: Any) -> list[QuotaWindow]:
    """Parse 5h and weekly quota windows from `agy usage --json`."""
    if not isinstance(report, Mapping):
        return []
    command = report.get("command")
    if report.get("status") != "SUCCESS" or not isinstance(command, Mapping):
        return []
    if command.get("name") != "usage":
        return []

    data = command.get("data")
    raw_groups = data.get("groups") if isinstance(data, Mapping) else None
    if not isinstance(raw_groups, list):
        return []

    parsed_groups: list[tuple[str, list[tuple[str, float, str | None, int]]]] = []
    for group in raw_groups:
        if not isinstance(group, Mapping):
            continue
        raw_name = str(group.get("name") or "")
        group_name = " ".join(raw_name.replace("|", " ").split())
        if not group_name or group_name.startswith("-"):
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        entries: list[tuple[str, float, str | None, int]] = []
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                continue
            window_key = bucket.get("window")
            if not isinstance(window_key, str) or window_key not in WINDOW_SECONDS_MAP:
                continue
            if bucket.get("disabled"):
                continue
            remaining = bucket.get("remaining_fraction")
            if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                continue
            if not (0.0 <= float(remaining) <= 1.0):
                continue
            remaining_pct = clamp_pct(float(remaining) * 100.0)
            resets_at = parse_reset_timestamp(bucket.get("reset_time"))
            entries.append((window_key, remaining_pct, resets_at, WINDOW_SECONDS_MAP[window_key]))
        if entries:
            parsed_groups.append((group_name, entries))

    multiple_groups = len(parsed_groups) > 1
    windows: list[QuotaWindow] = []
    for group_name, entries in parsed_groups:
        for window_key, remaining_pct, resets_at, span_seconds in entries:
            win_name = f"{group_name}/{window_key}" if multiple_groups else window_key
            windows.append(
                QuotaWindow(
                    name=win_name,
                    remaining_pct=remaining_pct,
                    resets_at=resets_at,
                    window_seconds=span_seconds,
                )
            )
    return windows


_EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<effort>low|medium|high|xhigh|max)$")
_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")


def parse_antigravity_models_output(output: str) -> list[ModelOption]:
    """Parse `agy models` stdout and collapse effort-suffixed entries into base models."""
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw_line in (output or "").splitlines():
        # Strip carriage-return spinner fragments if present.
        line = raw_line.split("\r")[-1].strip()
        if not line or line.lower().startswith("fetching "):
            continue
        match = re.match(r"^([A-Za-z0-9._:/-]+)\s+(.+)$", line)
        if not match:
            continue
        raw_id, raw_label = match.group(1).strip(), match.group(2).strip()
        suffix = _EFFORT_SUFFIX_RE.match(raw_id)
        if suffix:
            base_id = suffix.group("base")
            effort = suffix.group("effort")
            clean_label = re.sub(r"\s*\((Low|Medium|High|XHigh|Max)\)\s*$", "", raw_label, flags=re.IGNORECASE).strip()
            if base_id not in grouped:
                grouped[base_id] = {"label": clean_label or base_id, "efforts": []}
                order.append(base_id)
            if effort not in grouped[base_id]["efforts"]:
                grouped[base_id]["efforts"].append(effort)
        else:
            if raw_id not in grouped:
                grouped[raw_id] = {"label": raw_label or raw_id, "efforts": []}
                order.append(raw_id)

    models: list[ModelOption] = []
    for mid in order:
        entry = grouped[mid]
        efforts = sorted(
            entry["efforts"],
            key=lambda e: _EFFORT_ORDER.index(e) if e in _EFFORT_ORDER else 99,
        )
        models.append(
            ModelOption(
                id=mid,
                label=entry["label"],
                efforts=tuple(efforts),
                source="agy-models",
            )
        )
    return models


class AntigravityProvider(BaseProvider):
    """Read-only adapter for Antigravity CLI (`agy`)."""

    name = "antigravity"
    default_binary = "agy"

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        attempts: int = 2,
    ) -> None:
        self._command_runner = command_runner or _default_command_runner
        self._attempts = max(1, int(attempts))

    def probe(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 45,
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

            cmd = [binary_path, "usage", "--json"]
            last_failure: ProviderStatus | None = None
            for _ in range(self._attempts):
                try:
                    proc = self._command_runner(cmd, float(timeout) + 5.0)
                except subprocess.TimeoutExpired:
                    last_failure = ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=False,
                        windows=[],
                        error="Antigravity usage probe timed out",
                        checked_at=checked_at,
                    )
                    continue

                combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                if proc.returncode != 0:
                    is_network = any(p.search(combined_err) for p in _NETWORK_PATTERNS)
                    # Network failures are never treated as a logout.
                    unauth = not is_network and any(
                        p.search(combined_err) for p in _UNAUTH_PATTERNS
                    )
                    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    summary = detail[0][:160] if detail else f"exit code {proc.returncode}"
                    last_failure = ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=not unauth,
                        healthy=False,
                        windows=[],
                        error=(
                            f"Antigravity usage network error: {summary}"
                            if is_network
                            else f"Antigravity usage failed: {summary}"
                        ),
                        checked_at=checked_at,
                    )
                    if unauth:
                        return last_failure
                    continue

                try:
                    report = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    last_failure = ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=False,
                        windows=[],
                        error="Invalid JSON output from Antigravity usage",
                        checked_at=checked_at,
                    )
                    continue

                windows = parse_antigravity_usage_report(report)
                if not windows:
                    last_failure = ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=False,
                        windows=[],
                        error="No usable quota windows in Antigravity usage output",
                        checked_at=checked_at,
                    )
                    continue

                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=windows,
                    error=None,
                    checked_at=checked_at,
                )

            return last_failure or ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=True,
                healthy=False,
                windows=[],
                error="No usable quota windows in Antigravity usage output",
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Antigravity probe failed: {exc}",
                installed=False,
                authenticated=False,
            )

    def list_models(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 15,
    ) -> ProviderModelCatalog:
        checked_at = format_utc(utc_now())
        binary_path = self.find_binary(config)
        if not binary_path:
            return ProviderModelCatalog(
                provider=self.name,
                models=[],
                source="none",
                checked_at=checked_at,
                error=f"CLI binary not found: {self.resolve_binary(config)}",
            )
        try:
            proc = self._command_runner([binary_path, "models"], float(timeout))
        except subprocess.TimeoutExpired:
            return ProviderModelCatalog(
                provider=self.name,
                models=[],
                source="agy-models",
                checked_at=checked_at,
                error="Antigravity models discovery timed out",
            )
        except Exception as exc:
            return ProviderModelCatalog(
                provider=self.name,
                models=[],
                source="agy-models",
                checked_at=checked_at,
                error=f"Antigravity models discovery failed: {type(exc).__name__}",
            )

        if proc.returncode != 0:
            return ProviderModelCatalog(
                provider=self.name,
                models=[],
                source="agy-models",
                checked_at=checked_at,
                error=f"agy models exited with code {proc.returncode}",
            )

        models = parse_antigravity_models_output(proc.stdout)
        return ProviderModelCatalog(
            provider=self.name,
            models=models,
            source="agy-models",
            checked_at=checked_at,
        )

    def default_prompt_delivery(self) -> PromptDeliveryRule | None:
        return PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=150_000,
            chunk_bytes=150_000,
            models=("*",),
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
        if candidate.reasoning_effort:
            cmd.extend(["--effort", candidate.reasoning_effort])
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
