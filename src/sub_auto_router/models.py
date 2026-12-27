from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def format_utc(dt: datetime | None = None) -> str:
    """Format a datetime as an ISO-8601 UTC string ending with 'Z'."""
    value = utc_now() if dt is None else dt
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str | datetime | None) -> datetime | None:
    """Parse an ISO-8601 string or datetime into a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass
class ModelOption:
    id: str
    label: str = ""
    description: str = ""
    efforts: tuple[str, ...] = ()
    is_alias: bool = False
    is_default: bool = False
    disabled: bool = False
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label or self.id,
            "description": self.description,
            "efforts": list(self.efforts),
            "is_alias": bool(self.is_alias),
            "is_default": bool(self.is_default),
            "disabled": bool(self.disabled),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelOption:
        raw_efforts = data.get("efforts") or ()
        efforts = tuple(str(e).strip() for e in raw_efforts if str(e).strip())
        return cls(
            id=str(data["id"]),
            label=str(data.get("label") or data["id"]),
            description=str(data.get("description") or ""),
            efforts=efforts,
            is_alias=bool(data.get("is_alias", False)),
            is_default=bool(data.get("is_default", False)),
            disabled=bool(data.get("disabled", False)),
            source=str(data.get("source") or ""),
        )


@dataclass
class ProviderModelCatalog:
    provider: str
    models: list[ModelOption] = field(default_factory=list)
    source: str = ""
    checked_at: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "models": [m.to_dict() for m in self.models],
            "source": self.source,
            "checked_at": self.checked_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProviderModelCatalog:
        raw_models = data.get("models") or []
        models = [
            m if isinstance(m, ModelOption) else ModelOption.from_dict(m)
            for m in raw_models
            if isinstance(m, (ModelOption, Mapping)) and (isinstance(m, ModelOption) or m.get("id"))
        ]
        error = data.get("error")
        checked_at = data.get("checked_at")
        return cls(
            provider=str(data["provider"]),
            models=models,
            source=str(data.get("source") or ""),
            checked_at=str(checked_at) if checked_at is not None else None,
            error=str(error) if error is not None else None,
        )


@dataclass
class QuotaWindow:
    name: str
    remaining_pct: float
    resets_at: str | None = None
    window_seconds: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "remaining_pct": float(self.remaining_pct),
            "resets_at": self.resets_at,
            "window_seconds": self.window_seconds,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QuotaWindow:
        resets_at = data.get("resets_at")
        window_seconds = data.get("window_seconds")
        return cls(
            name=str(data["name"]),
            remaining_pct=float(data["remaining_pct"]),
            resets_at=str(resets_at) if resets_at is not None else None,
            window_seconds=int(window_seconds) if window_seconds is not None else None,
        )


@dataclass
class ProviderStatus:
    provider: str
    installed: bool = False
    authenticated: bool = False
    healthy: bool = False
    windows: list[QuotaWindow] = field(default_factory=list)
    error: str | None = None
    checked_at: str | None = None
    cooldown_until: str | None = None
    cooldown_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "installed": bool(self.installed),
            "authenticated": bool(self.authenticated),
            "healthy": bool(self.healthy),
            "windows": [w.to_dict() for w in self.windows],
            "error": self.error,
            "checked_at": self.checked_at,
            "cooldown_until": self.cooldown_until,
            "cooldown_reason": self.cooldown_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProviderStatus:
        raw_windows = data.get("windows") or []
        windows = [
            w if isinstance(w, QuotaWindow) else QuotaWindow.from_dict(w)
            for w in raw_windows
        ]
        error = data.get("error")
        checked_at = data.get("checked_at")
        cooldown_until = data.get("cooldown_until")
        cooldown_reason = data.get("cooldown_reason")
        return cls(
            provider=str(data["provider"]),
            installed=bool(data.get("installed", False)),
            authenticated=bool(data.get("authenticated", False)),
            healthy=bool(data.get("healthy", False)),
            windows=windows,
            error=str(error) if error is not None else None,
            checked_at=str(checked_at) if checked_at is not None else None,
            cooldown_until=str(cooldown_until) if cooldown_until is not None else None,
            cooldown_reason=str(cooldown_reason) if cooldown_reason is not None else None,
        )


@dataclass
class Candidate:
    provider: str
    model: str
    reasoning_effort: str | None = None
    extra_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.extra_args is None:
            self.extra_args = ()
        elif isinstance(self.extra_args, str):
            self.extra_args = (self.extra_args,)
        elif not isinstance(self.extra_args, tuple):
            self.extra_args = tuple(self.extra_args)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
        }
        if self.reasoning_effort is not None:
            data["reasoning_effort"] = self.reasoning_effort
        if self.extra_args:
            data["extra_args"] = list(self.extra_args)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Candidate:
        raw_effort = data.get("reasoning_effort")
        raw_extra_args = data.get("extra_args")
        if raw_extra_args is None:
            extra_args: tuple[str, ...] = ()
        elif isinstance(raw_extra_args, (list, tuple)):
            extra_args = tuple(raw_extra_args)
        else:
            raise ValueError("Candidate.extra_args must be a list of strings")
        return cls(
            provider=str(data.get("provider", "")),
            model=str(data.get("model", "")),
            reasoning_effort=str(raw_effort) if raw_effort is not None else None,
            extra_args=extra_args,
        )


@dataclass
class ProfileConfig:
    name: str
    strategy: str
    candidates: list[Candidate] = field(default_factory=list)
    description: str = ""

    def to_dict(self, *, include_name: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if include_name:
            data["name"] = self.name
        data["strategy"] = self.strategy
        if self.description:
            data["description"] = self.description
        data["candidates"] = [c.to_dict() for c in self.candidates]
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, name: str | None = None) -> ProfileConfig:
        profile_name = name if name is not None else str(data.get("name", ""))
        raw_candidates = data.get("candidates") or []
        if not isinstance(raw_candidates, list):
            raise ValueError(f"Profile '{profile_name}' candidates must be a list")
        candidates = [
            c if isinstance(c, Candidate) else Candidate.from_dict(c)
            for c in raw_candidates
        ]
        return cls(
            name=profile_name,
            strategy=str(data.get("strategy", "")),
            candidates=candidates,
            description=str(data.get("description", "") or ""),
        )


@dataclass
class PromptDeliveryRule:
    strategy: str = "passthrough"
    enabled: bool = True
    encoding: str = "utf-8"
    max_input_bytes: int | None = None
    chunk_bytes: int | None = None
    models: tuple[str, ...] = ("*",)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "strategy": self.strategy,
            "enabled": bool(self.enabled),
            "encoding": self.encoding,
            "models": list(self.models),
        }
        if self.max_input_bytes is not None:
            data["max_input_bytes"] = self.max_input_bytes
        if self.chunk_bytes is not None:
            data["chunk_bytes"] = self.chunk_bytes
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PromptDeliveryRule:
        if not isinstance(data, Mapping):
            raise ValueError("prompt_delivery rule must be a mapping")
        raw_strategy = data.get("strategy", "passthrough")
        if not isinstance(raw_strategy, str):
            raise ValueError("prompt_delivery.strategy must be a string")
        raw_enabled = data.get("enabled", True)
        if not isinstance(raw_enabled, bool):
            raise ValueError("prompt_delivery.enabled must be a boolean")
        raw_encoding = data.get("encoding", "utf-8")
        if not isinstance(raw_encoding, str):
            raise ValueError("prompt_delivery.encoding must be a string")
        raw_models = data.get("models")
        if raw_models is None:
            models: tuple[str, ...] = ("*",)
        elif isinstance(raw_models, (list, tuple)):
            if not raw_models:
                raise ValueError("prompt_delivery.models must be a non-empty list of strings")
            for item in raw_models:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("prompt_delivery.models entries must be non-empty strings")
            models = tuple(item for item in raw_models)
        else:
            raise ValueError("prompt_delivery.models must be a non-empty list of strings")
        return cls(
            strategy=raw_strategy,
            enabled=raw_enabled,
            encoding=raw_encoding,
            max_input_bytes=data.get("max_input_bytes"),
            chunk_bytes=data.get("chunk_bytes"),
            models=models,
        )


@dataclass
class ProviderConfig:
    name: str
    enabled: bool = True
    binary: str = ""
    reserve_pct: float = 5.0
    prompt_delivery: PromptDeliveryRule | tuple[PromptDeliveryRule, ...] | None = None

    def to_dict(self, *, include_name: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if include_name:
            data["name"] = self.name
        data["enabled"] = bool(self.enabled)
        data["binary"] = self.binary
        data["reserve_pct"] = float(self.reserve_pct)
        if self.prompt_delivery is not None:
            if isinstance(self.prompt_delivery, PromptDeliveryRule):
                data["prompt_delivery"] = self.prompt_delivery.to_dict()
            else:
                data["prompt_delivery"] = [rule.to_dict() for rule in self.prompt_delivery]
        return data

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        name: str | None = None,
        default_reserve_pct: float = 5.0,
    ) -> ProviderConfig:
        provider_name = name if name is not None else str(data.get("name", ""))
        reserve_raw = data.get("reserve_pct", default_reserve_pct)
        raw_delivery = data.get("prompt_delivery")
        prompt_delivery: PromptDeliveryRule | tuple[PromptDeliveryRule, ...] | None
        if raw_delivery is None:
            prompt_delivery = None
        elif isinstance(raw_delivery, PromptDeliveryRule):
            prompt_delivery = raw_delivery
        elif isinstance(raw_delivery, Mapping):
            prompt_delivery = PromptDeliveryRule.from_dict(raw_delivery)
        elif isinstance(raw_delivery, (list, tuple)):
            rules: list[PromptDeliveryRule] = []
            for item in raw_delivery:
                if isinstance(item, PromptDeliveryRule):
                    rules.append(item)
                elif isinstance(item, Mapping):
                    rules.append(PromptDeliveryRule.from_dict(item))
                else:
                    raise ValueError(
                        f"Provider '{provider_name}' prompt_delivery entries must be mappings"
                    )
            prompt_delivery = tuple(rules)
        else:
            raise ValueError(
                f"Provider '{provider_name}' prompt_delivery must be a mapping, list, or null"
            )
        return cls(
            name=provider_name,
            enabled=bool(data.get("enabled", True)),
            binary=str(data.get("binary", "") or ""),
            reserve_pct=float(reserve_raw),
            prompt_delivery=prompt_delivery,
        )


@dataclass
class AlertsConfig:
    feishu_enabled: bool = False
    warn_remaining_pct: float = 15.0
    notify_on_failover: bool = True
    dedup_seconds: int = 1800

    def to_dict(self) -> dict[str, Any]:
        return {
            "feishu_enabled": bool(self.feishu_enabled),
            "warn_remaining_pct": float(self.warn_remaining_pct),
            "notify_on_failover": bool(self.notify_on_failover),
            "dedup_seconds": int(self.dedup_seconds),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> AlertsConfig:
        if not data:
            return cls()
        return cls(
            feishu_enabled=bool(data.get("feishu_enabled", False)),
            warn_remaining_pct=float(data.get("warn_remaining_pct", 15.0)),
            notify_on_failover=bool(data.get("notify_on_failover", True)),
            dedup_seconds=int(data.get("dedup_seconds", 1800)),
        )


@dataclass
class RouterConfig:
    version: int = 1
    defaults: dict[str, Any] = field(default_factory=dict)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    profiles: dict[str, ProfileConfig] = field(default_factory=dict)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": int(self.version),
            "defaults": dict(self.defaults),
            "providers": {
                key: provider.to_dict(include_name=False)
                for key, provider in self.providers.items()
            },
            "profiles": {
                key: profile.to_dict(include_name=False)
                for key, profile in self.profiles.items()
            },
            "alerts": self.alerts.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RouterConfig:
        defaults = dict(data.get("defaults") or {})
        default_reserve = float(defaults.get("reserve_pct", 5.0))

        raw_providers = data.get("providers") or {}
        if not isinstance(raw_providers, Mapping):
            raise ValueError("Config 'providers' must be a mapping")
        providers: dict[str, ProviderConfig] = {}
        for name, cfg in raw_providers.items():
            if isinstance(cfg, ProviderConfig):
                providers[str(name)] = cfg
            elif isinstance(cfg, Mapping):
                providers[str(name)] = ProviderConfig.from_dict(
                    cfg, name=str(name), default_reserve_pct=default_reserve
                )
            else:
                raise ValueError(f"Provider '{name}' config must be a mapping")

        raw_profiles = data.get("profiles") or {}
        if not isinstance(raw_profiles, Mapping):
            raise ValueError("Config 'profiles' must be a mapping")
        profiles: dict[str, ProfileConfig] = {}
        for name, cfg in raw_profiles.items():
            if isinstance(cfg, ProfileConfig):
                profiles[str(name)] = cfg
            elif isinstance(cfg, Mapping):
                profiles[str(name)] = ProfileConfig.from_dict(cfg, name=str(name))
            else:
                raise ValueError(f"Profile '{name}' config must be a mapping")

        raw_alerts = data.get("alerts")
        if isinstance(raw_alerts, AlertsConfig):
            alerts = raw_alerts
        elif raw_alerts is None or isinstance(raw_alerts, Mapping):
            alerts = AlertsConfig.from_dict(raw_alerts)
        else:
            raise ValueError("Config 'alerts' must be a mapping")

        return cls(
            version=int(data.get("version", 1)),
            defaults=defaults,
            providers=providers,
            profiles=profiles,
            alerts=alerts,
        )


@dataclass
class SkipReason:
    provider: str
    model: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkipReason:
        return cls(
            provider=str(data["provider"]),
            model=str(data["model"]),
            reason=str(data["reason"]),
        )


@dataclass
class RouteDecision:
    profile: str
    strategy: str
    selected: Candidate | None
    skipped: list[SkipReason] = field(default_factory=list)
    decided_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "strategy": self.strategy,
            "selected": self.selected.to_dict() if self.selected is not None else None,
            "skipped": [item.to_dict() for item in self.skipped],
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RouteDecision:
        raw_selected = data.get("selected")
        selected: Candidate | None
        if raw_selected is None:
            selected = None
        elif isinstance(raw_selected, Candidate):
            selected = raw_selected
        else:
            selected = Candidate.from_dict(raw_selected)
        raw_skipped = data.get("skipped") or []
        skipped = [
            item if isinstance(item, SkipReason) else SkipReason.from_dict(item)
            for item in raw_skipped
        ]
        return cls(
            profile=str(data["profile"]),
            strategy=str(data["strategy"]),
            selected=selected,
            skipped=skipped,
            decided_at=str(data.get("decided_at", "")),
        )


@dataclass
class RouteEvent:
    timestamp: str
    kind: str
    profile: str = ""
    provider: str = ""
    model: str = ""
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "kind": self.kind,
            "profile": self.profile,
            "provider": self.provider,
            "model": self.model,
            "reason": self.reason,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RouteEvent:
        details = data.get("details")
        return cls(
            timestamp=str(data["timestamp"]),
            kind=str(data["kind"]),
            profile=str(data.get("profile", "") or ""),
            provider=str(data.get("provider", "") or ""),
            model=str(data.get("model", "") or ""),
            reason=str(data.get("reason", "") or ""),
            details=dict(details) if isinstance(details, Mapping) else {},
        )
