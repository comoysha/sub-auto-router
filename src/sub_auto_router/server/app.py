from __future__ import annotations

import hmac
import inspect
import json
import threading
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, unquote, urlparse

from sub_auto_router.config import (
    VALID_REASONING_EFFORTS,
    VALID_STRATEGIES,
    load_config,
    save_config,
    validate_config,
)
from sub_auto_router.dispatch import ORCA_AGENTS, orca_parameters
from sub_auto_router.feedback import report_outcome
from sub_auto_router.models import (
    ProfileConfig,
    ProviderModelCatalog,
    ProviderStatus,
    RouteEvent,
    RouterConfig,
    format_utc,
    utc_now,
)
from sub_auto_router.router import pick_candidate
from sub_auto_router.server.usage_text import format_mobile_usage
from sub_auto_router.state import StateStore

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML_PATH = STATIC_DIR / "index.html"
DASHBOARD_ICONS = {
    "/favicon-16.png": STATIC_DIR / "favicon-16.png",
    "/favicon-32.png": STATIC_DIR / "favicon-32.png",
    "/apple-touch-icon.png": STATIC_DIR / "apple-touch-icon.png",
}
MAX_BODY_BYTES = 1024 * 1024  # 1 MiB


@dataclass
class RouterServerContext:
    config_path: str | Path | None = None
    state_dir: str | Path | None = None
    token: str = ""
    probe_all_fn: Callable[..., Mapping[str, ProviderStatus]] | None = None
    discover_models_fn: Callable[..., Mapping[str, ProviderModelCatalog]] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def load_router_config(self) -> RouterConfig:
        return load_config(self.config_path)

    def make_store(self) -> StateStore:
        return StateStore(self.state_dir)

    def collect_statuses(
        self,
        config: RouterConfig,
        store: StateStore,
        *,
        refresh: bool = False,
        provider_names: list[str] | None = None,
    ) -> dict[str, ProviderStatus]:
        probe_fn = self.probe_all_fn
        if probe_fn is None:
            try:
                from sub_auto_router.providers import probe_all as default_probe_all  # type: ignore[import-not-found]
            except ImportError:
                default_probe_all = None
            probe_fn = default_probe_all

        raw_statuses: Mapping[str, ProviderStatus]
        if probe_fn is not None:
            raw_statuses = _invoke_probe_fn(
                probe_fn, config, store, refresh=refresh, provider_names=provider_names,
            )
        else:
            raw_statuses = _load_cached_statuses_fallback(config, store)

        active_cooldowns = store.get_active_cooldowns()
        merged: dict[str, ProviderStatus] = {}
        names = (
            dict.fromkeys([*config.providers, *raw_statuses])
            if provider_names is None else provider_names
        )

        for name in names:
            base = raw_statuses.get(name)
            if base is None:
                status = ProviderStatus(provider=name)
            else:
                status = replace(base, windows=list(base.windows))
            cooldown = active_cooldowns.get(name)
            if cooldown is not None:
                status.cooldown_until = cooldown.get("until")
                status.cooldown_reason = cooldown.get("reason") or status.cooldown_reason
            merged[name] = status

        return merged

    def collect_models(
        self,
        config: RouterConfig,
        store: StateStore,
        *,
        refresh: bool = False,
        provider_names: list[str] | None = None,
    ) -> dict[str, ProviderModelCatalog]:
        discover_fn = self.discover_models_fn
        if discover_fn is None:
            try:
                from sub_auto_router.providers import discover_all_models as default_discover_all  # type: ignore[import-not-found]
            except ImportError:
                default_discover_all = None
            discover_fn = default_discover_all

        if discover_fn is not None:
            raw = discover_fn(config, store, refresh=refresh, provider_names=provider_names)
            return dict(raw)

        names = list(config.providers.keys()) if provider_names is None else provider_names
        return {
            name: ProviderModelCatalog(provider=name, models=[], source="none", checked_at=format_utc(utc_now()))
            for name in names
        }


