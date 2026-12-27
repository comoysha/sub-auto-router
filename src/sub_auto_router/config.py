from __future__ import annotations

import codecs
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from sub_auto_router.models import PromptDeliveryRule, RouterConfig
from sub_auto_router.transports import TRANSPORTS

ENV_CONFIG_PATH = "SUB_ROUTER_CONFIG"
DEFAULT_CONFIG_PATH = Path("~/.config/sub-auto-router/profiles.yaml")

SUPPORTED_CONFIG_VERSION = 1
VALID_STRATEGIES = frozenset({"fallback", "burn-first"})
VALID_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})


@dataclass
class EnvSettings:
    feishu_notify_webhook: str | None = None
    host: str = "127.0.0.1"
    port: int = 8787
    token: str | None = None

    def to_dict(self, *, redact_secrets: bool = True) -> dict[str, Any]:
        return {
            "feishu_notify_webhook": (
                "***" if (redact_secrets and self.feishu_notify_webhook) else self.feishu_notify_webhook
            ),
            "host": self.host,
            "port": self.port,
            "token": "***" if (redact_secrets and self.token) else self.token,
        }


def get_example_config_path() -> Path | None:
    """Locate the bundled read-only config/profiles.example.yaml if present."""
    candidates = [
        Path(__file__).resolve().parents[2] / "config" / "profiles.example.yaml",
        Path.cwd() / "config" / "profiles.example.yaml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def resolve_config_path(
    path: str | Path | None = None,
    *,
    fallback_to_example: bool = True,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Resolve the config file path and whether it is a read-only example fallback.

    Returns (resolved_path, is_example_fallback).
    """
    if path is not None:
        return Path(path).expanduser(), False

    environ = os.environ if env is None else env
    env_path = (environ.get(ENV_CONFIG_PATH) or "").strip()
    primary = Path(env_path).expanduser() if env_path else DEFAULT_CONFIG_PATH.expanduser()
    if primary.is_file():
        return primary, False

    if fallback_to_example:
        example = get_example_config_path()
        if example is not None:
            return example, True

    return primary, False


def resolve_writable_config_path(
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the destination path for writing user config (never falls back to example)."""
    if path is not None:
        return Path(path).expanduser()
    environ = os.environ if env is None else env
    env_path = (environ.get(ENV_CONFIG_PATH) or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def load_config(
    path: str | Path | None = None,
    *,
    fallback_to_example: bool = True,
    env: Mapping[str, str] | None = None,
) -> RouterConfig:
    """Load RouterConfig from YAML, falling back to config/profiles.example.yaml when allowed."""
    resolved, _ = resolve_config_path(
        path,
        fallback_to_example=fallback_to_example,
        env=env,
    )
    if not resolved.is_file():
        raise FileNotFoundError(f"Configuration file not found: {resolved}")

    raw_text = resolved.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text)
    if not isinstance(parsed, Mapping):
        raise ValueError(f"Configuration file must contain a YAML mapping: {resolved}")

    return RouterConfig.from_dict(parsed)


def save_config(
    config: RouterConfig,
    path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Atomically write RouterConfig to YAML and return the written path."""
    target = resolve_writable_config_path(path, env=env)
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = yaml.safe_dump(
        config.to_dict(),
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=".profiles-",
        suffix=".yaml.tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return target


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_prompt_delivery_rule(
    provider_key: str,
    label: str,
    rule: Any,
    errors: list[str],
) -> None:
    loc = f"Provider '{provider_key}' {label}"
    if not isinstance(rule, PromptDeliveryRule):
        errors.append(f"{loc} must be a PromptDeliveryRule")
        return

    if not isinstance(rule.strategy, str) or rule.strategy not in TRANSPORTS:
        errors.append(
            f"{loc}.strategy {rule.strategy!r} is unknown; "
            f"expected one of {sorted(TRANSPORTS)}"
        )

    if not isinstance(rule.enabled, bool):
        errors.append(f"{loc}.enabled must be a boolean (got {rule.enabled!r})")

    if not isinstance(rule.encoding, str) or not rule.encoding.strip():
        errors.append(f"{loc}.encoding must be a non-empty string (got {rule.encoding!r})")
    else:
        try:
            codecs.lookup(rule.encoding)
        except LookupError:
            errors.append(f"{loc}.encoding {rule.encoding!r} is not a recognized codec")

    if not isinstance(rule.models, tuple) or not rule.models:
        errors.append(f"{loc}.models must be a non-empty tuple of glob strings")
    else:
        for pat_idx, pat in enumerate(rule.models):
            if not isinstance(pat, str) or not pat.strip():
                errors.append(f"{loc}.models[{pat_idx}] must be a non-empty string")

    if rule.enabled is True and rule.strategy != "passthrough":
        max_valid = _is_positive_int(rule.max_input_bytes) and rule.max_input_bytes >= 1024  # type: ignore[operator]
        if not max_valid:
            errors.append(
                f"{loc}.max_input_bytes must be an integer >= 1024 "
                f"(got {rule.max_input_bytes!r})"
            )
        if rule.chunk_bytes is not None:
            if not _is_positive_int(rule.chunk_bytes) or rule.chunk_bytes < 1024:
                errors.append(
                    f"{loc}.chunk_bytes must be an integer >= 1024 "
                    f"(got {rule.chunk_bytes!r})"
                )
            elif max_valid and rule.chunk_bytes > rule.max_input_bytes:  # type: ignore[operator]
                errors.append(
                    f"{loc}.chunk_bytes ({rule.chunk_bytes}) must be <= "
                    f"max_input_bytes ({rule.max_input_bytes})"
                )


def validate_config(config: RouterConfig) -> list[str]:
    """Validate a RouterConfig and return a list of error messages (empty means valid)."""
    errors: list[str] = []

    if isinstance(config.version, bool) or config.version != SUPPORTED_CONFIG_VERSION:
        errors.append(
            f"Unsupported config version: {config.version!r} (expected {SUPPORTED_CONFIG_VERSION})"
        )

    if not isinstance(config.defaults, dict):
        errors.append("'defaults' must be a mapping")
    else:
        default_profile = config.defaults.get("profile")
        if default_profile is not None:
            if not isinstance(default_profile, str) or not default_profile.strip():
                errors.append("'defaults.profile' must be a non-empty string")
            elif default_profile not in config.profiles:
                errors.append(
                    f"'defaults.profile' references unknown profile '{default_profile}'"
                )

        default_reserve = config.defaults.get("reserve_pct")
        if default_reserve is not None:
            if not _is_number(default_reserve) or not (0.0 <= float(default_reserve) <= 100.0):
                errors.append("'defaults.reserve_pct' must be a number between 0 and 100")

        ttl = config.defaults.get("probe_cache_ttl_seconds")
        if ttl is not None:
            if not _is_number(ttl) or float(ttl) < 0:
                errors.append("'defaults.probe_cache_ttl_seconds' must be >= 0")

        cooldown = config.defaults.get("cooldown_seconds")
        if cooldown is not None:
            if not _is_number(cooldown) or float(cooldown) <= 0:
                errors.append("'defaults.cooldown_seconds' must be > 0")

    if not config.providers:
        errors.append("At least one provider must be configured in 'providers'")
    else:
        for key, provider in config.providers.items():
            if not key or not key.strip():
                errors.append("Provider name must be a non-empty string")
            if provider.name != key:
                errors.append(
                    f"Provider key '{key}' does not match provider.name '{provider.name}'"
                )
            if not _is_number(provider.reserve_pct) or not (0.0 <= float(provider.reserve_pct) <= 100.0):
                errors.append(
                    f"Provider '{key}' reserve_pct must be between 0 and 100 (got {provider.reserve_pct!r})"
                )
            if provider.prompt_delivery is not None:
                if isinstance(provider.prompt_delivery, PromptDeliveryRule):
                    _validate_prompt_delivery_rule(
                        key, "prompt_delivery", provider.prompt_delivery, errors
                    )
                elif isinstance(provider.prompt_delivery, tuple):
                    for rule_idx, rule in enumerate(provider.prompt_delivery):
                        _validate_prompt_delivery_rule(
                            key, f"prompt_delivery[{rule_idx}]", rule, errors
                        )
                else:
                    errors.append(
                        f"Provider '{key}' prompt_delivery must be a PromptDeliveryRule, "
                        "tuple of rules, or None"
                    )

    if not config.profiles:
        errors.append("At least one profile must be configured in 'profiles'")
    else:
        for key, profile in config.profiles.items():
            if not key or not key.strip():
                errors.append("Profile name must be a non-empty string")
            if profile.name != key:
                errors.append(
                    f"Profile key '{key}' does not match profile.name '{profile.name}'"
                )
            if profile.strategy not in VALID_STRATEGIES:
                errors.append(
                    f"Profile '{key}' has invalid strategy {profile.strategy!r}; "
                    f"expected one of {sorted(VALID_STRATEGIES)}"
                )
            if not profile.candidates:
                errors.append(f"Profile '{key}' must define at least one candidate")
            for idx, candidate in enumerate(profile.candidates):
                loc = f"Profile '{key}' candidate[{idx}]"
                if not candidate.provider or not candidate.provider.strip():
                    errors.append(f"{loc} must specify a non-empty provider")
                elif candidate.provider not in config.providers:
                    errors.append(
                        f"{loc} references unknown provider '{candidate.provider}'"
                    )
                if not candidate.model or not candidate.model.strip():
                    errors.append(f"{loc} must specify a non-empty model")
                if candidate.reasoning_effort is not None:
                    effort = candidate.reasoning_effort.strip() if isinstance(candidate.reasoning_effort, str) else ""
                    if not effort or effort not in VALID_REASONING_EFFORTS:
                        errors.append(
                            f"{loc} has invalid reasoning_effort {candidate.reasoning_effort!r}; "
                            f"expected one of {sorted(VALID_REASONING_EFFORTS)}"
                        )
                if not isinstance(candidate.extra_args, tuple):
                    errors.append(f"{loc} extra_args must be a tuple of strings")
                else:
                    for arg_idx, arg in enumerate(candidate.extra_args):
                        if not isinstance(arg, str) or not arg:
                            errors.append(
                                f"{loc} extra_args[{arg_idx}] must be a non-empty string"
                            )

    if not _is_number(config.alerts.warn_remaining_pct) or not (
        0.0 <= float(config.alerts.warn_remaining_pct) <= 100.0
    ):
        errors.append(
            f"'alerts.warn_remaining_pct' must be between 0 and 100 (got {config.alerts.warn_remaining_pct!r})"
        )
    if isinstance(config.alerts.dedup_seconds, bool) or not isinstance(config.alerts.dedup_seconds, int) or config.alerts.dedup_seconds < 0:
        errors.append(
            f"'alerts.dedup_seconds' must be a non-negative integer (got {config.alerts.dedup_seconds!r})"
        )

    return errors


def load_env_settings(env: Mapping[str, str] | None = None) -> EnvSettings:
    """Load runtime environment settings for notifications and local HTTP server."""
    environ = os.environ if env is None else env

    webhook_raw = (environ.get("FEISHU_NOTIFY_WEBHOOK") or "").strip()
    host_raw = (environ.get("SUB_ROUTER_HOST") or "").strip()
    port_raw = (environ.get("SUB_ROUTER_PORT") or "").strip()
    token_raw = (environ.get("SUB_ROUTER_TOKEN") or "").strip()

    port = 8787
    if port_raw:
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValueError(f"SUB_ROUTER_PORT must be an integer, got {port_raw!r}") from exc
        if not (1 <= port <= 65535):
            raise ValueError(f"SUB_ROUTER_PORT must be between 1 and 65535, got {port}")

    return EnvSettings(
        feishu_notify_webhook=webhook_raw or None,
        host=host_raw or "127.0.0.1",
        port=port,
        token=token_raw or None,
    )
