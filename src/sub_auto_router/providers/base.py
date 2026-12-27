from __future__ import annotations

import os
import re
import shutil
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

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
    parse_utc,
    utc_now,
)

DEFAULT_RATE_LIMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b429\b", re.IGNORECASE),
    re.compile(r"rate[\s_-]*limit", re.IGNORECASE),
    re.compile(r"too\s+many\s+requests", re.IGNORECASE),
    re.compile(r"quota\s+(exceeded|exhausted|reached|limit)", re.IGNORECASE),
    re.compile(r"usage\s+limit", re.IGNORECASE),
    re.compile(r"resource[\s_-]*exhausted", re.IGNORECASE),
    re.compile(r"overloaded[\s_-]*error", re.IGNORECASE),
    re.compile(r"hit\s+your\s+limit", re.IGNORECASE),
    re.compile(r"out\s+of\s+quota", re.IGNORECASE),
    re.compile(r"capacity\s+limit", re.IGNORECASE),
)


def clamp_pct(value: float) -> float:
    """Clamp a percentage value to [0.0, 100.0] rounded to 2 decimal places."""
    return round(max(0.0, min(100.0, float(value))), 2)


def parse_reset_timestamp(value: Any) -> str | None:
    """Normalize an epoch timestamp (s or ms) or ISO string into UTC ISO-8601.

    Returns None for missing, unparseable, or Unix-epoch (<= 0) placeholder values.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        epoch = float(value) / 1000.0 if abs(float(value)) > 1e12 else float(value)
        if epoch <= 0:
            return None
        try:
            return format_utc(datetime.fromtimestamp(epoch, tz=timezone.utc))
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, datetime):
        dt = parse_utc(value)
        if dt is None or dt.timestamp() <= 0:
            return None
        return format_utc(dt)
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return parse_reset_timestamp(numeric)
    dt = parse_utc(text)
    if dt is None or dt.timestamp() <= 0:
        return None
    return format_utc(dt)


def clone_status_without_cooldown(status: ProviderStatus) -> ProviderStatus:
    """Return a copy of ProviderStatus with cooldown fields cleared for caching."""
    return ProviderStatus(
        provider=status.provider,
        installed=status.installed,
        authenticated=status.authenticated,
        healthy=status.healthy,
        windows=[
            QuotaWindow(
                name=w.name,
                remaining_pct=w.remaining_pct,
                resets_at=w.resets_at,
                window_seconds=w.window_seconds,
            )
            for w in status.windows
        ],
        error=status.error,
        checked_at=status.checked_at,
        cooldown_until=None,
        cooldown_reason=None,
    )


def apply_cooldown_overlay(
    status: ProviderStatus,
    cooldown: Mapping[str, Any] | None,
) -> ProviderStatus:
    """Return a copy of ProviderStatus overlaid with live cooldown metadata."""
    copy = clone_status_without_cooldown(status)
    if cooldown:
        until = cooldown.get("until")
        reason = cooldown.get("reason")
        copy.cooldown_until = str(until) if until else None
        copy.cooldown_reason = str(reason) if reason else None
    return copy


class BaseProvider(ABC):
    """Abstract base adapter for a subscription AI CLI provider."""

    name: str = ""
    default_binary: str = ""
    extra_rate_limit_patterns: tuple[re.Pattern[str], ...] = ()

    def resolve_provider_config(
        self,
        config: ProviderConfig | RouterConfig | None,
    ) -> ProviderConfig:
        """Resolve ProviderConfig from either ProviderConfig, RouterConfig, or None."""
        if isinstance(config, ProviderConfig):
            return config
        if isinstance(config, RouterConfig):
            cfg = config.providers.get(self.name)
            if cfg is not None:
                return cfg
        return ProviderConfig(name=self.name, enabled=True, binary=self.default_binary)

    def resolve_binary(self, config: ProviderConfig | RouterConfig | None = None) -> str:
        """Return the configured CLI binary name or path for this provider."""
        provider_cfg = self.resolve_provider_config(config)
        return provider_cfg.binary.strip() or self.default_binary

    def find_binary(self, config: ProviderConfig | RouterConfig | None = None) -> str | None:
        """Locate the provider CLI executable on PATH or via explicit path."""
        binary = self.resolve_binary(config)
        if not binary:
            return None
        resolved = shutil.which(binary)
        if resolved:
            return resolved
        candidate = Path(binary).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None

    def make_error_status(
        self,
        error: str,
        *,
        installed: bool = False,
        authenticated: bool = False,
        now: datetime | None = None,
    ) -> ProviderStatus:
        """Build a standardized unhealthy ProviderStatus."""
        return ProviderStatus(
            provider=self.name,
            installed=installed,
            authenticated=authenticated,
            healthy=False,
            windows=[],
            error=error,
            checked_at=format_utc(now or utc_now()),
        )

    @abstractmethod
    def probe(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 10,
    ) -> ProviderStatus:
        """Read-only probe of local installation, login state, and quota windows."""

    def list_models(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 15,
    ) -> ProviderModelCatalog:
        """Read-only discovery of locally available models for this provider."""
        del config, timeout
        return ProviderModelCatalog(
            provider=self.name,
            models=[],
            source="none",
            checked_at=format_utc(utc_now()),
        )

    @abstractmethod
    def build_command(
        self,
        candidate: Candidate,
        args: Sequence[str] = (),
        *,
        config: ProviderConfig | RouterConfig | None = None,
    ) -> list[str]:
        """Build the CLI argv list to execute for the given candidate and user args."""

    def default_prompt_delivery(self) -> PromptDeliveryRule | None:
        """Return the default prompt delivery policy for this provider, if any."""
        return None

    def is_rate_limit_error(self, returncode: int, stdout: str, stderr: str) -> bool:
        """Return True when the CLI failed due to a rate limit or exhausted quota."""
        if returncode == 0:
            return False
        combined = f"{stdout or ''}\n{stderr or ''}"
        if not combined.strip():
            return returncode == 429
        patterns = DEFAULT_RATE_LIMIT_PATTERNS + self.extra_rate_limit_patterns
        return any(pattern.search(combined) for pattern in patterns)
