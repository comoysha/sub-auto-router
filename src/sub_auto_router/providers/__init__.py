from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Mapping, Sequence

from sub_auto_router.models import (
    ProviderStatus,
    RouterConfig,
    format_utc,
    parse_utc,
    utc_now,
)
from sub_auto_router.providers.antigravity import AntigravityProvider
from sub_auto_router.providers.base import (
    BaseProvider,
    apply_cooldown_overlay,
    clone_status_without_cooldown,
)
from sub_auto_router.providers.claude import ClaudeProvider
from sub_auto_router.providers.codex import CodexProvider
from sub_auto_router.providers.grok import GrokProvider
from sub_auto_router.providers.kimi import KimiProvider
from sub_auto_router.state import StateStore

PROVIDERS: dict[str, BaseProvider] = {
    "codex": CodexProvider(),
    "kimi": KimiProvider(),
    "grok": GrokProvider(),
    "antigravity": AntigravityProvider(),
    "claude": ClaudeProvider(),
}


def get_provider(
    name: str,
    providers: Mapping[str, BaseProvider] | None = None,
) -> BaseProvider | None:
    """Look up a registered provider adapter by name."""
    registry = PROVIDERS if providers is None else providers
    return registry.get(name)


def probe_all(
    config: RouterConfig,
    state_store: StateStore | None = None,
    refresh: bool = False,
    provider_names: Sequence[str] | None = None,
    *,
    timeout: float = 30.0,
    now: datetime | None = None,
    providers: Mapping[str, BaseProvider] | None = None,
) -> dict[str, ProviderStatus]:
    """Probe providers with cache TTL and live cooldown overlay from StateStore.

    Each provider probe is isolated: any unexpected exception is converted into
    an unhealthy ProviderStatus without affecting other providers.
    """
    registry = PROVIDERS if providers is None else providers
    current = utc_now() if now is None else (parse_utc(now) or utc_now())

    if provider_names is not None:
        targets = list(dict.fromkeys(str(name) for name in provider_names if str(name).strip()))
    elif config.providers:
        targets = list(config.providers.keys())
    else:
        targets = list(registry.keys())

    ttl_raw = config.defaults.get("probe_cache_ttl_seconds", 60)
    try:
        ttl_seconds = float(ttl_raw)
    except (TypeError, ValueError):
        ttl_seconds = 60.0

    active_cooldowns = (
        state_store.get_active_cooldowns(now=current) if state_store is not None else {}
    )

    resolved: dict[str, ProviderStatus] = {}
    to_probe: list[tuple[str, BaseProvider]] = []
    for name in targets:
        provider = registry.get(name)
        if provider is None:
            status = ProviderStatus(
                provider=name,
                installed=False,
                authenticated=False,
                healthy=False,
                windows=[],
                error=f"Unknown provider: {name}",
                checked_at=format_utc(current),
            )
            resolved[name] = apply_cooldown_overlay(status, active_cooldowns.get(name))
            continue

        cached: ProviderStatus | None = None
        if not refresh and state_store is not None and ttl_seconds > 0:
            cached = state_store.get_cached_status(name, ttl_seconds, now=current)

        if cached is not None:
            resolved[name] = apply_cooldown_overlay(cached, active_cooldowns.get(name))
            continue

        to_probe.append((name, provider))

    def _run_one(item: tuple[str, BaseProvider]) -> tuple[str, ProviderStatus]:
        name, provider = item
        provider_cfg = config.providers.get(name)
        try:
            probed = provider.probe(provider_cfg, timeout=timeout)
            if not isinstance(probed, ProviderStatus):
                raise TypeError(
                    f"Provider '{name}' returned invalid status type {type(probed).__name__}"
                )
        except Exception as exc:
            probed = ProviderStatus(
                provider=name,
                installed=False,
                authenticated=False,
                healthy=False,
                windows=[],
                error=f"{type(exc).__name__}: {exc}",
                checked_at=format_utc(current),
            )
        if not probed.checked_at:
            probed.checked_at = format_utc(current)
        return name, clone_status_without_cooldown(probed)

    if len(to_probe) == 1:
        probed_items = [_run_one(to_probe[0])]
    elif len(to_probe) > 1:
        with ThreadPoolExecutor(max_workers=len(to_probe)) as pool:
            probed_items = list(pool.map(_run_one, to_probe))
    else:
        probed_items = []

    for name, clean_status in probed_items:
        if state_store is not None:
            state_store.save_status(clean_status)
        resolved[name] = apply_cooldown_overlay(clean_status, active_cooldowns.get(name))

    return {name: resolved[name] for name in targets}


__all__ = [
    "AntigravityProvider",
    "BaseProvider",
    "ClaudeProvider",
    "CodexProvider",
    "GrokProvider",
    "KimiProvider",
    "PROVIDERS",
    "get_provider",
    "probe_all",
]
