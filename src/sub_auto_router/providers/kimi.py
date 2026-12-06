from __future__ import annotations

import base64
import json
import os
import re
import time
import tomllib
import urllib.error
import urllib.request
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

USAGES_ENDPOINT = "https://www.kimi.com/apiv2/kimi.gateway.billing.v1.BillingService/GetUsages"
SUBSCRIPTION_ENDPOINT = (
    "https://www.kimi.com/apiv2/kimi.gateway.order.v1.SubscriptionService/GetSubscription"
)
REFRESH_ENDPOINT = "https://auth.kimi.com/api/account.gateway.v1.AuthService/RefreshToken"
ENV_KIMI_CONFIG = "KIMI_DESKTOP_CONFIG"
FIVE_HOUR_MINUTES = 300
DEFAULT_CYCLE_SECONDS = 30 * 86400
TOKEN_EXPIRY_MARGIN_SECONDS = 60

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

HttpPostFn = Callable[[str, Mapping[str, Any], Mapping[str, str], float], tuple[int, Any]]


def _iter_credential_json_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    preferred = directory / "kimi-code.json"
    found: list[Path] = []
    if preferred.is_file():
        found.append(preferred)
    try:
        for child in sorted(directory.glob("*.json")):
            if child.is_file() and child not in found:
                found.append(child)
    except OSError:
        pass
    return found


def _default_kimi_config_paths() -> list[Path]:
    paths: list[Path] = []
    env_path = (os.environ.get(ENV_KIMI_CONFIG) or "").strip()
    if env_path:
        paths.append(Path(env_path).expanduser())
    home = Path.home()
    paths.extend(
        [
            home / "Library" / "Application Support" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json",
            home / ".config" / "kimi-desktop" / "daimon-share" / "daimon" / "config.json",
        ]
    )
    for cred_dir in (
        home / ".kimi-code" / "credentials",
        home / ".kimi" / "credentials",
    ):
        paths.extend(_iter_credential_json_files(cred_dir))
    return list(dict.fromkeys(paths))


def _is_token_fresh(token: str | None, now: float) -> bool:
    if not token:
        return False
    exp = _jwt_expiration(token)
    return exp is None or exp > now + TOKEN_EXPIRY_MARGIN_SECONDS


