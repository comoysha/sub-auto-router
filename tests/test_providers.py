from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

from sub_auto_router.models import (
    Candidate,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
)
from sub_auto_router.providers import (
    PROVIDERS,
    AntigravityProvider,
    BaseProvider,
    ClaudeProvider,
    CodexProvider,
    GrokProvider,
    KimiProvider,
    probe_all,
)
from sub_auto_router.state import StateStore


def _make_fake_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def _write_cursor_state_db(path: Path, token_value: str) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
        ("cursorAuth/accessToken", token_value),
    )
    con.commit()
    con.close()


def _encrypt_cursor_safe_storage(plaintext: str, storage_key: str) -> str:
    derived_key = hashlib.pbkdf2_hmac("sha1", storage_key.encode("utf-8"), b"saltysalt", 1003, 16)
    proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-e",
            "-aes-128-cbc",
            "-K",
            derived_key.hex(),
            "-iv",
            "20" * 16,
        ],
        input=plaintext.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    return "cursor-safe-storage:v1:" + base64.b64encode(b"v10" + proc.stdout).decode("ascii")


class _BrokenProvider(BaseProvider):
    name = "broken"
    default_binary = "broken"

    def probe(self, config=None, timeout=10) -> ProviderStatus:
        raise RuntimeError("boom during probe")

    def build_command(self, candidate, args=(), *, config=None) -> list[str]:
        return [self.resolve_binary(config), *args]


class _CountingProvider(BaseProvider):
    name = "counting"
    default_binary = "counting"

    def __init__(self) -> None:
        self.calls = 0

    def probe(self, config=None, timeout=10) -> ProviderStatus:
        self.calls += 1
        return ProviderStatus(
            provider=self.name,
            installed=True,
            authenticated=True,
            healthy=True,
            windows=[QuotaWindow(name="5h", remaining_pct=80.0, window_seconds=18000)],
            checked_at=format_utc(),
        )

    def build_command(self, candidate, args=(), *, config=None) -> list[str]:
        return [self.resolve_binary(config), *args]


