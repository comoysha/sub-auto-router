"""Sub Auto Router — deterministic local auto-router for subscription AI CLIs."""

from sub_auto_router.cli import main
from sub_auto_router.config import (
    EnvSettings,
    load_config,
    load_env_settings,
    save_config,
    validate_config,
)
from sub_auto_router.models import (
    AlertsConfig,
    Candidate,
    ProfileConfig,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouteDecision,
    RouteEvent,
    RouterConfig,
    SkipReason,
)
from sub_auto_router.router import pick_candidate, score_burn_first
from sub_auto_router.state import StateStore

__all__ = [
    "AlertsConfig",
    "Candidate",
    "EnvSettings",
    "ProfileConfig",
    "ProviderConfig",
    "ProviderStatus",
    "QuotaWindow",
    "RouteDecision",
    "RouteEvent",
    "RouterConfig",
    "SkipReason",
    "StateStore",
    "load_config",
    "load_env_settings",
    "main",
    "pick_candidate",
    "save_config",
    "score_burn_first",
    "validate_config",
]
