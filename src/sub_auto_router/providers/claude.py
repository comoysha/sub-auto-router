from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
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
    utc_now,
)
from sub_auto_router.providers.base import (
    BaseProvider,
    clamp_pct,
    parse_reset_timestamp,
)

CLAUDE_API_BASE = "https://claude.ai/api"
SAFE_STORAGE_SERVICE = "Claude Safe Storage"
CLAUDE_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Claude/1.0 Chrome/126 Electron/31 Safari/537.36"
)

FIVE_HOUR_SECONDS = 5 * 3600
SEVEN_DAY_SECONDS = 7 * 86400

SessionKeyLoader = Callable[[], str | Sequence[str]]
HttpGetJsonFn = Callable[[str, str, float], tuple[int, Any]]

SUBSCRIPTION_ORG_CAPABILITIES = (
    "claude_max",
    "claude_pro",
    "claude_team",
    "claude_enterprise",
)


class ClaudeAuthError(RuntimeError):
    """Explicit Claude authentication failure or missing local session."""


class ClaudeTransientError(RuntimeError):
    """Transient network/region/edge failure that does not imply logout."""


def _default_cookies_db() -> Path:
    return Path.home() / "Library" / "Application Support" / "Claude" / "Cookies"


def _macos_system_https_proxy() -> str | None:
    if any(k in os.environ for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")):
        return None
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["scutil", "--proxy"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return None
    conf: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, val = line.partition(" : ")
        if sep:
            conf[key.strip()] = val.strip()
    if conf.get("HTTPSEnable") == "1" and conf.get("HTTPSProxy") and conf.get("HTTPSPort"):
        return f"http://{conf['HTTPSProxy']}:{conf['HTTPSPort']}"
    return None


def _default_http_get_json(url: str, session_key: str, timeout: float) -> tuple[int, Any]:
    headers = {
        "Cookie": f"sessionKey={session_key}",
        "User-Agent": CLAUDE_UA,
        "Accept": "application/json",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    proxy = _macos_system_https_proxy()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy, "http": proxy}))
        if proxy
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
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


def _decrypt_macos_cookie_blob(
    encrypted: bytes,
    derived_key: bytes,
    *,
    timeout: float = 10.0,
) -> str | None:
    if len(encrypted) <= 3:
        return None
    dec_proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-128-cbc",
            "-K",
            derived_key.hex(),
            "-iv",
            "20" * 16,
            "-nopad",
        ],
        input=encrypted[3:],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    plaintext = dec_proc.stdout
    if dec_proc.returncode != 0 or not plaintext:
        return None

    pad_len = plaintext[-1]
    if 0 < pad_len <= 16 and pad_len <= len(plaintext):
        plaintext = plaintext[:-pad_len]

    for candidate_bytes in (plaintext[32:], plaintext):
        try:
            decoded = candidate_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if decoded.startswith("sk-ant"):
            return decoded
    return None