class ProviderRegistryAndProbeAllTests(unittest.TestCase):
    def test_registry_contains_all_five_providers(self) -> None:
        self.assertEqual(
            set(PROVIDERS.keys()),
            {"codex", "kimi", "grok", "antigravity", "claude"},
        )
        for name, adapter in PROVIDERS.items():
            self.assertIsInstance(adapter, BaseProvider)
            self.assertEqual(adapter.name, name)

    def test_probe_all_isolates_exceptions_and_uses_cache_and_live_cooldown(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        counting = _CountingProvider()
        broken = _BrokenProvider()
        registry: dict[str, BaseProvider] = {
            "counting": counting,
            "broken": broken,
        }
        config = RouterConfig(
            defaults={"probe_cache_ttl_seconds": 60},
            providers={
                "counting": ProviderConfig(name="counting", binary="counting"),
                "broken": ProviderConfig(name="broken", binary="broken"),
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            statuses1 = probe_all(config, state_store=store, now=now, providers=registry)
            self.assertEqual(counting.calls, 1)
            self.assertTrue(statuses1["counting"].healthy)
            self.assertFalse(statuses1["broken"].healthy)
            self.assertIn("boom during probe", statuses1["broken"].error or "")

            # Put counting in cooldown; cached read should NOT re-probe but MUST show cooldown.
            store.set_cooldown("counting", 600, reason="rate_limit", now=now)
            statuses2 = probe_all(
                config,
                state_store=store,
                refresh=False,
                now=now + timedelta(seconds=10),
                providers=registry,
            )
            self.assertEqual(counting.calls, 1)
            self.assertIsNotNone(statuses2["counting"].cooldown_until)
            self.assertEqual(statuses2["counting"].cooldown_reason, "rate_limit")

            # Clearing cooldown should immediately disappear even while status is cached.
            store.clear_cooldown("counting")
            statuses3 = probe_all(
                config,
                state_store=store,
                refresh=False,
                now=now + timedelta(seconds=20),
                providers=registry,
            )
            self.assertEqual(counting.calls, 1)
            self.assertIsNone(statuses3["counting"].cooldown_until)

            # refresh=True bypasses cache.
            statuses4 = probe_all(
                config,
                state_store=store,
                refresh=True,
                provider_names=["counting"],
                now=now + timedelta(seconds=25),
                providers=registry,
            )
            self.assertEqual(counting.calls, 2)
            self.assertEqual(list(statuses4.keys()), ["counting"])


class CodexProviderTests(unittest.TestCase):
    def test_probe_parses_latest_rate_limits_from_session_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sessions = root / "sessions" / "2026" / "06"
            sessions.mkdir(parents=True)

            older = sessions / "older.jsonl"
            older.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-06-01T10:00:00Z",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "primary": {
                                    "used_percent": 90,
                                    "window_minutes": 300,
                                    "resets_at": "2026-06-01T15:00:00Z",
                                }
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            newer = sessions / "newer.jsonl"
            newer.write_text(
                "\n".join(
                    [
                        "not-json",
                        json.dumps({"timestamp": "2026-06-01T11:00:00Z", "payload": {"type": "other"}}),
                        json.dumps(
                            {
                                "timestamp": "2026-06-01T11:30:00Z",
                                "payload": {
                                    "type": "token_count",
                                    "rate_limits": {
                                        "primary": {
                                            "used_percent": 25.5,
                                            "window_minutes": 300,
                                            "resets_at": 1780335000,
                                        },
                                        "secondary": {
                                            "used_percent": 40,
                                            "window_minutes": 10080,
                                            "resets_at": "2026-06-08T00:00:00Z",
                                        },
                                    },
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            provider = CodexProvider(codex_home=root)
            with mock.patch.object(CodexProvider, "find_binary", return_value="/mock/codex"):
                status = provider.probe()

            self.assertTrue(status.installed)
            self.assertTrue(status.authenticated)
            self.assertTrue(status.healthy)
            self.assertIsNone(status.error)
            self.assertEqual(len(status.windows), 2)
            self.assertEqual(status.windows[0].name, "5h")
            self.assertAlmostEqual(status.windows[0].remaining_pct, 74.5)
            self.assertEqual(status.windows[0].window_seconds, 18000)
            self.assertIsNotNone(status.windows[0].resets_at)
            self.assertEqual(status.windows[1].name, "7d")
            self.assertAlmostEqual(status.windows[1].remaining_pct, 60.0)
            self.assertEqual(status.windows[1].window_seconds, 604800)
            self.assertEqual(status.windows[1].resets_at, "2026-06-08T00:00:00Z")

    def test_probe_prefers_live_app_server_rate_limits_over_session_log(self) -> None:
        def fake_app_server(binary: str, timeout: float):
            self.assertEqual(binary, "/mock/codex")
            return {
                "primary": {
                    "usedPercent": 5,
                    "windowDurationMins": 43200,
                    "resetsAt": 1798723290,
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            provider = CodexProvider(codex_home=tmp, app_server_fn=fake_app_server)
            with mock.patch.object(CodexProvider, "find_binary", return_value="/mock/codex"):
                status = provider.probe()
        self.assertTrue(status.healthy)
        self.assertEqual(len(status.windows), 1)
        self.assertEqual(status.windows[0].name, "30d")
        self.assertAlmostEqual(status.windows[0].remaining_pct, 95.0)
        self.assertEqual(status.windows[0].window_seconds, 43200 * 60)

    def test_probe_missing_binary_and_unauthenticated_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            provider = CodexProvider(codex_home=root)

            with mock.patch.object(CodexProvider, "find_binary", return_value=None):
                missing = provider.probe()
            self.assertFalse(missing.installed)
            self.assertFalse(missing.healthy)

            with mock.patch.object(CodexProvider, "find_binary", return_value="/mock/codex"):
                unauth = provider.probe()
            self.assertTrue(unauth.installed)
            self.assertFalse(unauth.authenticated)
            self.assertFalse(unauth.healthy)

            # auth.json existence check only (never read) -> healthy windowless fallback.
            (root / "auth.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(CodexProvider, "find_binary", return_value="/mock/codex"):
                logged_in = provider.probe()
            self.assertTrue(logged_in.installed)
            self.assertTrue(logged_in.authenticated)
            self.assertTrue(logged_in.healthy)
            self.assertEqual(logged_in.windows, [])

    def test_build_command_and_rate_limit_detection(self) -> None:
        provider = CodexProvider()
        candidate = Candidate(
            provider="codex",
            model="gpt-5.4",
            reasoning_effort="xhigh",
            extra_args=("--full-auto",),
        )
        cmd = provider.build_command(candidate, ["exec", "fix tests"])
        self.assertEqual(
            cmd,
            [
                "codex",
                "--model",
                "gpt-5.4",
                "-c",
                "model_reasoning_effort=xhigh",
                "--full-auto",
                "exec",
                "fix tests",
            ],
        )
        self.assertTrue(provider.is_rate_limit_error(1, "", "Error: usage_limit_reached (HTTP 429)"))
        self.assertFalse(provider.is_rate_limit_error(0, "Explaining HTTP 429 rate limit", ""))


class KimiProviderTests(unittest.TestCase):
    def test_probe_parses_windows_read_only_without_touching_refresh_token(self) -> None:
        now_ts = 1_800_000_000.0
        fresh_jwt = _make_fake_jwt(now_ts + 600)
        calls: list[str] = []

        def fake_post(url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float):
            calls.append(url)
            self.assertEqual(headers.get("Authorization"), f"Bearer {fresh_jwt}")
            if url.endswith("GetUsages"):
                return 200, {
                    "usages": [
                        {
                            "scope": "FEATURE_CODING",
                            "limits": [
                                {
                                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                                    "detail": {
                                        "limit": "100",
                                        "used": "35",
                                        "resetTime": "2026-06-01T17:00:00Z",
                                    },
                                }
                            ],
                        }
                    ],
                    "totalQuota": {"limit": "100", "remaining": "60"},
                }
            return 200, {
                "purchaseSubscription": {
                    "currentStartTime": "2026-05-15T00:00:00Z",
                    "nextBillingTime": "2026-06-14T00:00:00Z",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            original_content = json.dumps(
                {
                    "credentials": {
                        "kimiWeb": {
                            "accessToken": fresh_jwt,
                            "refreshToken": "do-not-consume-refresh-token",
                        }
                    }
                }
            )
            cfg_path.write_text(original_content, encoding="utf-8")

            provider = KimiProvider(
                config_path=cfg_path,
                http_post=fake_post,
                now_fn=lambda: now_ts,
            )
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                status = provider.probe()

            # Read-only guarantee: config file untouched and no refresh endpoint called.
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_content)
            self.assertFalse(any("RefreshToken" in url for url in calls))

            self.assertTrue(status.installed)
            self.assertTrue(status.authenticated)
            self.assertTrue(status.healthy)
            self.assertEqual(len(status.windows), 2)
            self.assertEqual(status.windows[0].name, "5h")
            self.assertAlmostEqual(status.windows[0].remaining_pct, 65.0)
            self.assertEqual(status.windows[0].resets_at, "2026-06-01T17:00:00Z")
            self.assertEqual(status.windows[1].name, "cycle")
            self.assertAlmostEqual(status.windows[1].remaining_pct, 60.0)
            self.assertEqual(status.windows[1].resets_at, "2026-06-14T00:00:00Z")
            self.assertEqual(status.windows[1].window_seconds, 30 * 86400)

    def test_probe_expired_cli_oauth_token_never_refreshes_and_returns_unauthenticated(self) -> None:
        now_ts = 1_800_000_000.0
        expired_jwt = _make_fake_jwt(now_ts - 60)
        http_called = False

        def fail_if_called(*args, **kwargs):
            nonlocal http_called
            http_called = True
            raise AssertionError("HTTP must not be called for expired CLI OAuth token")

        with tempfile.TemporaryDirectory() as tmp:
            cli_cred = Path(tmp) / "kimi-code.json"
            cli_cred.write_text(
                json.dumps(
                    {
                        "access_token": expired_jwt,
                        "refresh_token": "oauth-refresh-must-never-be-consumed",
                    }
                ),
                encoding="utf-8",
            )
            provider = KimiProvider(
                config_path=cli_cred,
                http_post=fail_if_called,
                now_fn=lambda: now_ts,
            )
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                status = provider.probe()

        self.assertFalse(http_called)
        self.assertTrue(status.installed)
        self.assertFalse(status.authenticated)
        self.assertFalse(status.healthy)
        self.assertIn("expired", (status.error or "").lower())

    def test_probe_expired_web_token_disabled_refresh_never_calls_http(self) -> None:
        now_ts = 1_800_000_000.0
        expired_jwt = _make_fake_jwt(now_ts - 60)
        http_called = False

        def fail_if_called(*args, **kwargs):
            nonlocal http_called
            http_called = True
            raise AssertionError("HTTP must not be called when refresh is disabled")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "credentials": {
                            "kimiWeb": {
                                "accessToken": expired_jwt,
                                "refreshToken": "unused-refresh",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            provider = KimiProvider(
                config_path=cfg_path,
                http_post=fail_if_called,
                now_fn=lambda: now_ts,
                allow_non_rotating_refresh=False,
            )
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                status = provider.probe()

        self.assertFalse(http_called)
        self.assertTrue(status.installed)
        self.assertFalse(status.authenticated)
        self.assertFalse(status.healthy)
        self.assertIn("expired", (status.error or "").lower())

    def test_probe_expired_web_token_mints_in_memory_without_writing_config(self) -> None:
        now_ts = 1_800_000_000.0
        expired_jwt = _make_fake_jwt(now_ts - 120)
        minted_jwt = _make_fake_jwt(now_ts + 900)
        calls: list[str] = []

        def fake_post(url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float):
            calls.append(url)
            if url.endswith("RefreshToken"):
                self.assertEqual(payload, {"refreshToken": "web-refresh-token"})
                return 200, {
                    "accessToken": minted_jwt,
                    "refreshToken": "discarded-new-refresh-token",
                }
            self.assertEqual(headers.get("Authorization"), f"Bearer {minted_jwt}")
            if url.endswith("GetUsages"):
                return 200, {
                    "totalQuota": {"limit": "100", "used": "8", "remaining": "92"},
                }
            return 200, {
                "purchaseSubscription": {
                    "currentStartTime": "2026-12-01T00:00:00Z",
                    "nextBillingTime": "2026-12-31T00:00:00Z",
                }
            }

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            original_content = json.dumps(
                {
                    "credentials": {
                        "kimiWeb": {
                            "accessToken": expired_jwt,
                            "refreshToken": "web-refresh-token",
                        }
                    }
                }
            )
            cfg_path.write_text(original_content, encoding="utf-8")
            provider = KimiProvider(
                config_path=cfg_path,
                http_post=fake_post,
                now_fn=lambda: now_ts,
            )
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                first = provider.probe()
                second = provider.probe()

            # Read-only guarantee: desktop config is byte-for-byte untouched.
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_content)

        self.assertTrue(first.healthy)
        self.assertTrue(second.healthy)
        self.assertEqual(len(first.windows), 1)
        self.assertEqual(first.windows[0].name, "cycle")
        self.assertAlmostEqual(first.windows[0].remaining_pct, 92.0)
        # Minted token reused in memory on second probe (only 1 RefreshToken call total).
        self.assertEqual(sum(1 for u in calls if u.endswith("RefreshToken")), 1)

    def test_probe_enumerates_multiple_candidate_paths_and_falls_back_on_401(self) -> None:
        now_ts = 1_800_000_000.0
        newer_bad_jwt = _make_fake_jwt(now_ts + 1200)
        older_good_jwt = _make_fake_jwt(now_ts + 600)
        seen_auth: list[str] = []

        def fake_post(url: str, payload: Mapping[str, Any], headers: Mapping[str, str], timeout: float):
            auth = headers.get("Authorization", "")
            if url.endswith("GetUsages"):
                seen_auth.append(auth)
                if auth == f"Bearer {newer_bad_jwt}":
                    return 401, "unauthorized"
                return 200, {"totalQuota": {"limit": "100", "remaining": "75"}}
            return 200, {}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli_path = root / "kimi-code.json"
            cli_path.write_text(json.dumps({"access_token": newer_bad_jwt}), encoding="utf-8")
            daimon_path = root / "config.json"
            daimon_path.write_text(
                json.dumps({"credentials": {"kimiWeb": {"accessToken": older_good_jwt}}}),
                encoding="utf-8",
            )
            provider = KimiProvider(
                config_paths=[daimon_path, cli_path],
                http_post=fake_post,
                now_fn=lambda: now_ts,
                allow_non_rotating_refresh=False,
            )
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                status = provider.probe()

        self.assertTrue(status.healthy)
        self.assertEqual(seen_auth, [f"Bearer {newer_bad_jwt}", f"Bearer {older_good_jwt}"])
        self.assertEqual(len(status.windows), 1)
        self.assertAlmostEqual(status.windows[0].remaining_pct, 75.0)

    def test_probe_missing_config_and_build_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            provider = KimiProvider(config_path=Path(tmp) / "missing.json")
            with mock.patch.object(KimiProvider, "find_binary", return_value="/mock/kimi"):
                status = provider.probe()
        self.assertTrue(status.installed)
        self.assertFalse(status.authenticated)
        self.assertFalse(status.healthy)

        candidate = Candidate(provider="kimi", model="kimi-for-coding", extra_args=("--yolo",))
        self.assertEqual(
            provider.build_command(candidate, ["-p", "hello"]),
            ["kimi", "--model", "kimi-for-coding", "--yolo", "-p", "hello"],
        )


class GrokProviderTests(unittest.TestCase):
    def test_probe_installed_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            provider = GrokProvider(
                auth_path=Path(tmp) / "missing-auth.json",
                state_db_path=Path(tmp) / "missing-state.vscdb",
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                ok = provider.probe()
            self.assertTrue(ok.installed)
            self.assertTrue(ok.authenticated)
            self.assertTrue(ok.healthy)
            self.assertEqual(ok.windows, [])

            with mock.patch.object(GrokProvider, "find_binary", return_value=None):
                missing = provider.probe()
            self.assertFalse(missing.installed)
            self.assertFalse(missing.authenticated)
            self.assertFalse(missing.healthy)

    def test_probe_reads_grok_session_and_parses_weekly_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "auth.json"
            auth_file.write_text(
                json.dumps({"cursor::session": {"key": "header.payload.sig"}}),
                encoding="utf-8",
            )

            def fake_post(url: str, token: str, timeout: float) -> dict[str, object]:
                self.assertEqual(token, "header.payload.sig")
                if url.endswith("GetCurrentPeriodUsage"):
                    return {"planUsage": {"totalPercentUsed": 38.85}, "billingCycleEnd": 1796784882000}
                return {"planInfo": {"includedUsageResetsAt": 1796784882000}}

            provider = GrokProvider(
                auth_path=auth_file,
                state_db_path=Path(tmp) / "missing.vscdb",
                post_fn=fake_post,
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                status = provider.probe()
            self.assertTrue(status.installed)
            self.assertTrue(status.authenticated)
            self.assertTrue(status.healthy)
            self.assertEqual(len(status.windows), 1)
            self.assertEqual(status.windows[0].name, "weekly")
            self.assertAlmostEqual(status.windows[0].remaining_pct, 61.15)

    def test_probe_falls_back_to_encrypted_cursor_state_db_and_orders_by_exp(self) -> None:
        now_ts = 1_800_000_000.0
        expired_cli = _make_fake_jwt(now_ts - 3600)
        fresh_desktop = _make_fake_jwt(now_ts + 7200)
        storage_key = "test-safe-storage-secret"
        encrypted_blob = _encrypt_cursor_safe_storage(fresh_desktop, storage_key)
        seen_tokens: list[str] = []

        def fake_post(url: str, token: str, timeout: float) -> dict[str, object]:
            if url.endswith("GetCurrentPeriodUsage"):
                seen_tokens.append(token)
                return {"planUsage": {"totalPercentUsed": 20.0}, "billingCycleEnd": 1796784882000}
            return {"planInfo": {"includedUsageResetsAt": 1796784882000}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth_file = root / "auth.json"
            auth_file.write_text(
                json.dumps({"cursor::session": {"key": expired_cli}}),
                encoding="utf-8",
            )
            db_path = root / "state.vscdb"
            _write_cursor_state_db(db_path, encrypted_blob)

            provider = GrokProvider(
                auth_path=auth_file,
                state_db_path=db_path,
                post_fn=fake_post,
                safe_storage_key_loader=lambda: storage_key,
                now_fn=lambda: now_ts,
                platform="darwin",
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                status = provider.probe()

        self.assertTrue(status.healthy)
        self.assertEqual(seen_tokens, [fresh_desktop])
        self.assertEqual(len(status.windows), 1)
        self.assertAlmostEqual(status.windows[0].remaining_pct, 80.0)

    def test_probe_tries_second_candidate_token_after_401_and_errors_when_all_fail(self) -> None:
        now_ts = 1_800_000_000.0
        longer_cli = _make_fake_jwt(now_ts + 86400)
        shorter_desktop = _make_fake_jwt(now_ts + 3600)
        seen_tokens: list[str] = []

        def fallback_post(url: str, token: str, timeout: float) -> dict[str, object]:
            if url.endswith("GetCurrentPeriodUsage"):
                seen_tokens.append(token)
                if token == longer_cli:
                    raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
                return {"planUsage": {"totalPercentUsed": 12.5}}
            return {}

        def all_401_post(url: str, token: str, timeout: float) -> dict[str, object]:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth_file = root / "auth.json"
            auth_file.write_text(
                json.dumps({"cursor::session": {"key": longer_cli}}),
                encoding="utf-8",
            )
            db_path = root / "state.vscdb"
            _write_cursor_state_db(db_path, shorter_desktop)

            provider = GrokProvider(
                auth_path=auth_file,
                state_db_path=db_path,
                post_fn=fallback_post,
                now_fn=lambda: now_ts,
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                ok_status = provider.probe()

            failing_provider = GrokProvider(
                auth_path=auth_file,
                state_db_path=db_path,
                post_fn=all_401_post,
                now_fn=lambda: now_ts,
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                fail_status = failing_provider.probe()

        self.assertTrue(ok_status.healthy)
        self.assertEqual(seen_tokens, [longer_cli, shorter_desktop])
        self.assertAlmostEqual(ok_status.windows[0].remaining_pct, 87.5)
        self.assertFalse(fail_status.authenticated)
        self.assertFalse(fail_status.healthy)
        self.assertIn("401", fail_status.error or "")

    def test_build_command_and_rate_limit(self) -> None:
        provider = GrokProvider()
        candidate = Candidate(
            provider="grok",
            model="grok-4.7",
            reasoning_effort="low",
            extra_args=("--no-memory",),
        )
        self.assertEqual(
            provider.build_command(candidate, ["hello"]),
            ["grok", "--model", "grok-4.7", "--reasoning-effort", "low", "--no-memory", "hello"],
        )
        self.assertTrue(provider.is_rate_limit_error(1, "", "HTTP 429 Too Many Requests"))
        self.assertFalse(provider.is_rate_limit_error(2, "", "invalid CLI flag"))

    def test_probe_retries_once_on_transient_network_error(self) -> None:
        calls = {"n": 0}
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "auth.json"
            auth_file.write_text(
                json.dumps({"cursor::session": {"key": "header.payload.sig"}}),
                encoding="utf-8",
            )

            def flaky_post(url: str, token: str, timeout: float):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise TimeoutError("transient EOF")
                if url.endswith("GetCurrentPeriodUsage"):
                    return {"planUsage": {"totalPercentUsed": 40.0}}
                return {}

            provider = GrokProvider(
                auth_path=auth_file,
                state_db_path=Path(tmp) / "missing.vscdb",
                post_fn=flaky_post,
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                status = provider.probe()
        self.assertTrue(status.healthy)
        self.assertAlmostEqual(status.windows[0].remaining_pct, 60.0)
        self.assertGreaterEqual(calls["n"], 2)


class AntigravityProviderTests(unittest.TestCase):
    def test_probe_parses_usage_json_and_ignores_epoch_and_disabled(self) -> None:
        report = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "window": "5h",
                                    "remaining_fraction": 0.75,
                                    "reset_time": "2026-06-01T15:00:00Z",
                                },
                                {
                                    "window": "weekly",
                                    "remaining_fraction": 0.4,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "window": "unavailable",
                                    "remaining_fraction": 0.5,
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "window": "5h",
                                    "remaining_fraction": 1.0,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                },
                                {
                                    "window": "weekly",
                                    "remaining_fraction": 0.0,
                                    "disabled": True,
                                },
                            ],
                        },
                    ]
                },
            },
        }
        proc = subprocess.CompletedProcess(
            args=["agy"], returncode=0, stdout=json.dumps(report), stderr=""
        )
        provider = AntigravityProvider(command_runner=lambda cmd, timeout: proc)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            status = provider.probe(timeout=15)

        self.assertTrue(status.installed)
        self.assertTrue(status.authenticated)
        self.assertTrue(status.healthy)
        by_name = {w.name: w for w in status.windows}
        self.assertEqual(
            set(by_name.keys()),
            {"Gemini Models/5h", "Gemini Models/weekly", "Claude and GPT models/5h"},
        )
        self.assertAlmostEqual(by_name["Gemini Models/5h"].remaining_pct, 75.0)
        self.assertEqual(by_name["Gemini Models/5h"].resets_at, "2026-06-01T15:00:00Z")
        self.assertAlmostEqual(by_name["Gemini Models/weekly"].remaining_pct, 40.0)
        self.assertIsNone(by_name["Gemini Models/weekly"].resets_at)
        self.assertAlmostEqual(by_name["Claude and GPT models/5h"].remaining_pct, 100.0)

    def test_probe_uses_native_usage_command_and_classifies_network_error(self) -> None:
        seen: list[list[str]] = []

        def runner(cmd: list[str], timeout: float):
            seen.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="", stderr="dial tcp: network is unreachable"
            )

        provider = AntigravityProvider(command_runner=runner)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            status = provider.probe(timeout=5)
        self.assertEqual(seen[0], ["/mock/agy", "usage", "--json"])
        self.assertTrue(status.authenticated)
        self.assertFalse(status.healthy)
        self.assertIn("network", status.error or "")

    def test_probe_auth_failure_marks_unauthenticated(self) -> None:
        proc = subprocess.CompletedProcess(
            args=["agy"], returncode=1, stdout="", stderr="Not logged in"
        )
        provider = AntigravityProvider(command_runner=lambda cmd, timeout: proc)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            status = provider.probe(timeout=5)
        self.assertFalse(status.authenticated)

    def test_probe_timeout_and_build_command_with_effort(self) -> None:
        def timeout_runner(cmd: list[str], timeout: float):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        provider = AntigravityProvider(command_runner=timeout_runner)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            status = provider.probe(timeout=5)
        self.assertTrue(status.installed)
        self.assertFalse(status.healthy)
        self.assertIn("timed out", (status.error or "").lower())

        candidate = Candidate(
            provider="antigravity",
            model="gemini-2.5-pro",
            reasoning_effort="high",
            extra_args=("--sandbox",),
        )
        self.assertEqual(
            provider.build_command(candidate, ["-p", "hi"]),
            ["agy", "--model", "gemini-2.5-pro", "--effort", "high", "--sandbox", "-p", "hi"],
        )

    def test_probe_retries_on_transient_eof_and_succeeds(self) -> None:
        attempts = {"n": 0}
        good_report = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": 0.7, "reset_time": "2026-12-03T15:00:00Z"}
                            ],
                        }
                    ]
                },
            },
        }

        def flaky_runner(cmd: list[str], timeout: float):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Get userinfo: EOF")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(good_report), stderr="")

        provider = AntigravityProvider(command_runner=flaky_runner, attempts=2)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            status = provider.probe(timeout=15)
        self.assertTrue(status.healthy)
        self.assertEqual(attempts["n"], 2)
        self.assertAlmostEqual(status.windows[0].remaining_pct, 70.0)


class ClaudeProviderTests(unittest.TestCase):
    def test_probe_non_macos_and_missing_cookie_db_degrade_gracefully(self) -> None:
        linux_provider = ClaudeProvider(platform="linux")
        with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
            linux_status = linux_provider.probe()
        self.assertTrue(linux_status.installed)
        self.assertFalse(linux_status.authenticated)
        self.assertFalse(linux_status.healthy)
        self.assertIn("macOS", linux_status.error or "")

        with tempfile.TemporaryDirectory() as tmp:
            mac_provider = ClaudeProvider(
                platform="darwin",
                cookies_db=Path(tmp) / "missing_cookies",
            )
            with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
                mac_status = mac_provider.probe()
        self.assertTrue(mac_status.installed)
        self.assertFalse(mac_status.authenticated)
        self.assertFalse(mac_status.healthy)
        self.assertIn("cookie", (mac_status.error or "").lower())

    def test_probe_with_injected_loader_parses_percentage_points_correctly(self) -> None:
        secret_key = "sk-ant-test-redacted-secret"

        def fake_get(url: str, session_key: str, timeout: float):
            self.assertEqual(session_key, secret_key)
            if url.endswith("/organizations"):
                return 200, [
                    {"uuid": "org-other", "capabilities": ["api"]},
                    {"uuid": "org-chat-1", "capabilities": ["chat", "claude_max"]},
                ]
            if url.endswith("/organizations/org-chat-1/usage"):
                return 200, {
                    "five_hour": {
                        "utilization": 1.0,  # 1% used -> 99% remaining (NOT 0%)
                        "resets_at": "2026-06-01T16:00:00Z",
                    },
                    "seven_day": {
                        "utilization": 42.5,
                        "resets_at": "2026-06-07T00:00:00Z",
                    },
                }
            raise AssertionError(f"Unexpected URL: {url}")

        provider = ClaudeProvider(
            session_key_loader=lambda: secret_key,
            http_get_json=fake_get,
        )
        with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
            status = provider.probe()

        self.assertTrue(status.installed)
        self.assertTrue(status.authenticated)
        self.assertTrue(status.healthy)
        self.assertEqual(len(status.windows), 2)
        self.assertEqual(status.windows[0].name, "5h")
        self.assertAlmostEqual(status.windows[0].remaining_pct, 99.0)
        self.assertEqual(status.windows[0].window_seconds, 18000)
        self.assertEqual(status.windows[1].name, "7d")
        self.assertAlmostEqual(status.windows[1].remaining_pct, 57.5)
        self.assertEqual(status.windows[1].window_seconds, 604800)

    def test_probe_enumerates_multiple_orgs_and_falls_back_to_limits_array(self) -> None:
        secret_key = "sk-ant-test-multi-org"
        visited_urls: list[str] = []

        def fake_get(url: str, session_key: str, timeout: float):
            visited_urls.append(url)
            self.assertEqual(session_key, secret_key)
            if url.endswith("/organizations"):
                return 200, [
                    {"uuid": "org-free-chat", "capabilities": ["chat"], "billing_type": "none"},
                    {"uuid": "org-api-only", "capabilities": ["api"]},
                    {"uuid": "org-paid-chat", "capabilities": ["chat"], "billing_type": "stripe_subscription"},
                ]
            if url.endswith("/organizations/org-paid-chat/usage"):
                return 200, {
                    "five_hour": None,
                    "seven_day": None,
                    "limits": [],
                }
            if url.endswith("/organizations/org-free-chat/usage"):
                return 200, {
                    "five_hour": None,
                    "seven_day": None,
                    "limits": [
                        {
                            "kind": "session",
                            "group": "session",
                            "percent": 15,
                            "resets_at": "2026-06-01T16:00:00Z",
                            "scope": None,
                        },
                        {
                            "kind": "weekly_all",
                            "group": "weekly",
                            "percent": 30,
                            "resets_at": "2026-06-07T00:00:00Z",
                            "scope": None,
                        },
                    ],
                }
            if url.endswith("/organizations/org-api-only/usage"):
                return 403, '{"error": "forbidden"}'
            raise AssertionError(f"Unexpected URL: {url}")

        provider = ClaudeProvider(
            session_key_loader=lambda: secret_key,
            http_get_json=fake_get,
        )
        with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
            status = provider.probe()

        self.assertTrue(status.healthy)
        # Paid chat org tried before free chat org, then falls through to org with usable limits[].
        self.assertEqual(
            visited_urls,
            [
                "https://claude.ai/api/organizations",
                "https://claude.ai/api/organizations/org-paid-chat/usage",
                "https://claude.ai/api/organizations/org-free-chat/usage",
            ],
        )
        self.assertEqual(len(status.windows), 2)
        self.assertEqual(status.windows[0].name, "5h")
        self.assertAlmostEqual(status.windows[0].remaining_pct, 85.0)
        self.assertEqual(status.windows[1].name, "7d")
        self.assertAlmostEqual(status.windows[1].remaining_pct, 70.0)

    def test_probe_falls_back_across_multiple_session_keys_on_401(self) -> None:
        stale_key = "sk-ant-stale-cookie"
        valid_key = "sk-ant-valid-cookie"
        seen_keys: list[str] = []

        def fake_get(url: str, session_key: str, timeout: float):
            seen_keys.append(session_key)
            if session_key == stale_key:
                return 401, "Unauthorized"
            if url.endswith("/organizations"):
                return 200, [{"uuid": "org-max", "capabilities": ["chat", "claude_max"]}]
            return 200, {"five_hour": {"utilization": 25.0}}

        provider = ClaudeProvider(
            session_key_loader=lambda: [stale_key, valid_key],
            http_get_json=fake_get,
        )
        with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
            status = provider.probe()

        self.assertTrue(status.healthy)
        self.assertEqual(seen_keys, [stale_key, valid_key, valid_key])
        self.assertEqual(len(status.windows), 1)
        self.assertAlmostEqual(status.windows[0].remaining_pct, 75.0)

    def test_probe_auth_401_never_leaks_secret_and_build_command(self) -> None:
        secret_key = "sk-ant-do-not-leak-me"
        provider = ClaudeProvider(
            session_key_loader=lambda: secret_key,
            http_get_json=lambda url, key, timeout: (401, "Unauthorized"),
        )
        with mock.patch.object(ClaudeProvider, "find_binary", return_value="/mock/claude"):
            status = provider.probe()

        self.assertTrue(status.installed)
        self.assertFalse(status.authenticated)
        self.assertFalse(status.healthy)
        self.assertNotIn(secret_key, status.error or "")

        candidate = Candidate(
            provider="claude",
            model="claude-sonnet-4-6",
            reasoning_effort="high",
            extra_args=("--print",),
        )
        self.assertEqual(
            provider.build_command(candidate, ["explain this"]),
            [
                "claude",
                "--model",
                "claude-sonnet-4-6",
                "--effort",
                "high",
                "--print",
                "explain this",
            ],
        )
        self.assertTrue(provider.is_rate_limit_error(1, "", "API error: rate_limit_error"))


if __name__ == "__main__":
    unittest.main()
