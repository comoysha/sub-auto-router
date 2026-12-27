from __future__ import annotations

import fnmatch
from typing import TYPE_CHECKING

from sub_auto_router.models import Candidate, PromptDeliveryRule, RouterConfig
from sub_auto_router.transports.base import PromptTransport, split_text_by_bytes
from sub_auto_router.transports.passthrough import PassthroughTransport
from sub_auto_router.transports.stream_json_chunked import (
    StreamJsonChunkedTransport,
    build_chunk_messages,
)

if TYPE_CHECKING:
    from sub_auto_router.providers.base import BaseProvider

TRANSPORTS: dict[str, PromptTransport] = {
    "passthrough": PassthroughTransport(),
    "stream_json_chunked": StreamJsonChunkedTransport(),
}


def register_transport(transport: PromptTransport) -> None:
    """Register or replace a prompt delivery transport plugin by name."""
    if not isinstance(transport, PromptTransport):
        raise TypeError(f"Expected PromptTransport instance, got {type(transport).__name__}")
    if not isinstance(transport.name, str) or not transport.name.strip():
        raise ValueError("Transport plugin must define a non-empty name")
    TRANSPORTS[transport.name] = transport


def get_transport(name: str) -> PromptTransport:
    """Look up a registered prompt delivery transport plugin by name."""
    transport = TRANSPORTS.get(name)
    if transport is None:
        raise KeyError(f"Unknown prompt delivery transport: {name!r}")
    return transport


def resolve_prompt_delivery(
    provider: BaseProvider | None,
    candidate: Candidate,
    config: RouterConfig | None,
) -> PromptDeliveryRule:
    """Resolve the effective PromptDeliveryRule for a candidate execution."""
    provider_cfg = (
        config.providers.get(provider.name)
        if config is not None and provider is not None
        else None
    )
    if provider_cfg is not None and provider_cfg.prompt_delivery is not None:
        rules = (
            (provider_cfg.prompt_delivery,)
            if isinstance(provider_cfg.prompt_delivery, PromptDeliveryRule)
            else provider_cfg.prompt_delivery
        )
        for rule in rules:
            if any(fnmatch.fnmatchcase(candidate.model, pat) for pat in rule.models):
                if not rule.enabled:
                    return PromptDeliveryRule(strategy="passthrough", enabled=False)
                return rule
        return PromptDeliveryRule(strategy="passthrough", enabled=True)

    default_rule = provider.default_prompt_delivery() if provider is not None else None
    if (
        default_rule is not None
        and default_rule.enabled
        and any(fnmatch.fnmatchcase(candidate.model, pat) for pat in default_rule.models)
    ):
        return default_rule

    return PromptDeliveryRule(strategy="passthrough", enabled=True)


__all__ = [
    "PassthroughTransport",
    "PromptTransport",
    "StreamJsonChunkedTransport",
    "TRANSPORTS",
    "build_chunk_messages",
    "get_transport",
    "register_transport",
    "resolve_prompt_delivery",
    "split_text_by_bytes",
]