def _invoke_probe_fn(
    probe_fn: Callable[..., Mapping[str, ProviderStatus]],
    config: RouterConfig,
    store: StateStore,
    *,
    refresh: bool,
    provider_names: list[str] | None,
) -> Mapping[str, ProviderStatus]:
    """Call a probe_all function supporting flexible signatures."""
    sig = inspect.signature(probe_fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if has_var_kw or "refresh" in params:
        kwargs["refresh"] = refresh
    if has_var_kw or "provider_names" in params:
        kwargs["provider_names"] = provider_names

    positional_params = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and p.name not in {"refresh", "provider_names"}
    ]
    if len(positional_params) >= 2:
        return probe_fn(config, store, **kwargs)
    if len(positional_params) == 1:
        return probe_fn(config, **kwargs)
    return probe_fn(**kwargs)


def _load_cached_statuses_fallback(
    config: RouterConfig,
    store: StateStore,
) -> dict[str, ProviderStatus]:
    """Fallback when providers module is not yet available: read StateStore cache."""
    raw_cache = store._read_json_dict(store.status_cache_path)
    statuses: dict[str, ProviderStatus] = {}
    for name in config.providers:
        entry = raw_cache.get(name)
        if isinstance(entry, Mapping):
            try:
                statuses[name] = ProviderStatus.from_dict(entry)
                continue
            except (KeyError, TypeError, ValueError):
                pass
        statuses[name] = ProviderStatus(provider=name)
    return statuses


class RouterHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        context: RouterServerContext,
    ) -> None:
        self.context = context
        super().__init__(server_address, RouterRequestHandler)