def _extract_kimi_file_credentials(data: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Extract (access_tokens, non_rotating_web_refresh_tokens) from a Kimi JSON file.

    Only extracts ``credentials.kimiWeb.refreshToken`` (verified non-rotating on
    Kimi Web). Never extracts CLI OAuth ``refresh_token`` fields.
    """
    access_tokens: list[str] = []
    web_refresh_tokens: list[str] = []

    credentials = data.get("credentials")
    if isinstance(credentials, Mapping):
        kimi_web = credentials.get("kimiWeb")
        if isinstance(kimi_web, Mapping):
            web_access = kimi_web.get("accessToken")
            if isinstance(web_access, str) and web_access.strip():
                access_tokens.append(web_access.strip())
            web_refresh = kimi_web.get("refreshToken")
            if isinstance(web_refresh, str) and web_refresh.strip():
                web_refresh_tokens.append(web_refresh.strip())

    for key in ("access_token", "accessToken"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            tok = raw.strip()
            if tok not in access_tokens:
                access_tokens.append(tok)

    return access_tokens, web_refresh_tokens


def _jwt_expiration(token: str) -> float | None:
    """Decode only the JWT exp claim in memory without logging or verifying signature."""
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        segment = parts[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        exp = payload.get("exp")
        if exp is None or isinstance(exp, bool):
            return None
        return float(exp)
    except Exception:
        return None


def _default_http_post(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, Any]:
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers=dict(headers),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", 200))
            try:
                return status, json.loads(raw)
            except json.JSONDecodeError:
                return status, raw
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        return int(exc.code), err_body


def _quota_used_pct(detail: Any) -> float | None:
    if not isinstance(detail, Mapping):
        return None
    try:
        limit_raw = detail.get("limit")
        if limit_raw is None:
            return None
        limit = float(limit_raw)
        if limit <= 0:
            return None
        if detail.get("used") is not None:
            used = float(detail["used"])
        else:
            remaining = float(detail.get("remaining") or 0.0)
            used = limit - remaining
    except (TypeError, ValueError):
        return None
    return clamp_pct((used / limit) * 100.0)


def parse_kimi_windows(
    usages_payload: Any,
    subscription_payload: Any = None,
) -> list[QuotaWindow]:
    """Parse 5h and subscription-cycle quota windows from Kimi API responses."""
    if not isinstance(usages_payload, Mapping):
        return []

    sub = subscription_payload if isinstance(subscription_payload, Mapping) else {}
    purchase = sub.get("purchaseSubscription") or sub.get("subscription") or {}
    if not isinstance(purchase, Mapping):
        purchase = {}

    cycle_start = parse_utc(purchase.get("currentStartTime"))
    sub_cycle_reset_raw = purchase.get("nextBillingTime") or purchase.get("currentEndTime")

    windows: list[QuotaWindow] = []
    usages = usages_payload.get("usages")
    selected_usage: Mapping[str, Any] | None = None
    if isinstance(usages, list):
        for entry in usages:
            if isinstance(entry, Mapping) and entry.get("scope") == "FEATURE_CODING":
                selected_usage = entry
                break
        if selected_usage is None and usages and isinstance(usages[0], Mapping):
            selected_usage = usages[0]

    if selected_usage is not None:
        raw_limits = selected_usage.get("limits") or []
        if isinstance(raw_limits, list):
            for lim in raw_limits:
                if not isinstance(lim, Mapping):
                    continue
                win = lim.get("window")
                if not isinstance(win, Mapping):
                    continue
                try:
                    duration = int(win.get("duration"))
                except (TypeError, ValueError):
                    continue
                unit = win.get("timeUnit")
                if unit not in (None, "TIME_UNIT_MINUTE", "MINUTE"):
                    continue
                if duration != FIVE_HOUR_MINUTES:
                    continue
                used_pct = _quota_used_pct(lim.get("detail"))
                if used_pct is None:
                    continue
                detail = lim.get("detail") if isinstance(lim.get("detail"), Mapping) else {}
                resets_at = parse_reset_timestamp(detail.get("resetTime"))
                windows.append(
                    QuotaWindow(
                        name="5h",
                        remaining_pct=clamp_pct(100.0 - used_pct),
                        resets_at=resets_at,
                        window_seconds=FIVE_HOUR_MINUTES * 60,
                    )
                )
                break

    total_quota = usages_payload.get("totalQuota")
    cycle_used = _quota_used_pct(total_quota)
    if cycle_used is not None:
        raw_reset = (
            total_quota.get("resetTime")
            if isinstance(total_quota, Mapping) and total_quota.get("resetTime")
            else sub_cycle_reset_raw
        )
        cycle_reset_iso = parse_reset_timestamp(raw_reset)
        cycle_reset_dt = parse_utc(cycle_reset_iso)
        window_seconds = DEFAULT_CYCLE_SECONDS
        if cycle_start is not None and cycle_reset_dt is not None:
            span = int((cycle_reset_dt - cycle_start).total_seconds())
            if span > 0:
                window_seconds = span
        windows.append(
            QuotaWindow(
                name="cycle",
                remaining_pct=clamp_pct(100.0 - cycle_used),
                resets_at=cycle_reset_iso,
                window_seconds=window_seconds,
            )
        )

    return windows


class KimiProvider(BaseProvider):
    """Read-only adapter for Kimi Code CLI.

    Strictly read-only on disk: never writes to desktop/CLI config files, never
    consumes rotating OAuth ``refresh_token`` files, and never logs tokens.
    When all local 15-minute access tokens have expired, optionally exchanges
    Kimi Desktop's non-rotating ``kimiWeb.refreshToken`` in memory only
    (discarding any returned refresh token).
    """

    name = "kimi"
    default_binary = "kimi"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_reached", re.IGNORECASE),
        re.compile(r"额度已用完", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        config_paths: Sequence[str | Path] | None = None,
        http_post: HttpPostFn | None = None,
        now_fn: Callable[[], float] | None = None,
        allow_non_rotating_refresh: bool = True,
        model_config_paths: Sequence[str | Path] | None = None,
    ) -> None:
        self._config_path = Path(config_path).expanduser() if config_path is not None else None
        self._config_paths = (
            [Path(p).expanduser() for p in config_paths] if config_paths is not None else None
        )
        self._http_post = http_post or _default_http_post
        self._now_fn = now_fn or time.time
        self._allow_non_rotating_refresh = allow_non_rotating_refresh
        self._minted_token: str | None = None
        self._model_config_paths = (
            [Path(p).expanduser() for p in model_config_paths]
            if model_config_paths is not None
            else None
        )

    def _resolve_candidate_paths(self) -> list[Path]:
        if self._config_paths is not None:
            return list(self._config_paths)
        if self._config_path is not None:
            return [self._config_path]
        return _default_kimi_config_paths()

    def _collect_local_credentials(self) -> tuple[list[str], list[str], bool, str | None]:
        """Collect fresh access tokens and non-rotating web refresh tokens across local paths.

        Returns (fresh_access_tokens, web_refresh_tokens, had_expired_access, load_error).
        """
        candidates = self._resolve_candidate_paths()
        existing_files = [path for path in candidates if path.is_file()]
        if not existing_files:
            return [], [], False, "Kimi local login config not found"

        now = self._now_fn()
        fresh_ranked: list[tuple[int, float, int, str]] = []
        seen_access: set[str] = set()
        web_refresh_tokens: list[str] = []
        had_expired = False
        parsed_any = False

        # Prefer any still-fresh in-memory minted token if valid.
        if self._minted_token and _is_token_fresh(self._minted_token, now):
            exp = _jwt_expiration(self._minted_token)
            seen_access.add(self._minted_token)
            fresh_ranked.append((0, -(exp or 0.0) if exp is not None else 0.0, -1, self._minted_token))

        idx_counter = 0
        for path in existing_files:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, Mapping):
                continue
            parsed_any = True
            access_list, refresh_list = _extract_kimi_file_credentials(data)
            for tok in access_list:
                if tok in seen_access:
                    continue
                seen_access.add(tok)
                exp = _jwt_expiration(tok)
                if exp is not None and exp <= now + TOKEN_EXPIRY_MARGIN_SECONDS:
                    had_expired = True
                    continue
                if exp is not None:
                    fresh_ranked.append((0, -exp, idx_counter, tok))
                else:
                    fresh_ranked.append((0, 0.0, idx_counter, tok))
                idx_counter += 1
            for rtok in refresh_list:
                if rtok not in web_refresh_tokens:
                    web_refresh_tokens.append(rtok)

        if not parsed_any:
            return [], [], False, "Failed to read Kimi local login config"

        fresh_ranked.sort(key=lambda item: (item[0], item[1], item[2]))
        fresh_tokens = [tok for _, _, _, tok in fresh_ranked]
        if not fresh_tokens and not web_refresh_tokens and not had_expired:
            return [], [], False, "Kimi access token not found in local login config"
        return fresh_tokens, web_refresh_tokens, had_expired, None

    def _mint_web_access_token(self, refresh_token: str, timeout: float) -> tuple[str | None, str | None, bool]:
        """Exchange Kimi Desktop's non-rotating kimiWeb refreshToken for an in-memory accessToken.

        Returns (access_token, error_message, is_auth_error). Never writes disk and
        discards any returned refreshToken.
        """
        headers = {
            "Content-Type": "application/json",
            "X-Msh-Platform": "web",
            "User-Agent": USER_AGENT,
        }
        status_code, body = self._http_post(
            REFRESH_ENDPOINT,
            {"refreshToken": refresh_token},
            headers,
            timeout,
        )
        if status_code in (400, 401, 403):
            return None, f"Kimi authentication failed during token refresh (HTTP {status_code})", True
        if status_code == 200 and isinstance(body, Mapping):
            tok = body.get("accessToken")
            if isinstance(tok, str) and tok.strip():
                return tok.strip(), None, False
        return None, f"Kimi token refresh request failed (HTTP {status_code})", False

    def _fetch_windows_with_token(
        self,
        token: str,
        timeout: float,
    ) -> tuple[list[QuotaWindow] | None, int, str | None]:
        """Query Kimi billing/subscription endpoints with one bearer token.

        Returns (windows_or_none, status_code, error_message).
        """
        headers = {
            "Content-Type": "application/json",
            "X-Msh-Platform": "web",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {token}",
        }
        status_code, usages_data = self._http_post(
            USAGES_ENDPOINT,
            {"scope": ["FEATURE_CODING"]},
            headers,
            timeout,
        )
        if status_code in (401, 403):
            return None, status_code, f"Kimi authentication failed (HTTP {status_code})"
        if status_code != 200 or not isinstance(usages_data, Mapping):
            return None, status_code, f"Kimi usage request failed (HTTP {status_code})"

        sub_data: Any = None
        try:
            sub_code, sub_payload = self._http_post(
                SUBSCRIPTION_ENDPOINT,
                {},
                headers,
                timeout,
            )
            if sub_code == 200 and isinstance(sub_payload, Mapping):
                sub_data = sub_payload
        except Exception:
            sub_data = None

        windows = parse_kimi_windows(usages_data, sub_data)
        if not windows:
            return None, 200, "No usable quota windows returned by Kimi API"
        return windows, 200, None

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

            fresh_tokens, web_refresh_tokens, had_expired, load_error = self._collect_local_credentials()
            if load_error:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=load_error,
                    checked_at=checked_at,
                )

            last_auth_error: str | None = None
            last_transient_error: str | None = None

            for token in fresh_tokens:
                windows, status_code, err = self._fetch_windows_with_token(token, float(timeout))
                if windows is not None:
                    return ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=True,
                        windows=windows,
                        error=None,
                        checked_at=checked_at,
                    )
                if status_code in (401, 403):
                    if token == self._minted_token:
                        self._minted_token = None
                    last_auth_error = err
                    continue
                last_transient_error = err
                break

            if last_transient_error is None and self._allow_non_rotating_refresh and web_refresh_tokens:
                for refresh_token in web_refresh_tokens:
                    minted, mint_err, is_auth_err = self._mint_web_access_token(
                        refresh_token, float(timeout)
                    )
                    if not minted:
                        if is_auth_err:
                            last_auth_error = mint_err
                        else:
                            last_transient_error = mint_err
                        continue
                    self._minted_token = minted
                    windows, status_code, err = self._fetch_windows_with_token(minted, float(timeout))
                    if windows is not None:
                        return ProviderStatus(
                            provider=self.name,
                            installed=True,
                            authenticated=True,
                            healthy=True,
                            windows=windows,
                            error=None,
                            checked_at=checked_at,
                        )
                    if status_code in (401, 403):
                        self._minted_token = None
                        last_auth_error = err
                        continue
                    last_transient_error = err
                    break

            if last_transient_error is not None:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=last_transient_error,
                    checked_at=checked_at,
                )
            if last_auth_error is not None:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=last_auth_error,
                    checked_at=checked_at,
                )
            if had_expired:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error="Kimi access token expired; open Kimi app to refresh",
                    checked_at=checked_at,
                )
            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=False,
                healthy=False,
                windows=[],
                error="Kimi credentials unavailable",
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Kimi probe failed: {type(exc).__name__}",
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
        toml_paths = (
            list(self._model_config_paths)
            if self._model_config_paths is not None
            else [
                Path.home() / ".kimi-code" / "config.toml",
                Path.home() / ".kimi" / "config.toml",
            ]
        )
        seen: set[str] = set()
        models: list[ModelOption] = []
        sources: list[str] = []
        for path in toml_paths:
            if not path.is_file():
                continue
            try:
                parsed = tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            if not isinstance(parsed, Mapping):
                continue
            default_model = str(parsed.get("default_model") or "").strip()
            raw_models = parsed.get("models")
            if not isinstance(raw_models, Mapping):
                continue
            sources.append(path.name)
            for key, meta in raw_models.items():
                mid = str(key).strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                meta_map = meta if isinstance(meta, Mapping) else {}
                short_name = str(meta_map.get("model") or mid).strip()
                ctx = meta_map.get("max_context_size")
                ctx_desc = f"{int(ctx) // 1024}K ctx" if isinstance(ctx, int) and ctx > 0 else ""
                models.append(
                    ModelOption(
                        id=mid,
                        label=short_name,
                        description=ctx_desc,
                        is_default=(mid == default_model),
                        source=path.name,
                    )
                )
        models.sort(key=lambda m: (0 if m.is_default else 1))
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
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
