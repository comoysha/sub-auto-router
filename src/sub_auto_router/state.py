from __future__ import annotations

import json
import fcntl
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from sub_auto_router.models import (
    ProviderModelCatalog,
    ProviderStatus,
    RouteEvent,
    format_utc,
    parse_utc,
    utc_now,
)

ENV_STATE_DIR = "SUB_ROUTER_STATE_DIR"
DEFAULT_STATE_DIR = Path("~/.local/state/sub-auto-router")


def resolve_state_dir(
    state_dir: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser()
    environ = os.environ if env is None else env
    env_dir = (environ.get(ENV_STATE_DIR) or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return DEFAULT_STATE_DIR.expanduser()


class StateStore:
    """File-backed deterministic runtime state store for cooldowns, probe cache, and events."""

    def __init__(
        self,
        state_dir: str | Path | None = None,
        *,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.state_dir = resolve_state_dir(state_dir, env=env)
        self.cooldowns_path = self.state_dir / "cooldowns.json"
        self.status_cache_path = self.state_dir / "status_cache.json"
        self.models_cache_path = self.state_dir / "models_cache.json"
        self.events_path = self.state_dir / "events.jsonl"

    def _ensure_dir(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def locked(self, name: str):
        self._ensure_dir()
        with (self.state_dir / f".{name}.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _read_json_dict(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _write_json_atomic(self, path: Path, payload: Mapping[str, Any]) -> None:
        self._ensure_dir()
        serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(self.state_dir),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_path, path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    # ------------------------------------------------------------------
    # Cooldown circuit breaker
    # ------------------------------------------------------------------

    def set_cooldown(
        self,
        provider: str,
        seconds: float | int,
        reason: str = "",
        *,
        now: datetime | None = None,
        keep_longer: bool = False,
    ) -> dict[str, Any]:
        provider_key = provider.strip()
        if not provider_key:
            raise ValueError("Provider name must be non-empty")
        if isinstance(seconds, bool) or seconds <= 0:
            raise ValueError(f"Cooldown seconds must be > 0, got {seconds!r}")

        current = utc_now() if now is None else (parse_utc(now) or utc_now())
        until = current + timedelta(seconds=float(seconds))

        record = {
            "provider": provider_key,
            "until": format_utc(until),
            "reason": reason,
            "set_at": format_utc(current),
        }
        with self.locked("cooldowns"):
            cooldowns = self._prune_cooldowns(self._read_json_dict(self.cooldowns_path), current)
            existing = cooldowns.get(provider_key)
            if keep_longer and existing and existing["until"] > record["until"]:
                return dict(existing)
            cooldowns[provider_key] = record
            self._write_json_atomic(self.cooldowns_path, cooldowns)
        return dict(record)

    def clear_cooldown(self, provider: str) -> bool:
        provider_key = provider.strip()
        if not provider_key:
            return False
        with self.locked("cooldowns"):
            cooldowns = self._read_json_dict(self.cooldowns_path)
            if provider_key not in cooldowns:
                return False
            del cooldowns[provider_key]
            self._write_json_atomic(self.cooldowns_path, cooldowns)
        return True

    def _prune_cooldowns(
        self,
        raw: Mapping[str, Any],
        current: datetime,
    ) -> dict[str, dict[str, Any]]:
        active: dict[str, dict[str, Any]] = {}
        for provider, entry in raw.items():
            if not isinstance(entry, Mapping):
                continue
            until_dt = parse_utc(entry.get("until"))
            if until_dt is None or until_dt <= current:
                continue
            active[str(provider)] = {
                "provider": str(entry.get("provider", provider)),
                "until": format_utc(until_dt),
                "reason": str(entry.get("reason", "") or ""),
                "set_at": str(entry.get("set_at", "") or ""),
            }
        return active

    def get_active_cooldowns(
        self,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        current = utc_now() if now is None else (parse_utc(now) or utc_now())
        active = self._prune_cooldowns(self._read_json_dict(self.cooldowns_path), current)
        result: dict[str, dict[str, Any]] = {}
        for provider, entry in active.items():
            until_dt = parse_utc(entry["until"])
            remaining = max(0, int((until_dt - current).total_seconds())) if until_dt else 0
            item = dict(entry)
            item["remaining_seconds"] = remaining
            result[provider] = item
        return result

    def is_in_cooldown(
        self,
        provider: str,
        now: datetime | None = None,
    ) -> bool:
        return provider in self.get_active_cooldowns(now=now)

    def get_cooldown(
        self,
        provider: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        return self.get_active_cooldowns(now=now).get(provider)

    # ------------------------------------------------------------------
    # Probe status cache
    # ------------------------------------------------------------------

    def save_status(self, status: ProviderStatus) -> None:
        payload = status.to_dict()
        if not payload.get("checked_at"):
            payload["checked_at"] = format_utc()
        with self.locked("status_cache"):
            cache = self._read_json_dict(self.status_cache_path)
            cache[status.provider] = payload
            self._write_json_atomic(self.status_cache_path, cache)

    def get_cached_status(
        self,
        provider: str,
        ttl_seconds: float | int,
        now: datetime | None = None,
    ) -> ProviderStatus | None:
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            return None
        cache = self._read_json_dict(self.status_cache_path)
        entry = cache.get(provider)
        if not isinstance(entry, Mapping):
            return None
        checked_at = parse_utc(entry.get("checked_at"))
        if checked_at is None:
            return None
        current = utc_now() if now is None else (parse_utc(now) or utc_now())
        age_seconds = (current - checked_at).total_seconds()
        if age_seconds > float(ttl_seconds):
            return None
        return ProviderStatus.from_dict(entry)

    # ------------------------------------------------------------------
    # Discovered model catalog cache
    # ------------------------------------------------------------------

    def save_models(self, catalog: ProviderModelCatalog) -> None:
        payload = catalog.to_dict()
        if not payload.get("checked_at"):
            payload["checked_at"] = format_utc()
        with self.locked("models_cache"):
            cache = self._read_json_dict(self.models_cache_path)
            cache[catalog.provider] = payload
            self._write_json_atomic(self.models_cache_path, cache)

    def get_cached_models(
        self,
        provider: str,
        ttl_seconds: float | int,
        now: datetime | None = None,
    ) -> ProviderModelCatalog | None:
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            return None
        cache = self._read_json_dict(self.models_cache_path)
        entry = cache.get(provider)
        if not isinstance(entry, Mapping):
            return None
        checked_at = parse_utc(entry.get("checked_at"))
        if checked_at is None:
            return None
        current = utc_now() if now is None else (parse_utc(now) or utc_now())
        age_seconds = (current - checked_at).total_seconds()
        if age_seconds > float(ttl_seconds):
            return None
        return ProviderModelCatalog.from_dict(entry)

    # ------------------------------------------------------------------
    # Event log (JSONL)
    # ------------------------------------------------------------------

    def append_event(self, event: RouteEvent) -> None:
        line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        with self.locked("events"), self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def list_events(self, limit: int = 50, *, newest_first: bool = True) -> list[RouteEvent]:
        if limit <= 0 or not self.events_path.is_file():
            return []
        events: list[RouteEvent] = []
        with self.events_path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, Mapping) and "timestamp" in data and "kind" in data:
                    events.append(RouteEvent.from_dict(data))
        selected = events[-limit:]
        if newest_first:
            selected.reverse()
        return selected
