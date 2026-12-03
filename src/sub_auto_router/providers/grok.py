from __future__ import annotations

import re
from typing import Sequence

from sub_auto_router.models import (
    Candidate,
    ProviderConfig,
    ProviderStatus,
    RouterConfig,
    format_utc,
    utc_now,
)
from sub_auto_router.providers.base import BaseProvider


class GrokProvider(BaseProvider):
    """Adapter for Grok Build CLI (relies on runtime 429/rate-limit cooldowns)."""

    name = "grok"
    default_binary = "grok"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_exceeded", re.IGNORECASE),
        re.compile(r"monthly\s+spending\s+limit", re.IGNORECASE),
    )

    def probe(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 10,
    ) -> ProviderStatus:
        del timeout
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
            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=True,
                healthy=True,
                windows=[],
                error=None,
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
