from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sub_auto_router.models import (
    Candidate,
    ModelOption,
    ProviderConfig,
    ProviderModelCatalog,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
    parse_utc,
    utc_now,
)
from sub_auto_router.providers.base import (
    BaseProvider,
    clamp_pct,
    parse_reset_timestamp,
)

MAX_SESSION_FILES = 40


def _window_name_and_seconds(
    key: str,
    window_minutes: int | None,
) -> tuple[str, int | None]:
    if window_minutes is None or window_minutes <= 0:
        return key, None
    if window_minutes == 300:
        return "5h", 300 * 60
    if window_minutes == 10080:
        return "7d", 10080 * 60
    if window_minutes >= 1440 and window_minutes % 1440 == 0:
        return f"{window_minutes // 1440}d", window_minutes * 60
    if window_minutes >= 60 and window_minutes % 60 == 0:
        return f"{window_minutes // 60}h", window_minutes * 60
    return f"{window_minutes}m", window_minutes * 60


AppServerFn = Callable[[str, float], Mapping[str, Any] | None]


def _read_rpc_response(
    proc: subprocess.Popen[str],
    wanted_id: int,
    timeout: float,
) -> Mapping[str, Any]:
    if proc.stdout is None:
        raise RuntimeError("Codex app-server stdout unavailable")
    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            ready = selector.select(max(0.0, deadline - time.monotonic()))
            if not ready:
                break
            line = proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, Mapping) and msg.get("id") == wanted_id:
                return msg
    finally:
        selector.close()
    raise TimeoutError("Codex app-server timed out")


