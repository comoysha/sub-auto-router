from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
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
from sub_auto_router.providers.base import BaseProvider

API_BASE = "https://api2.cursor.sh/aiserver.v1.DashboardService"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
WEEKLY_WINDOW_SECONDS = 7 * 86400
SAFE_STORAGE_SERVICE = "Cursor Safe Storage"
SAFE_STORAGE_PREFIX = "cursor-safe-storage:v1:"

JsonPostFn = Callable[[str, str, float], dict[str, Any]]
SafeStorageKeyLoader = Callable[[], str]


class GrokAuthError(RuntimeError):
    """Explicit Grok/Cursor local credential decryption or auth failure."""


def _resolve_grok_auth_path() -> Path:
    grok_home = os.environ.get("GROK_HOME", "").strip()
    if grok_home:
        return Path(grok_home).expanduser() / "auth.json"
    return Path.home() / ".grok" / "auth.json"


def _resolve_cursor_state_db_path(platform: str | None = None) -> Path:
    plat = platform if platform is not None else sys.platform
    home = Path.home()
    if plat == "darwin":
        return home / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    return home / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def _jwt_exp(token: str) -> float | None:
    """Decode only the numeric JWT exp claim in memory without logging or verifying signature."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        segment = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        exp = payload.get("exp") if isinstance(payload, dict) else None
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            return float(exp)
    except Exception:
        pass
    return None


def _read_macos_cursor_safe_storage_key(timeout: float = 10.0) -> str:
    """Read Electron safeStorage password from macOS Keychain (READ ONLY)."""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", SAFE_STORAGE_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        raise GrokAuthError(
            f"Unable to access macOS Keychain for Cursor Safe Storage: {type(exc).__name__}"
        ) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GrokAuthError("Cursor Safe Storage keychain entry unavailable")
    return proc.stdout.strip()


def _decrypt_cursor_safe_storage(
    blob: str,
    *,
    key_loader: SafeStorageKeyLoader | None = None,
    platform: str | None = None,
    timeout: float = 10.0,
) -> str:
    """Decrypt a ``cursor-safe-storage:v1:`` value into plaintext JWT (READ ONLY)."""
    if not isinstance(blob, str) or not blob:
        return ""
    if not blob.startswith(SAFE_STORAGE_PREFIX):
        return blob
    try:
        raw = base64.b64decode(blob[len(SAFE_STORAGE_PREFIX):], validate=False)
    except Exception as exc:
        raise GrokAuthError("Cursor accessToken ciphertext is corrupted") from exc
    if not raw.startswith(b"v10") or len(raw) <= 3:
        raise GrokAuthError("Cursor accessToken does not have a valid v10 prefix")

    if key_loader is not None:
        storage_key = key_loader()
        if not isinstance(storage_key, str) or not storage_key.strip():
            raise GrokAuthError("Cursor Safe Storage key is empty")
        storage_key = storage_key.strip()
    else:
        plat = platform if platform is not None else sys.platform
        if plat != "darwin":
            raise GrokAuthError("Encrypted Cursor desktop token decryption is only supported on macOS")
        storage_key = _read_macos_cursor_safe_storage_key(timeout=timeout)

    derived_key = hashlib.pbkdf2_hmac("sha1", storage_key.encode("utf-8"), b"saltysalt", 1003, 16)
    proc = subprocess.run(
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
        input=raw[3:],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    plaintext = proc.stdout
    if proc.returncode != 0 or not plaintext:
        raise GrokAuthError("Failed to decrypt Cursor desktop accessToken")
    pad_len = plaintext[-1]
    if 0 < pad_len <= 16 and pad_len <= len(plaintext):
        plaintext = plaintext[:-pad_len]
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GrokAuthError("Decrypted Cursor desktop accessToken is not valid UTF-8") from exc


def _read_cursor_desktop_token(
    state_db_path: Path | None = None,
    *,
    key_loader: SafeStorageKeyLoader | None = None,
    platform: str | None = None,
    timeout: float = 10.0,
) -> str | None:
    """Read and decrypt Cursor desktop access JWT from state.vscdb (READ ONLY).

    Never reads refresh tokens and never writes to state.vscdb.
    """
    db_path = state_db_path if state_db_path is not None else _resolve_cursor_state_db_path(platform)
    if not db_path.is_file():
        return None

    row = None
    last_err: sqlite3.Error | None = None
    for uri_suffix in ("mode=ro", "immutable=1"):
        try:
            con = sqlite3.connect(f"file:{db_path}?{uri_suffix}", uri=True)
            try:
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key=?",
                    ("cursorAuth/accessToken",),
                ).fetchone()
            finally:
                con.close()
            last_err = None
            break
        except sqlite3.Error as exc:
            last_err = exc
    if last_err is not None:
        return None

    raw_val = (row[0] if row else None) or ""
    if not isinstance(raw_val, str) or not raw_val.strip():
        return None
    plain = _decrypt_cursor_safe_storage(
        raw_val.strip(),
        key_loader=key_loader,
        platform=platform,
        timeout=timeout,
    ).strip()
    if not plain or plain.count(".") != 2:
        raise GrokAuthError("Cursor desktop accessToken is not a valid JWT")
    return plain


def _sort_candidate_tokens(tokens: Sequence[str], *, now: float) -> list[str]:
    """Deduplicate and order candidate JWTs: unexpired (longest TTL first), unknown exp, expired."""
    ranked: list[tuple[int, float | None, str]] = []
    seen: set[str] = set()
    for idx, tok in enumerate(tokens):
        if not tok or tok in seen:
            continue
        seen.add(tok)
        ranked.append((idx, _jwt_exp(tok), tok))

    def sort_key(item: tuple[int, float | None, str]) -> tuple[int, float, int]:
        idx, exp, _ = item
        if exp is None:
            return (0, 0.0, idx)
        if exp > now:
            return (0, -exp, idx)
        return (1, -exp, idx)

    ranked.sort(key=sort_key)
    return [tok for _, _, tok in ranked]


def _read_grok_session_token(auth_path: Path | None = None) -> str | None:
    """Read Grok Build CLI session JWT from ~/.grok/auth.json (READ ONLY)."""
    path = auth_path or _resolve_grok_auth_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    session = data.get("cursor::session")
    if not isinstance(session, dict) or not isinstance(session.get("key"), str):
        session = next(
            (
                v
                for v in data.values()
                if isinstance(v, dict)
                and isinstance(v.get("key"), str)
                and "cursor" in str(v.get("oidc_issuer", "")).lower()
            ),
            None,
        )
    tok = ((session or {}).get("key") or "").strip()
    if not tok or tok.count(".") != 2:
        return None
    return tok


def _post_json(url: str, token: str, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Connect-Protocol-Version": "1",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def _ms_to_iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        ms = float(value)
    except (TypeError, ValueError):
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            return format_utc(datetime.fromisoformat(raw).astimezone(timezone.utc))
        except Exception:
            return None
    if ms > 1e12:
        ms /= 1000.0
    return format_utc(datetime.fromtimestamp(ms, timezone.utc))


def parse_grok_usage(period: dict[str, Any], plan: dict[str, Any] | None = None) -> list[QuotaWindow]:
    usage = (period or {}).get("planUsage") or {}
    used = usage.get("totalPercentUsed")
    if used is None:
        used = usage.get("autoPercentUsed")
    if used is None:
        return []
    try:
        used_pct = float(used)
    except (TypeError, ValueError):
        return []

    remaining_pct = max(0.0, min(100.0, round(100.0 - used_pct, 2)))
    plan_info = (plan or {}).get("planInfo") or {}
    resets_at = _ms_to_iso(plan_info.get("includedUsageResetsAt")) or _ms_to_iso(
        (period or {}).get("billingCycleEnd")
    )
    return [
        QuotaWindow(
            name="weekly",
            remaining_pct=remaining_pct,
            resets_at=resets_at,
            window_seconds=WEEKLY_WINDOW_SECONDS,
        )
    ]


class GrokProvider(BaseProvider):
    """Adapter for Grok Build CLI with read-only ~/.grok/auth.json + Cursor state.vscdb probe."""

    name = "grok"
    default_binary = "grok"
    extra_rate_limit_patterns = (
        re.compile(r"rate_limit_exceeded", re.IGNORECASE),
        re.compile(r"monthly\s+spending\s+limit", re.IGNORECASE),
    )

    def __init__(
        self,
        *,
        auth_path: Path | str | None = None,
        state_db_path: Path | str | None = None,
        post_fn: JsonPostFn | None = None,
        safe_storage_key_loader: SafeStorageKeyLoader | None = None,
        now_fn: Callable[[], float] | None = None,
        platform: str | None = None,
        grok_home: Path | str | None = None,
        models_runner: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._auth_path = Path(auth_path).expanduser() if auth_path is not None else None
        self._state_db_path = Path(state_db_path).expanduser() if state_db_path is not None else None
        self._post_fn = post_fn or _post_json
        self._safe_storage_key_loader = safe_storage_key_loader
        self._now_fn = now_fn or time.time
        self._platform = platform if platform is not None else sys.platform
        self._grok_home = Path(grok_home).expanduser() if grok_home is not None else None
        self._models_runner = models_runner

    def _candidate_tokens(self, timeout: float) -> tuple[list[str], str | None]:
        """Collect and sort candidate JWTs from ~/.grok/auth.json and Cursor state.vscdb (READ ONLY)."""
        raw_tokens: list[str] = []
        auth_errors: list[str] = []

        cli_tok = _read_grok_session_token(self._auth_path)
        if cli_tok:
            raw_tokens.append(cli_tok)

        try:
            desktop_tok = _read_cursor_desktop_token(
                self._state_db_path,
                key_loader=self._safe_storage_key_loader,
                platform=self._platform,
                timeout=timeout,
            )
            if desktop_tok:
                raw_tokens.append(desktop_tok)
        except GrokAuthError as exc:
            auth_errors.append(str(exc))

        ordered = _sort_candidate_tokens(raw_tokens, now=self._now_fn())
        if not ordered and auth_errors:
            return [], auth_errors[0]
        return ordered, None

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

            tokens, auth_error = self._candidate_tokens(float(timeout))
            if not tokens:
                if auth_error:
                    return ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=False,
                        healthy=False,
                        windows=[],
                        error=auth_error,
                        checked_at=checked_at,
                    )
                # Fall back to windowless healthy mode when no local session JWT is present.
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[],
                    error=None,
                    checked_at=checked_at,
                )

            last_auth_code: int | None = None
            last_transient_error: ProviderStatus | None = None
            for token in tokens:
                for attempt in range(2):
                    try:
                        period = self._post_fn(f"{API_BASE}/GetCurrentPeriodUsage", token, timeout)
                        try:
                            plan = self._post_fn(f"{API_BASE}/GetPlanInfo", token, timeout)
                        except Exception:
                            plan = {}
                        windows = parse_grok_usage(period, plan)
                        return ProviderStatus(
                            provider=self.name,
                            installed=True,
                            authenticated=True,
                            healthy=True,
                            windows=windows,
                            error=None,
                            checked_at=checked_at,
                        )
                    except urllib.error.HTTPError as exc:
                        if exc.code in (401, 403):
                            last_auth_code = int(exc.code)
                            break
                        last_transient_error = ProviderStatus(
                            provider=self.name,
                            installed=True,
                            authenticated=True,
                            healthy=False,
                            windows=[],
                            error=f"Grok usage API error (HTTP {exc.code})",
                            checked_at=checked_at,
                        )
                        if attempt == 0 and exc.code in (408, 429, 500, 502, 503, 504):
                            continue
                        return last_transient_error
                    except Exception as exc:
                        last_transient_error = ProviderStatus(
                            provider=self.name,
                            installed=True,
                            authenticated=True,
                            healthy=False,
                            windows=[],
                            error=f"Grok usage probe failed: {type(exc).__name__}",
                            checked_at=checked_at,
                        )
                        if attempt == 0:
                            continue
                        return last_transient_error

            if last_transient_error is not None and last_auth_code is None:
                return last_transient_error

            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=False,
                healthy=False,
                windows=[],
                error=f"Grok session unauthorized (HTTP {last_auth_code or 401})",
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Grok probe failed: {type(exc).__name__}",
                installed=False,
                authenticated=False,
            )

    def _resolve_grok_home(self) -> Path:
        if self._grok_home is not None:
            return self._grok_home
        if self._auth_path is not None:
            return self._auth_path.parent
        env_home = os.environ.get("GROK_HOME", "").strip()
        if env_home:
            return Path(env_home).expanduser()
        return Path.home() / ".grok"

    def list_models(
        self,
        config: ProviderConfig | RouterConfig | None = None,
        timeout: float = 15,
    ) -> ProviderModelCatalog:
        checked_at = format_utc(utc_now())
        grok_home = self._resolve_grok_home()
        seen: set[str] = set()
        models: list[ModelOption] = []
        sources: list[str] = []

        # 1. agent-host/models_cache.json
        cache_path = grok_home / "agent-host" / "models_cache.json"
        if cache_path.is_file():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                raw_models = raw.get("models") if isinstance(raw, Mapping) else None
                if isinstance(raw_models, Mapping):
                    sources.append("models_cache.json")
                    for item in raw_models.values():
                        if not isinstance(item, Mapping):
                            continue
                        mid = str(item.get("name") or item.get("serverModelName") or "").strip()
                        if not mid or mid in seen:
                            continue
                        seen.add(mid)
                        label = str(item.get("clientDisplayName") or mid).strip()
                        efforts: list[str] = []
                        for pdef in item.get("parameterDefinitions") or []:
                            if not isinstance(pdef, Mapping) or pdef.get("id") != "reasoning_effort":
                                continue
                            enum_vals = (
                                (pdef.get("parameterType") or {})
                                .get("enumParameter", {})
                                .get("values", [])
                            )
                            for v in enum_vals:
                                val = v.get("value") if isinstance(v, Mapping) else v
                                if isinstance(val, str) and val.strip() and val.strip() not in efforts:
                                    efforts.append(val.strip())
                        models.append(
                            ModelOption(
                                id=mid,
                                label=label,
                                efforts=tuple(efforts),
                                is_default=bool(item.get("defaultOn", False)),
                                source="models_cache.json",
                            )
                        )
            except (OSError, json.JSONDecodeError):
                pass

        # 2. build-desktop/model-catalog.json
        catalog_path = grok_home / "build-desktop" / "model-catalog.json"
        if catalog_path.is_file():
            try:
                raw = json.loads(catalog_path.read_text(encoding="utf-8"))
                accounts = raw.get("accounts") if isinstance(raw, Mapping) else None
                if isinstance(accounts, Mapping):
                    for acct in accounts.values():
                        if not isinstance(acct, Mapping):
                            continue
                        opts = (
                            (((acct.get("slots") or {}).get("catalog") or {}).get("value") or {})
                            .get("options")
                        )
                        if not isinstance(opts, list):
                            continue
                        if "model-catalog.json" not in sources:
                            sources.append("model-catalog.json")
                        for opt in opts:
                            if not isinstance(opt, Mapping):
                                continue
                            mid = str(opt.get("id") or "").strip()
                            if not mid or mid in seen:
                                continue
                            seen.add(mid)
                            label = str(opt.get("label") or mid).strip()
                            models.append(
                                ModelOption(
                                    id=mid,
                                    label=label,
                                    is_alias=(mid == "default"),
                                    source="model-catalog.json",
                                )
                            )
                        break
            except (OSError, json.JSONDecodeError):
                pass

        # 3. Fallback to `grok models` CLI output when no local cache was found
        if not models:
            binary_path = self.find_binary(config)
            if binary_path:
                try:
                    runner = self._models_runner or (
                        lambda cmd, t: subprocess.run(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=t,
                            check=False,
                        )
                    )
                    proc = runner([binary_path, "models"], float(timeout))
                    if proc.returncode == 0 and proc.stdout:
                        sources.append("grok-cli")
                        for line in proc.stdout.splitlines():
                            m = re.match(r"^\s*([*-])\s+([A-Za-z0-9._:/-]+)(.*)$", line)
                            if not m:
                                continue
                            mid = m.group(2).strip()
                            if not mid or mid in seen:
                                continue
                            seen.add(mid)
                            is_default = m.group(1) == "*" or "(default)" in m.group(3)
                            models.append(
                                ModelOption(
                                    id=mid,
                                    label=mid,
                                    is_default=is_default,
                                    source="grok-cli",
                                )
                            )
                except Exception:
                    pass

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
            cmd.extend(["--reasoning-effort", candidate.reasoning_effort])
        if candidate.extra_args:
            cmd.extend(candidate.extra_args)
        if args:
            cmd.extend(args)
        return cmd