class RouterRequestHandler(BaseHTTPRequestHandler):
    server: RouterHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep server output quiet in tests and normal operation.
        return

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _send_text(
        self,
        status: int,
        text: str,
        content_type: str = "text/plain; charset=utf-8",
    ) -> None:
        self._send_bytes(status, text.encode("utf-8"), content_type)

    def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            return None, "Invalid Content-Length header"
        if length < 0 or length > MAX_BODY_BYTES:
            return None, "Request body too large"
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "Request body must be valid JSON"
        if not isinstance(parsed, dict):
            return None, "Request body must be a JSON object"
        return parsed, None

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _check_auth(self, query: Mapping[str, list[str]]) -> bool:
        expected = self.server.context.token
        if not expected:
            return True

        auth_header = (self.headers.get("Authorization") or "").strip()
        if auth_header.startswith("Bearer "):
            candidate = auth_header[len("Bearer ") :].strip()
            if hmac.compare_digest(candidate.encode(), expected.encode()):
                return True

        token_params = query.get("token")
        if token_params and hmac.compare_digest(token_params[0].encode(), expected.encode()):
            return True

        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "unauthorized"},
            extra_headers={"WWW-Authenticate": "Bearer"},
        )
        return False

    # ------------------------------------------------------------------
    # HTTP method dispatch
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        # Browsers fetch these public assets separately from the dashboard.
        icon_path = DASHBOARD_ICONS.get(path)
        if icon_path is not None and icon_path.is_file():
            self._send_bytes(HTTPStatus.OK, icon_path.read_bytes(), "image/png")
            return
        if not self._check_auth(query):
            return

        if path == "/":
            self._handle_index()
            return
        if path == "/usage":
            self._handle_usage(query)
            return
        if path == "/api/status":
            self._handle_api_status(query)
            return
        if path == "/api/models":
            self._handle_api_models(query)
            return
        if path == "/api/profiles":
            self._handle_api_profiles_get()
            return
        if path == "/api/pick":
            self._handle_api_pick({
                "profile": (query.get("profile") or [""])[0],
                "refresh": _parse_bool_param(query, "refresh"),
                "exclude_provider": (query.get("exclude_provider") or [""])[0],
                "execution": (query.get("execution") or [""])[0],
            })
            return
        if path == "/api/events":
            self._handle_api_events(query)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not self._check_auth(query):
            return

        if path.startswith("/api/profiles/"):
            name = unquote(path[len("/api/profiles/") :]).strip()
            if not name or name in {".", ".."} or "/" in name or any(ord(char) < 32 for char in name):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_profile_name"})
                return
            self._handle_api_profile_put(name)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not self._check_auth(query):
            return

        if path == "/api/cooldown":
            self._handle_api_cooldown_post()
            return
        if path in {"/api/pick", "/api/report"}:
            if path == "/api/report" and self.headers.get_content_type() != "application/json":
                self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "expected_application_json"})
                return
            body, err = self._read_json_body()
            if err is not None or body is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": err or "invalid_json"})
            elif path == "/api/pick":
                self._handle_api_pick(body)
            else:
                self._handle_api_report(body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if not self._check_auth(query):
            return

        if path.startswith("/api/cooldown/"):
            provider = unquote(path[len("/api/cooldown/") :]).strip()
            if not provider or "/" in provider:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_provider_name"})
                return
            self._handle_api_cooldown_delete(provider)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    # ------------------------------------------------------------------
    # Endpoint handlers
    # ------------------------------------------------------------------

    def _handle_index(self) -> None:
        if not INDEX_HTML_PATH.is_file():
            self._send_text(HTTPStatus.NOT_FOUND, "Dashboard index.html not found\n")
            return
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        self._send_text(HTTPStatus.OK, html, "text/html; charset=utf-8")

    def _handle_usage(self, query: Mapping[str, list[str]]) -> None:
        refresh = _parse_bool_param(query, "refresh")
        ctx = self.server.context
        config = ctx.load_router_config()
        store = ctx.make_store()
        statuses = ctx.collect_statuses(config, store, refresh=refresh)
        text = format_mobile_usage(statuses, config)
        self._send_text(HTTPStatus.OK, text, "text/plain; charset=utf-8")

    def _handle_api_status(self, query: Mapping[str, list[str]]) -> None:
        refresh = _parse_bool_param(query, "refresh")
        ctx = self.server.context
        config = ctx.load_router_config()
        store = ctx.make_store()
        statuses = ctx.collect_statuses(config, store, refresh=refresh)
        cooldowns = store.get_active_cooldowns()

        providers_payload: dict[str, Any] = {}
        for name, status in statuses.items():
            item = status.to_dict()
            provider_cfg = config.providers.get(name)
            item["enabled"] = bool(provider_cfg.enabled) if provider_cfg else True
            item["reserve_pct"] = float(provider_cfg.reserve_pct) if provider_cfg else 5.0
            item["binary"] = provider_cfg.binary if provider_cfg else ""
            providers_payload[name] = item

        self._send_json(
            HTTPStatus.OK,
            {
                "checked_at": format_utc(utc_now()),
                "default_profile": config.defaults.get("profile", ""),
                "providers": providers_payload,
                "cooldowns": cooldowns,
            },
        )

    def _handle_api_profiles_get(self) -> None:
        ctx = self.server.context
        config = ctx.load_router_config()
        profiles_payload = {
            name: profile.to_dict(include_name=True)
            for name, profile in config.profiles.items()
        }
        self._send_json(
            HTTPStatus.OK,
            {
                "default_profile": config.defaults.get("profile", ""),
                "valid_strategies": sorted(VALID_STRATEGIES),
                "valid_reasoning_efforts": sorted(VALID_REASONING_EFFORTS),
                "providers": list(config.providers.keys()),
                "profiles": profiles_payload,
            },
        )

    def _handle_api_profile_put(self, name: str) -> None:
        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": err or "invalid_json"})
            return

        ctx = self.server.context
        with ctx.lock:
            config = ctx.load_router_config()
            existing = config.profiles.get(name)
            if existing is not None and self.headers.get("If-None-Match") == "*":
                self._send_json(HTTPStatus.PRECONDITION_FAILED, {"error": "profile_already_exists"})
                return
            candidates = body.get("candidates", [])
            if not isinstance(candidates, list) or any(
                not isinstance(item, dict)
                or not isinstance(item.get("provider"), str)
                or not isinstance(item.get("model"), str)
                or (item.get("reasoning_effort") is not None and not isinstance(item["reasoning_effort"], str))
                for item in candidates
            ):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_candidate_fields"})
                return
            payload: dict[str, Any] = {
                "strategy": body.get("strategy", existing.strategy if existing else ""),
                "description": body.get("description", existing.description if existing else ""),
                "candidates": candidates,
            }
            try:
                updated_profile = ProfileConfig.from_dict(payload, name=name)
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            # Normalize empty reasoning_effort strings to None
            for cand in updated_profile.candidates:
                if isinstance(cand.reasoning_effort, str) and not cand.reasoning_effort.strip():
                    cand.reasoning_effort = None

            config.profiles[name] = updated_profile
            errors = validate_config(config)
            if errors:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "validation_failed", "errors": errors},
                )
                return

            try:
                saved_path = save_config(config, ctx.config_path)
            except OSError:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "profile_save_failed"})
                return
            store = ctx.make_store()
            store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="profile_updated",
                    profile=name,
                    reason=f"strategy={updated_profile.strategy}, candidates={len(updated_profile.candidates)}",
                )
            )

        self._send_json(
            HTTPStatus.OK,
            {
                "profile": updated_profile.to_dict(include_name=True),
                "saved_path": str(saved_path),
            },
        )

    def _handle_api_pick(self, options: Mapping[str, Any]) -> None:
        profile = options.get("profile", "")
        exclude = options.get("exclude_provider", "")
        refresh = options.get("refresh", False)
        transport = options.get("execution", "")
        if (
            not isinstance(profile, str) or not isinstance(exclude, str)
            or not isinstance(refresh, bool) or transport not in ("", "orca")
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_pick_options"})
            return
        ctx = self.server.context
        config = ctx.load_router_config()
        profile_param = profile.strip()
        if not profile_param:
            profile_param = str(config.defaults.get("profile") or "")
        if not profile_param and config.profiles:
            profile_param = next(iter(config.profiles.keys()))

        if profile_param not in config.profiles:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"Unknown profile: {profile_param}"},
            )
            return

        exclude = exclude.strip()
        if exclude and exclude not in config.providers:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown_exclude_provider"})
            return
        names = list(dict.fromkeys(
            candidate.provider for candidate in config.profiles[profile_param].candidates
            if candidate.provider != exclude and (transport != "orca" or candidate.provider in ORCA_AGENTS)
        ))
        statuses = ctx.collect_statuses(config, ctx.make_store(), refresh=refresh, provider_names=names)
        decision = pick_candidate(
            profile_param, config, statuses, exclude_providers={exclude},
            supported_providers=ORCA_AGENTS if transport == "orca" else None,
        )
        payload = decision.to_dict()
        payload["execution"] = (
            {"orca": orca_parameters(decision.selected)} if decision.selected is not None else None
        )
        self._send_json(HTTPStatus.OK, payload)

    def _handle_api_report(self, body: Mapping[str, Any]) -> None:
        required = {"profile", "provider", "outcome"}
        optional = {"model", "retry_after_seconds"}
        if (
            body.keys() - required - optional
            or any(not isinstance(body.get(key), str) or not body[key].strip() for key in required)
            or ("model" in body and (not isinstance(body["model"], str) or not body["model"].strip()))
        ):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_report_fields"})
            return
        ctx = self.server.context
        try:
            payload = report_outcome(ctx.load_router_config(), ctx.make_store(), **body)
        except KeyError:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "unknown_profile"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        else:
            self._send_json(HTTPStatus.OK, payload)

    def _handle_api_cooldown_post(self) -> None:
        body, err = self._read_json_body()
        if err is not None or body is None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": err or "invalid_json"})
            return

        provider = str(body.get("provider", "") or "").strip()
        if not provider:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provider is required"})
            return

        reason = str(body.get("reason", "manual") or "manual").strip()
        if "seconds" in body and body["seconds"] is not None:
            raw_duration = body["seconds"]
            multiplier = 1.0
        else:
            raw_duration = body.get("minutes", 15)
            multiplier = 60.0

        if isinstance(raw_duration, bool):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "duration must be a positive number"})
            return
        try:
            seconds = float(raw_duration) * multiplier
        except (TypeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "duration must be a positive number"})
            return
        if seconds <= 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "duration must be > 0"})
            return

        ctx = self.server.context
        with ctx.lock:
            store = ctx.make_store()
            record = store.set_cooldown(provider, seconds, reason=reason)
            store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="cooldown_set",
                    provider=provider,
                    reason=reason,
                    details={"seconds": seconds, "until": record.get("until")},
                )
            )
        self._send_json(HTTPStatus.OK, {"cooldown": record})

    def _handle_api_cooldown_delete(self, provider: str) -> None:
        ctx = self.server.context
        with ctx.lock:
            store = ctx.make_store()
            cleared = store.clear_cooldown(provider)
            if cleared:
                store.append_event(
                    RouteEvent(
                        timestamp=format_utc(),
                        kind="cooldown_cleared",
                        provider=provider,
                        reason="manual",
                    )
                )
        self._send_json(
            HTTPStatus.OK,
            {"provider": provider, "cleared": cleared},
        )

    def _handle_api_models(self, query: Mapping[str, list[str]]) -> None:
        ctx = self.server.context
        config = ctx.load_router_config()
        store = ctx.make_store()
        refresh = _parse_bool_param(query, "refresh")
        raw_providers = query.get("provider")
        provider_names: list[str] | None = None
        if raw_providers:
            parsed_names = [
                part.strip()
                for item in raw_providers
                for part in item.split(",")
                if part.strip()
            ]
            if parsed_names:
                provider_names = parsed_names

        catalogs = ctx.collect_models(
            config,
            store,
            refresh=refresh,
            provider_names=provider_names,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "checked_at": format_utc(utc_now()),
                "providers": {name: catalog.to_dict() for name, catalog in catalogs.items()},
            },
        )

    def _handle_api_events(self, query: Mapping[str, list[str]]) -> None:
        raw_limit = (query.get("limit") or ["50"])[0].strip()
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = 50
        limit = max(1, min(500, limit))

        ctx = self.server.context
        store = ctx.make_store()
        events = store.list_events(limit=limit, newest_first=True)
        self._send_json(
            HTTPStatus.OK,
            {"events": [event.to_dict() for event in events]},
        )


def _parse_bool_param(query: Mapping[str, list[str]], key: str) -> bool:
    values = query.get(key)
    if not values:
        return False
    return values[0].strip().lower() in {"1", "true", "yes", "on"}


def create_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    token: str = "",
    probe_all_fn: Callable[..., Mapping[str, ProviderStatus]] | None = None,
    discover_models_fn: Callable[..., Mapping[str, ProviderModelCatalog]] | None = None,
) -> RouterHTTPServer:
    """Create a configured ThreadingHTTPServer instance without starting serve_forever."""
    context = RouterServerContext(
        config_path=config_path,
        state_dir=state_dir,
        token=token or "",
        probe_all_fn=probe_all_fn,
        discover_models_fn=discover_models_fn,
    )
    return RouterHTTPServer((host, int(port)), context)


def run_server(
    host: str = "127.0.0.1",
    port: int = 8787,
    *,
    config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    token: str = "",
    probe_all_fn: Callable[..., Mapping[str, ProviderStatus]] | None = None,
) -> None:
    """Start the local HTTP server and block until interrupted."""
    server = create_server(
        host=host,
        port=port,
        config_path=config_path,
        state_dir=state_dir,
        token=token,
        probe_all_fn=probe_all_fn,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