def _query_codex_app_server(binary_path: str, timeout: float = 8.0) -> Mapping[str, Any] | None:
    """Query official `codex app-server --stdio` for live account rate limits (READ ONLY)."""
    rpc_timeout = min(max(2.0, float(timeout)), 10.0)
    proc = subprocess.Popen(
        [binary_path, "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )
    try:
        assert proc.stdin is not None
        init = {
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {
                    "name": "sub-auto-router",
                    "title": "Sub Auto Router",
                    "version": "0.1.0",
                },
                "capabilities": {},
            },
        }
        proc.stdin.write(json.dumps(init) + "\n")
        proc.stdin.flush()
        init_resp = _read_rpc_response(proc, 1, rpc_timeout)
        if init_resp.get("error"):
            return None

        proc.stdin.write(json.dumps({"method": "initialized", "params": {}}) + "\n")
        proc.stdin.write(
            json.dumps({"method": "account/rateLimits/read", "id": 2, "params": {}}) + "\n"
        )
        proc.stdin.flush()
        resp = _read_rpc_response(proc, 2, rpc_timeout)
        result = resp.get("result")
        if not isinstance(result, Mapping):
            return None

        bucket = result.get("rateLimits")
        if not isinstance(bucket, Mapping):
            buckets = result.get("rateLimitsByLimitId")
            if isinstance(buckets, Mapping):
                bucket = next(
                    (
                        b
                        for b in buckets.values()
                        if isinstance(b, Mapping)
                        and isinstance(b.get("secondary"), Mapping)
                        and b["secondary"].get("windowDurationMins") == 10080
                    ),
                    None,
                )
                bucket = bucket or next(
                    (b for b in buckets.values() if isinstance(b, Mapping)),
                    None,
                )
        return bucket if isinstance(bucket, Mapping) else None
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def _parse_rate_limits(limits: Mapping[str, Any]) -> list[QuotaWindow]:
    windows: list[QuotaWindow] = []
    for key in ("primary", "secondary"):
        block = limits.get(key)
        if not isinstance(block, Mapping):
            continue
        used_raw = block.get("used_percent")
        if used_raw is None:
            used_raw = block.get("usedPercent")
        if used_raw is None or isinstance(used_raw, bool):
            continue
        try:
            used_pct = float(used_raw)
        except (TypeError, ValueError):
            continue

        minutes_raw = block.get("window_minutes")
        if minutes_raw is None:
            minutes_raw = block.get("windowDurationMins")
        window_minutes: int | None = None
        if minutes_raw is not None and not isinstance(minutes_raw, bool):
            try:
                window_minutes = int(minutes_raw)
            except (TypeError, ValueError):
                window_minutes = None

        name, window_seconds = _window_name_and_seconds(key, window_minutes)
        reset_raw = block.get("resets_at")
        if reset_raw is None:
            reset_raw = block.get("resetsAt")
        resets_at = parse_reset_timestamp(reset_raw)

        windows.append(
            QuotaWindow(
                name=name,
                remaining_pct=clamp_pct(100.0 - used_pct),
                resets_at=resets_at,
                window_seconds=window_seconds,
            )
        )
    return windows


def _event_timestamp(value: Any) -> float:
    dt = parse_utc(value)
    if dt is not None:
        return dt.timestamp()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        return val / 1000.0 if val > 1e12 else val
    return 0.0


class CodexProvider(BaseProvider):
    """Read-only adapter for OpenAI Codex CLI."""

    name = "codex"
    default_binary = "codex"
    extra_rate_limit_patterns = (
        re.compile(r"usage_limit_reached", re.IGNORECASE),
        re.compile(r"rate_limit_reached", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        codex_home: str | Path | None = None,
        max_files: int = MAX_SESSION_FILES,
        app_server_fn: AppServerFn | None = None,
    ) -> None:
        self._codex_home = Path(codex_home).expanduser() if codex_home is not None else None
        self._max_files = max_files
        self._app_server_fn = app_server_fn or _query_codex_app_server

    def _resolve_codex_home(self) -> Path:
        if self._codex_home is not None:
            return self._codex_home
        env_home = (os.environ.get("CODEX_HOME") or "").strip()
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".codex"

    def _candidate_session_files(self, sessions_dir: Path) -> list[Path]:
        if not sessions_dir.is_dir():
            return []
        files: list[tuple[float, Path]] = []
        for path in sessions_dir.glob("**/*.jsonl"):
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
        files.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in files[: self._max_files]]

    def _read_latest_rate_limits(self, sessions_dir: Path) -> Mapping[str, Any] | None:
        latest_limits: Mapping[str, Any] | None = None
        latest_ts = -1.0
        for path in self._candidate_session_files(sessions_dir):
            try:
                file_mtime = path.stat().st_mtime
            except OSError:
                file_mtime = 0.0
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    for line in handle:
                        if '"rate_limits"' not in line or '"token_count"' not in line:
                            continue
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, Mapping):
                            continue
                        payload = event.get("payload")
                        if not isinstance(payload, Mapping):
                            continue
                        if payload.get("type") != "token_count":
                            continue
                        limits = payload.get("rate_limits")
                        if not isinstance(limits, Mapping):
                            continue
                        ts = _event_timestamp(event.get("timestamp")) or file_mtime
                        if ts >= latest_ts:
                            latest_ts = ts
                            latest_limits = limits
            except OSError:
                continue
        return latest_limits

    def probe(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 10,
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

            # Prefer official live `codex app-server --stdio` API; fall back to local session JSONL.
            live_limits: Mapping[str, Any] | None = None
            try:
                live_limits = self._app_server_fn(binary_path, float(timeout))
            except Exception:
                live_limits = None

            if live_limits is not None:
                live_windows = _parse_rate_limits(live_limits)
                if live_windows:
                    return ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=True,
                        windows=live_windows,
                        error=None,
                        checked_at=checked_at,
                    )

            codex_home = self._resolve_codex_home()
            sessions_dir = codex_home / "sessions"
            limits = self._read_latest_rate_limits(sessions_dir)
            if limits is not None:
                windows = _parse_rate_limits(limits)
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=windows,
                    error=None,
                    checked_at=checked_at,
                )

            # Never read auth.json contents; existence check only.
            has_auth_file = (codex_home / "auth.json").is_file()
            if has_auth_file:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[],
                    error=None,
                    checked_at=checked_at,
                )

            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=False,
                healthy=False,
                windows=[],
                error="No Codex session rate_limits or local login state found",
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Codex probe failed: {exc}",
                installed=False,
                authenticated=False,
            )

    def list_models(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 15,
    ) -> ProviderModelCatalog:
        del config, timeout
        checked_at = format_utc(utc_now())
        codex_home = self._resolve_codex_home()
        cache_files = [
            codex_home / "models_cache.codex_work_desktop.json",
            codex_home / "models_cache.json",
        ]
        seen: set[str] = set()
        models: list[ModelOption] = []
        sources: list[str] = []
        for path in cache_files:
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            raw_models = raw.get("models") if isinstance(raw, Mapping) else raw
            if not isinstance(raw_models, list):
                continue
            sources.append(path.name)
            for item in raw_models:
                if not isinstance(item, Mapping):
                    continue
                slug = str(item.get("slug") or item.get("id") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                label = str(item.get("display_name") or slug).strip()
                desc = str(item.get("description") or "").strip()
                raw_levels = item.get("supported_reasoning_levels") or []
                efforts: list[str] = []
                if isinstance(raw_levels, list):
                    for lvl in raw_levels:
                        effort = lvl.get("effort") if isinstance(lvl, Mapping) else lvl
                        if isinstance(effort, str) and effort.strip() and effort.strip() not in efforts:
                            efforts.append(effort.strip())
                models.append(
                    ModelOption(
                        id=slug,
                        label=label,
                        description=desc,
                        efforts=tuple(efforts),
                        source=path.name,
                    )
                )
        return ProviderModelCatalog(
            provider=self.name,
            models=models,
            source=",".join(sources) if sources else "none",
            checked_at=checked_at,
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
            cmd.extend(["-c", f"model_reasoning_effort={candidate.reasoning_effort}"])
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
