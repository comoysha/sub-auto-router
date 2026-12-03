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
    ProviderConfig,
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

SessionKeyLoader = Callable[[], str]
HttpGetJsonFn = Callable[[str, str, float], tuple[int, Any]]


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


def _read_macos_desktop_session_key(cookies_db: Path, timeout: float = 10.0) -> str:
    """Decrypt Claude Desktop's sessionKey cookie strictly read-only on macOS.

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
            row = con.execute(
                "select encrypted_value from cookies "
                "where name='sessionKey' and host_key like '%claude.ai%'"
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise ClaudeAuthError(f"Failed to read Claude Desktop cookies database: {exc}") from exc

    if not row or not row[0]:
        raise ClaudeAuthError("Claude Desktop sessionKey cookie not found")
    encrypted = bytes(row[0])
    if len(encrypted) <= 3:
        raise ClaudeAuthError("Claude Desktop sessionKey cookie has invalid length")

    derived_key = hashlib.pbkdf2_hmac("sha1", storage_key.encode("utf-8"), b"saltysalt", 1003, 16)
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
        raise ClaudeAuthError("Failed to decrypt Claude Desktop sessionKey cookie")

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

    raise ClaudeAuthError("Decrypted Claude Desktop cookie is not a valid sessionKey")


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
    for field_name in ("utilization", "used_pct", "usedPercent", "percent_used", "usage"):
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


def parse_claude_usage_windows(payload: Any) -> list[QuotaWindow]:
    """Parse 5h and 7d quota windows from claude.ai `/usage` response."""
    if not isinstance(payload, Mapping) or payload.get("error"):
        return []
    windows: list[QuotaWindow] = []
    five_hour = _extract_claude_window(
        payload, ("five_hour", "fiveHour"), "5h", FIVE_HOUR_SECONDS
    )
    if five_hour is not None:
        windows.append(five_hour)
    seven_day = _extract_claude_window(
        payload, ("seven_day", "sevenDay"), "7d", SEVEN_DAY_SECONDS
    )
    if seven_day is not None:
        windows.append(seven_day)
    return windows


def _select_org_uuid(orgs_payload: Any) -> str | None:
    if not isinstance(orgs_payload, list):
        return None
    for org in orgs_payload:
        if not isinstance(org, Mapping):
            continue
        caps = org.get("capabilities") or []
        if isinstance(caps, list) and any(c in caps for c in ("chat", "claude_max", "claude_pro")):
            uuid = org.get("uuid")
            if isinstance(uuid, str) and uuid.strip():
                return uuid.strip()
    for org in orgs_payload:
        if isinstance(org, Mapping):
            uuid = org.get("uuid")
            if isinstance(uuid, str) and uuid.strip():
                return uuid.strip()
    return None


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
    ) -> None:
        self._cookies_db = Path(cookies_db).expanduser() if cookies_db is not None else None
        self._session_key_loader = session_key_loader
        self._http_get_json = http_get_json or _default_http_get_json
        self._platform = platform if platform is not None else sys.platform

    def _load_session_key(self, timeout: float) -> str:
        if self._session_key_loader is not None:
            key = self._session_key_loader()
            if not isinstance(key, str) or not key.strip():
                raise ClaudeAuthError("Claude session key is empty")
            return key.strip()
        if self._platform != "darwin":
            raise ClaudeAuthError(
                "Claude Desktop read-only cookie probe is only supported on macOS"
            )
        cookies_path = self._cookies_db if self._cookies_db is not None else _default_cookies_db()
        return _read_macos_desktop_session_key(cookies_path, timeout=timeout)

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
                session_key = self._load_session_key(float(timeout))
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

            try:
                orgs = self._request_json(
                    f"{CLAUDE_API_BASE}/organizations",
                    session_key,
                    float(timeout),
                )
                org_uuid = _select_org_uuid(orgs)
                if not org_uuid:
                    return ProviderStatus(
                        provider=self.name,
                        installed=True,
                        authenticated=True,
                        healthy=False,
                        windows=[],
                        error="No eligible Claude organization found",
                        checked_at=checked_at,
                    )
                usage = self._request_json(
                    f"{CLAUDE_API_BASE}/organizations/{org_uuid}/usage",
                    session_key,
                    float(timeout),
                )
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
            except ClaudeTransientError as exc:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error=str(exc),
                    checked_at=checked_at,
                )

            windows = parse_claude_usage_windows(usage)
            if not windows:
                return ProviderStatus(
                    provider=self.name,
                    installed=True,
                    authenticated=True,
                    healthy=False,
                    windows=[],
                    error="No usable quota windows in Claude usage response",
                    checked_at=checked_at,
                )

            return ProviderStatus(
                provider=self.name,
                installed=True,
                authenticated=True,
                healthy=True,
                windows=windows,
                error=None,
                checked_at=checked_at,
            )
        except Exception as exc:
            return self.make_error_status(
                f"Claude probe failed: {type(exc).__name__}",
                installed=False,
                authenticated=False,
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