def _read_macos_desktop_session_keys(cookies_db: Path, timeout: float = 10.0) -> list[str]:
    """Decrypt all valid Claude Desktop sessionKey cookies strictly read-only on macOS.

    Never writes to the cookie DB or keychain and never logs decrypted values.
    """
    if not cookies_db.is_file():
        raise ClaudeAuthError("Claude Desktop cookie database not found")

    try:
        key_proc = subprocess.run(
            ["security", "find-generic-password", "-s", SAFE_STORAGE_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        raise ClaudeAuthError(f"Unable to access macOS Keychain for Claude Safe Storage: {exc}") from exc

    if key_proc.returncode != 0 or not key_proc.stdout.strip():
        raise ClaudeAuthError("Claude Safe Storage keychain entry unavailable")
    storage_key = key_proc.stdout.strip()

    try:
        con = sqlite3.connect(f"file:{cookies_db}?immutable=1", uri=True)
        try:
            rows = con.execute(
                "select encrypted_value from cookies "
                "where name='sessionKey' and host_key like '%claude.ai%' "
                "order by expires_utc desc, last_access_utc desc"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise ClaudeAuthError(f"Failed to read Claude Desktop cookies database: {exc}") from exc

    encrypted_values = [bytes(row[0]) for row in rows if row and row[0]]
    if not encrypted_values:
        raise ClaudeAuthError("Claude Desktop sessionKey cookie not found")

    derived_key = hashlib.pbkdf2_hmac("sha1", storage_key.encode("utf-8"), b"saltysalt", 1003, 16)
    keys: list[str] = []
    for encrypted in encrypted_values:
        decoded = _decrypt_macos_cookie_blob(encrypted, derived_key, timeout=timeout)
        if decoded and decoded not in keys:
            keys.append(decoded)

    if not keys:
        raise ClaudeAuthError("Failed to decrypt a valid Claude Desktop sessionKey cookie")
    return keys


def _read_macos_desktop_session_key(cookies_db: Path, timeout: float = 10.0) -> str:
    """Decrypt Claude Desktop's primary sessionKey cookie strictly read-only on macOS."""
    return _read_macos_desktop_session_keys(cookies_db, timeout=timeout)[0]


def _extract_claude_window(
    data: Mapping[str, Any],
    keys: tuple[str, ...],
    name: str,
    window_seconds: int,
) -> QuotaWindow | None:
    block: Mapping[str, Any] | None = None
    for key in keys:
        candidate = data.get(key)
        if isinstance(candidate, Mapping):
            block = candidate
            break
    if block is None:
        return None

    used_pct: float | None = None
    for field_name in ("utilization", "used_pct", "usedPercent", "percent_used", "usage", "percent"):
        val = block.get(field_name)
        if val is not None and not isinstance(val, bool):
            try:
                used_pct = clamp_pct(float(val))
            except (TypeError, ValueError):
                used_pct = None
            break
    if used_pct is None:
        return None

    reset_raw: Any = None
    for field_name in ("resets_at", "resetsAt", "reset_at", "resetAt"):
        if field_name in block and block[field_name] is not None:
            reset_raw = block[field_name]
            break

    return QuotaWindow(
        name=name,
        remaining_pct=clamp_pct(100.0 - used_pct),
        resets_at=parse_reset_timestamp(reset_raw),
        window_seconds=window_seconds,
    )


def _extract_claude_limit_window(
    limits: Any,
    *,
    kinds: tuple[str, ...],
    group: str,
    name: str,
    window_seconds: int,
) -> QuotaWindow | None:
    if not isinstance(limits, list):
        return None
    for entry in limits:
        if not isinstance(entry, Mapping):
            continue
        kind = str(entry.get("kind") or "").strip().lower()
        entry_group = str(entry.get("group") or "").strip().lower()
        scope = entry.get("scope")
        if kind in kinds or (entry_group == group and scope is None):
            window = _extract_claude_window({"limit": entry}, ("limit",), name, window_seconds)
            if window is not None:
                return window
    return None


def parse_claude_usage_windows(payload: Any) -> list[QuotaWindow]:
    """Parse 5h and 7d quota windows from claude.ai `/usage` response."""
    if not isinstance(payload, Mapping) or payload.get("error"):
        return []
    windows: list[QuotaWindow] = []
    limits = payload.get("limits")
    five_hour = _extract_claude_window(
        payload, ("five_hour", "fiveHour"), "5h", FIVE_HOUR_SECONDS
    ) or _extract_claude_limit_window(
        limits,
        kinds=("session", "five_hour"),
        group="session",
        name="5h",
        window_seconds=FIVE_HOUR_SECONDS,
    )
    if five_hour is not None:
        windows.append(five_hour)
    seven_day = _extract_claude_window(
        payload, ("seven_day", "sevenDay"), "7d", SEVEN_DAY_SECONDS
    ) or _extract_claude_limit_window(
        limits,
        kinds=("weekly_all", "seven_day"),
        group="weekly",
        name="7d",
        window_seconds=SEVEN_DAY_SECONDS,
    )
    if seven_day is not None:
        windows.append(seven_day)
    return windows


def _candidate_org_uuids(orgs_payload: Any) -> list[str]:
    """Return candidate Claude org UUIDs ordered by subscription/chat priority.

    When chat/subscription orgs are present, pure API-only orgs are skipped to
    avoid guaranteed 403 round-trips on `/usage`. Falls back to remaining orgs
    only if no org advertises chat/subscription capabilities.
    """
    if not isinstance(orgs_payload, list):
        return []

    eligible: list[tuple[int, int, str]] = []
    fallback: list[tuple[int, str]] = []
    seen: set[str] = set()
    for idx, org in enumerate(orgs_payload):
        if not isinstance(org, Mapping):
            continue
        raw_uuid = org.get("uuid")
        if not isinstance(raw_uuid, str) or not raw_uuid.strip():
            continue
        uuid = raw_uuid.strip()
        if uuid in seen:
            continue
        seen.add(uuid)

        caps = org.get("capabilities")
        cap_set = {str(c).strip().lower() for c in caps} if isinstance(caps, list) else set()
        billing_type = str(org.get("billing_type") or "").strip().lower()
        has_paid_billing = billing_type not in ("", "none", "free")

        if any(c in cap_set for c in SUBSCRIPTION_ORG_CAPABILITIES):
            eligible.append((0, idx, uuid))
        elif "chat" in cap_set and has_paid_billing:
            eligible.append((1, idx, uuid))
        elif "chat" in cap_set:
            eligible.append((2, idx, uuid))
        else:
            fallback.append((idx, uuid))

    if eligible:
        eligible.sort(key=lambda item: (item[0], item[1]))
        return [uuid for _, _, uuid in eligible]
    return [uuid for _, uuid in fallback]


def _select_org_uuid(orgs_payload: Any) -> str | None:
    candidates = _candidate_org_uuids(orgs_payload)
    return candidates[0] if candidates else None


class ClaudeProvider(BaseProvider):
    """Read-only adapter for Claude Code CLI.

    Reads Claude Desktop's cookie read-only on macOS (or uses injected loaders
    in tests) to query claude.ai quota windows without touching CLI OAuth tokens.
    Gracefully degrades with a readable error on non-macOS or when Desktop cookies
    are unavailable.
    """

    name = "claude"
    default_binary = "claude"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_error", re.IGNORECASE),
        re.compile(r"5-hour\s+limit", re.IGNORECASE),
        re.compile(r"weekly\s+limit", re.IGNORECASE),
        re.compile(r"credit\s+balance\s+is\s+too\s+low", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        cookies_db: str | Path | None = None,
        session_key_loader: SessionKeyLoader | None = None,
        http_get_json: HttpGetJsonFn | None = None,
        platform: str | None = None,
        model_catalog_dir: str | Path | None = None,
    ) -> None:
        self._cookies_db = Path(cookies_db).expanduser() if cookies_db is not None else None
        self._session_key_loader = session_key_loader
        self._http_get_json = http_get_json or _default_http_get_json
        self._platform = platform if platform is not None else sys.platform
        self._model_catalog_dir = (
            Path(model_catalog_dir).expanduser() if model_catalog_dir is not None else None
        )

    def _load_session_keys(self, timeout: float) -> list[str]:
        if self._session_key_loader is not None:
            raw = self._session_key_loader()
            if isinstance(raw, str):
                keys = [raw.strip()] if raw.strip() else []
            elif isinstance(raw, Sequence):
                keys = [k.strip() for k in raw if isinstance(k, str) and k.strip()]
            else:
                keys = []
            if not keys:
                raise ClaudeAuthError("Claude session key is empty")
            return list(dict.fromkeys(keys))
        if self._platform != "darwin":
            raise ClaudeAuthError(
                "Claude Desktop read-only cookie probe is only supported on macOS"
            )
        cookies_path = self._cookies_db if self._cookies_db is not None else _default_cookies_db()
        return _read_macos_desktop_session_keys(cookies_path, timeout=timeout)

    def _load_session_key(self, timeout: float) -> str:
        return self._load_session_keys(timeout)[0]

    def _request_json(self, url: str, session_key: str, timeout: float) -> Any:
        status, body = self._http_get_json(url, session_key, timeout)
        body_text = body if isinstance(body, str) else ""
        if status == 403 and "region_unavailable" in body_text:
            raise ClaudeTransientError("Claude API region unavailable (check proxy)")
        if status == 401 or (status == 403 and not body_text.lstrip().startswith("<")):
            raise ClaudeAuthError(f"Claude authentication failed (HTTP {status})")
        if status != 200 or isinstance(body, str):
            raise ClaudeTransientError(f"Claude API returned HTTP {status}")
        return body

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

            try:
                session_keys = self._load_session_keys(float(timeout))
            except ClaudeAuthError as exc:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=False,
                    healthy=False,
                    windows=[],
                    error=str(exc),
                    checked_at=checked_at,
                )

            had_org_response = False
            had_candidate_org = False
            had_empty_usage_200 = False
            last_auth_error: ClaudeAuthError | None = None
            last_transient_error: ClaudeTransientError | None = None

            for session_key in session_keys:
                try:
                    orgs = self._request_json(
                        f"{CLAUDE_API_BASE}/organizations",
                        session_key,
                        float(timeout),
                    )
                except ClaudeAuthError as exc:
                    last_auth_error = exc
                    continue
                except ClaudeTransientError as exc:
                    last_transient_error = exc
                    continue

                had_org_response = True
                org_uuids = _candidate_org_uuids(orgs)
                if not org_uuids:
                    continue
                had_candidate_org = True

                for org_uuid in org_uuids:
                    try:
                        usage = self._request_json(
                            f"{CLAUDE_API_BASE}/organizations/{org_uuid}/usage",
                            session_key,
                            float(timeout),
                        )
                    except ClaudeAuthError as exc:
                        last_auth_error = exc
                        continue
                    except ClaudeTransientError as exc:
                        last_transient_error = exc
                        continue

                    windows = parse_claude_usage_windows(usage)
                    if windows:
                        return ProviderStatus(
                            provider=self.name,
                            installed=True,
                            authenticated=True,
                            healthy=True,
                            windows=windows,
                            error=None,
                            checked_at=checked_at,
                        )
                    had_empty_usage_200 = True

            if had_empty_usage_200:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error="No usable quota windows in Claude usage response",
                    checked_at=checked_at,
                )
            if last_transient_error is not None:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=str(last_transient_error),
                    checked_at=checked_at,
                )
            if had_org_response and not had_candidate_org:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error="No eligible Claude organization found",
                    checked_at=checked_at,
                )
            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=False,
                healthy=False,
                windows=[],
                error=str(last_auth_error or "Claude authentication failed"),
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Claude probe failed: {type(exc).__name__}",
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
        models: list[ModelOption] = [
            ModelOption(
                id="opus",
                label="Opus (常青别名)",
                description="自动跟随最新 Opus 旗舰模型",
                efforts=("low", "medium", "high", "xhigh", "max"),
                is_alias=True,
                source="cli-alias",
            ),
            ModelOption(
                id="sonnet",
                label="Sonnet (常青别名)",
                description="自动跟随最新 Sonnet 均衡模型",
                efforts=("low", "medium", "high", "xhigh", "max"),
                is_alias=True,
                is_default=True,
                source="cli-alias",
            ),
            ModelOption(
                id="haiku",
                label="Haiku (常青别名)",
                description="自动跟随最新 Haiku 高速模型",
                efforts=("low", "medium", "high"),
                is_alias=True,
                source="cli-alias",
            ),
            ModelOption(
                id="fable",
                label="Fable (常青别名)",
                description="自动跟随最新 Fable 深度推理模型",
                efforts=("low", "medium", "high", "xhigh", "max"),
                is_alias=True,
                source="cli-alias",
            ),
        ]

        catalog_dir = (
            self._model_catalog_dir
            if self._model_catalog_dir is not None
            else Path.home() / ".claude" / "cache" / "model-catalog"
        )
        discovered: dict[str, ModelOption] = {}
        order: list[str] = []
        used_cache = False
        if catalog_dir.is_dir():
            parsed_files: list[tuple[float, dict[str, Any]]] = []
            for path in catalog_dir.glob("*.json"):
                if path.name == "published-floor.json":
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                fetched_at = data.get("fetchedAt")
                ts = float(fetched_at) if isinstance(fetched_at, (int, float)) else path.stat().st_mtime
                parsed_files.append((ts, data))
            parsed_files.sort(key=lambda item: item[0], reverse=True)

            for _, data in parsed_files:
                catalog = data.get("catalog")
                cfg = catalog.get("config") if isinstance(catalog, Mapping) else None
                raw_models = cfg.get("models") if isinstance(cfg, Mapping) else None
                if not isinstance(raw_models, list):
                    continue
                used_cache = True
                for item in raw_models:
                    if not isinstance(item, Mapping):
                        continue
                    mid = str(item.get("id") or "").strip()
                    if not mid:
                        continue
                    disabled = bool(item.get("disabled", False))
                    if mid in discovered:
                        if discovered[mid].disabled and not disabled:
                            discovered[mid].disabled = False
                        continue
                    label = str(item.get("name") or mid).strip()
                    desc = str(item.get("description") or "").strip()
                    runtime = item.get("runtime") if isinstance(item.get("runtime"), Mapping) else {}
                    raw_efforts = runtime.get("effort_levels") or []
                    efforts = tuple(str(e).strip() for e in raw_efforts if isinstance(e, str) and e.strip())
                    discovered[mid] = ModelOption(
                        id=mid,
                        label=label,
                        description=desc,
                        efforts=efforts,
                        disabled=disabled,
                        source="model-catalog",
                    )
                    order.append(mid)

        for mid in order:
            models.append(discovered[mid])

        return ProviderModelCatalog(
            provider=self.name,
            models=models,
            source="cli-alias,model-catalog" if used_cache else "cli-alias",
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
            cmd.extend(["--effort", candidate.reasoning_effort])
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
