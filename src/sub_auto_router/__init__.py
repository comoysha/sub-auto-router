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
from sub_auto_router.providers import PROVIDERS, BaseProvider, get_provider, probe_all
from sub_auto_router.router import pick_candidate, score_burn_first
from sub_auto_router.runner import ExecutionResult, RunAttempt, RunResult, run_profile
from sub_auto_router.state import StateStore

__all__ = [
    "AlertsConfig",
    "BaseProvider",
    "Candidate",
    "EnvSettings",
    "ExecutionResult",
    "PROVIDERS",
    "ProfileConfig",
    "ProviderConfig",
    "ProviderStatus",
    "QuotaWindow",
    "RouteDecision",
    "RouteEvent",
    "RouterConfig",
    "RunAttempt",
    "RunResult",
    "SkipReason",
    "StateStore",
    "get_provider",
    "load_config",
    "load_env_settings",
    "main",
    "pick_candidate",
    "probe_all",
    "run_profile",
    "save_config",
    "score_burn_first",
    "validate_config",
]
