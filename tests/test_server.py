from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sub_auto_router.config import load_config, save_config
from sub_auto_router.models import (
    Candidate,
    ProfileConfig,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouteEvent,
    RouterConfig,
    format_utc,
)
from sub_auto_router.server import create_server, format_mobile_usage
from sub_auto_router.state import StateStore


def _build_test_config() -> RouterConfig:
    return RouterConfig(
        version=1,
        defaults={
            "profile": "coding",
            "reserve_pct": 5.0,
            "probe_cache_ttl_seconds": 60,
            "cooldown_seconds": 900,
        },
        providers={
            "codex": ProviderConfig(name="codex", enabled=True, binary="codex", reserve_pct=5.0),
            "claude": ProviderConfig(name="claude", enabled=True, binary="claude", reserve_pct=5.0),
            "kimi": ProviderConfig(name="kimi", enabled=False, binary="kimi", reserve_pct=5.0),
        },
        profiles={
            "coding": ProfileConfig(
                name="coding",
                strategy="fallback",
                description="Primary coding profile",
                candidates=[
                    Candidate(provider="codex", model="gpt-5.4", reasoning_effort="high"),
                    Candidate(provider="claude", model="claude-sonnet-4-6", reasoning_effort="medium"),
                ],
            ),
            "burn-quota": ProfileConfig(
                name="burn-quota",
                strategy="burn-first",
                candidates=[
                    Candidate(provider="codex", model="gpt-5.4", reasoning_effort="xhigh"),
                    Candidate(provider="claude", model="claude-opus-4-6", reasoning_effort="high"),
                ],
            ),
        },
    )


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


class UsageTextTests(unittest.TestCase):
    def test_format_mobile_usage_includes_windows_reset_and_cooldown(self) -> None:
        now = datetime(2026, 5, 1, 10, 0, 0, tzinfo=timezone.utc)
        config = _build_test_config()
        statuses = {
            "codex": ProviderStatus(
                provider="codex",
                installed=True,
                authenticated=True,
                healthy=True,
                windows=[
                    QuotaWindow(
                        name="5h",
                        remaining_pct=72.0,
                        resets_at=format_utc(now + timedelta(hours=2, minutes=15)),
                    )
                ],
            ),
            "claude": ProviderStatus(
                provider="claude",
                installed=True,
                authenticated=True,
                healthy=True,
                windows=[
                    QuotaWindow(
                        name="7d",
                        remaining_pct=40.0,
                        resets_at=format_utc(now + timedelta(days=2, hours=3)),
                    )
                ],
                cooldown_until=format_utc(now + timedelta(minutes=12)),
                cooldown_reason="rate_limit",
            ),
        }

        text = format_mobile_usage(statuses, config, now=now)
        self.assertIn("Sub Auto Router | 2026-05-01 10:00 UTC", text)
        self.assertIn("codex: OK | 5h 72% (reset 2h 15m)", text)
        self.assertIn("claude: OK | 7d 40% (reset 2d 3h) [COOLDOWN 12m - rate_limit]", text)
        self.assertIn("kimi: DISABLED", text)


class ServerTests(unittest.TestCase):
    def test_create_only_profile_preserves_existing_candidate_settings(self) -> None:
        config = load_config(self.config_path)
        config.profiles["coding"].candidates[0].extra_args = ("--sandbox", "read-only")
        save_config(config, self.config_path)
        status, _, _ = _http_request(
            self.base_url, "/api/profiles/coding", method="PUT", headers={"If-None-Match": "*"},
            body={"strategy": "fallback", "candidates": [{"provider": "claude", "model": "another"}]},
        )
        self.assertEqual(status, 412)
        existing = load_config(self.config_path).profiles["coding"]
        self.assertEqual(existing.description, "Primary coding profile")
        candidates = [candidate.to_dict() for candidate in reversed(existing.candidates)]
        status, _, raw = _http_request(self.base_url, "/api/profiles/coding", method="PUT", body={
            "candidates": candidates,
        })
        self.assertEqual(status, 200)
        updated = json.loads(raw)["profile"]
        self.assertEqual(updated["description"], existing.description)
        self.assertEqual(updated["strategy"], existing.strategy)
        self.assertEqual(updated["candidates"], candidates)

    def test_report_requires_json_content_type(self) -> None:
        status, _, _ = _http_request(
            self.base_url, "/api/report", method="POST",
            headers={"Content-Type": "text/plain"},
            body={"profile": "coding", "provider": "codex", "outcome": "rate_limit"},
        )
        self.assertEqual(status, 415)
        self.assertEqual(StateStore(self.state_dir).list_events(), [])

    def test_runtime_report_deduplicates_alert_and_keeps_longer_cooldown(self) -> None:
        config = load_config(self.config_path)
        config.alerts.feishu_enabled = True
        save_config(config, self.config_path)
        body = {"profile": "coding", "provider": "codex", "outcome": "quota_exhausted"}
        with patch("sub_auto_router.notify.alerts.notify_card", return_value=True) as notify:
            first = _http_request(self.base_url, "/api/report", method="POST", body={
                **body, "retry_after_seconds": 600,
            })
            second = _http_request(self.base_url, "/api/report", method="POST", body={
                **body, "retry_after_seconds": 60,
            })
        self.assertEqual((first[0], second[0]), (200, 200))
        first_payload, second_payload = json.loads(first[2]), json.loads(second[2])
        self.assertTrue(first_payload["notified"])
        self.assertFalse(second_payload["notified"])
        self.assertEqual(first_payload["cooldown"], second_payload["cooldown"])
        notify.assert_called_once()

    def test_pick_retry_excludes_provider_for_one_request(self) -> None:
        for method, path, body in (
            ("GET", "/api/pick?profile=coding&exclude_provider=codex", None),
            ("POST", "/api/pick", {"profile": "coding", "exclude_provider": "codex"}),
        ):
            status, _, raw = _http_request(self.base_url, path, method=method, body=body)
            pick = json.loads(raw)
            self.assertEqual(status, 200)
            self.assertEqual(pick["selected"]["provider"], "claude")
            self.assertEqual(pick["skipped"][0]["reason"], "excluded_provider")
            self.assertEqual(pick["execution"]["orca"], {
                "agent": "claude", "model": "claude-sonnet-4-6", "effort": "medium",
            })
        _, _, raw = _http_request(self.base_url, "/api/pick?profile=coding")
        self.assertEqual(json.loads(raw)["selected"]["provider"], "codex")
        self.assertFalse(StateStore(self.state_dir).get_active_cooldowns())

    def test_report_updates_cooldown_and_events_and_exhausts_only_requested_chain(self) -> None:
        for provider, outcome in (("codex", "rate_limit"), ("claude", "auth_expired")):
            status, _, raw = _http_request(self.base_url, "/api/report", method="POST", body={
                "profile": "coding", "provider": provider, "outcome": outcome,
                "retry_after_seconds": 120,
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["cooldown"]["reason"], outcome)
        status, _, raw = _http_request(self.base_url, "/api/pick?profile=coding")
        self.assertEqual(status, 200)
        self.assertIsNone(json.loads(raw)["selected"])
        store = StateStore(self.state_dir)
        self.assertEqual([event.reason for event in store.list_events()], ["auth_expired", "rate_limit"])

    def test_report_rejects_invalid_fields_and_unrelated_candidates(self) -> None:
        base = {"profile": "coding", "provider": "codex", "outcome": "quota_exhausted"}
        for change in (
            {"provider": "kimi"}, {"model": "gpt-other"}, {"outcome": "free-form"},
            {"retry_after_seconds": True}, {"retry_after_seconds": 99999999999},
            {"stderr": "should never be stored"},
        ):
            status, _, _ = _http_request(self.base_url, "/api/report", method="POST", body=base | change)
            self.assertEqual(status, 400)
        self.assertEqual(StateStore(self.state_dir).list_events(), [])

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        root = Path(self._tmpdir.name)
        self.config_path = root / "profiles.yaml"
        self.state_dir = root / "state"
        save_config(_build_test_config(), self.config_path)

        self.refresh_calls: list[bool] = []
        future_reset = format_utc(datetime.now(timezone.utc) + timedelta(hours=3))

        def fake_probe_all(
            config: RouterConfig,
            store: StateStore,
            *,
            refresh: bool = False,
        ) -> dict[str, ProviderStatus]:
            self.refresh_calls.append(refresh)
            return {
                "codex": ProviderStatus(
                    provider="codex",
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[QuotaWindow(name="5h", remaining_pct=80.0, resets_at=future_reset)],
                    checked_at=format_utc(),
                ),
                "claude": ProviderStatus(
                    provider="claude",
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[QuotaWindow(name="7d", remaining_pct=55.0, resets_at=future_reset)],
                    checked_at=format_utc(),
                ),
                "kimi": ProviderStatus(
                    provider="kimi",
                    installed=False,
                    authenticated=False,
                    healthy=False,
                    error="binary not found",
                    checked_at=format_utc(),
                ),
            }

        self.server = create_server(
            "127.0.0.1",
            0,
            config_path=self.config_path,
            state_dir=self.state_dir,
            probe_all_fn=fake_probe_all,
        )
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmpdir.cleanup()

    def test_index_and_usage_endpoints(self) -> None:
        status, headers, body = _http_request(self.base_url, "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        html = body.decode("utf-8")
        self.assertIn("Sub Auto Router", html)
        self.assertIn("/api/status", html)

        status, headers, body = _http_request(self.base_url, "/usage")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/plain; charset=utf-8")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        text = body.decode("utf-8")
        self.assertIn("codex: OK | 5h 80%", text)
        self.assertIn("claude: OK | 7d 55%", text)
        self.assertIn("kimi: DISABLED", text)

    def test_status_and_refresh_flag(self) -> None:
        status, _, body = _http_request(self.base_url, "/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertIn("codex", payload["providers"])
        self.assertEqual(payload["providers"]["codex"]["windows"][0]["remaining_pct"], 80.0)
        self.assertEqual(self.refresh_calls[-1], False)

        status, _, _ = _http_request(self.base_url, "/api/status?refresh=1")
        self.assertEqual(status, 200)
        self.assertEqual(self.refresh_calls[-1], True)

    def test_profiles_get_and_put_with_reasoning_effort(self) -> None:
        status, _, body = _http_request(self.base_url, "/api/profiles")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["default_profile"], "coding")
        self.assertEqual(data["profiles"]["coding"]["candidates"][0]["reasoning_effort"], "high")

        # Reorder candidates, change strategy and reasoning_effort
        put_body = {
            "strategy": "burn-first",
            "candidates": [
                {"provider": "claude", "model": "claude-sonnet-4-6", "reasoning_effort": "xhigh"},
                {"provider": "codex", "model": "gpt-5.4", "reasoning_effort": "low"},
            ],
        }
        status, _, body = _http_request(
            self.base_url,
            "/api/profiles/coding",
            method="PUT",
            body=put_body,
        )
        self.assertEqual(status, 200)
        updated = json.loads(body.decode("utf-8"))["profile"]
        self.assertEqual(updated["strategy"], "burn-first")
        self.assertEqual(updated["candidates"][0]["provider"], "claude")
        self.assertEqual(updated["candidates"][0]["reasoning_effort"], "xhigh")

        # Verify persisted to profiles.yaml
        reloaded = load_config(self.config_path)
        self.assertEqual(reloaded.profiles["coding"].strategy, "burn-first")
        self.assertEqual(reloaded.profiles["coding"].candidates[0].reasoning_effort, "xhigh")
        self.assertEqual(reloaded.profiles["coding"].candidates[1].reasoning_effort, "low")

        # Invalid reasoning_effort should return 400
        bad_status, _, _ = _http_request(
            self.base_url,
            "/api/profiles/coding",
            method="PUT",
            body={
                "strategy": "fallback",
                "candidates": [
                    {"provider": "codex", "model": "gpt-5.4", "reasoning_effort": "ultra-invalid"}
                ],
            },
        )
        self.assertEqual(bad_status, 400)

    def test_pick_cooldown_and_events_flow(self) -> None:
        # Initially codex is picked for coding
        status, _, body = _http_request(self.base_url, "/api/pick?profile=coding")
        self.assertEqual(status, 200)
        decision = json.loads(body.decode("utf-8"))
        self.assertEqual(decision["selected"]["provider"], "codex")

        # Set cooldown on codex
        status, _, body = _http_request(
            self.base_url,
            "/api/cooldown",
            method="POST",
            body={"provider": "codex", "minutes": 15, "reason": "manual_test"},
        )
        self.assertEqual(status, 200)
        cd_payload = json.loads(body.decode("utf-8"))
        self.assertEqual(cd_payload["cooldown"]["provider"], "codex")

        # Now pick should skip codex and select claude
        status, _, body = _http_request(self.base_url, "/api/pick?profile=coding")
        self.assertEqual(status, 200)
        decision = json.loads(body.decode("utf-8"))
        self.assertEqual(decision["selected"]["provider"], "claude")
        self.assertEqual(len(decision["skipped"]), 1)
        self.assertIn("cooldown", decision["skipped"][0]["reason"])

        # Clear cooldown on codex
        status, _, body = _http_request(
            self.base_url,
            "/api/cooldown/codex",
            method="DELETE",
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["cleared"])

        # Codex should be selected again
        status, _, body = _http_request(self.base_url, "/api/pick?profile=coding")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8"))["selected"]["provider"], "codex")

        # Events endpoint should contain cooldown_set and cooldown_cleared
        status, _, body = _http_request(self.base_url, "/api/events?limit=10")
        self.assertEqual(status, 200)
        events = json.loads(body.decode("utf-8"))["events"]
        kinds = [e["kind"] for e in events]
        self.assertIn("cooldown_set", kinds)
        self.assertIn("cooldown_cleared", kinds)


class ServerAuthAndFallbackTests(unittest.TestCase):
    def test_token_auth_and_cache_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config_path = root / "profiles.yaml"
            state_dir = root / "state"
            save_config(_build_test_config(), config_path)

            # Seed cached status in StateStore (no probe_all_fn passed)
            store = StateStore(state_dir)
            store.save_status(
                ProviderStatus(
                    provider="codex",
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[QuotaWindow(name="5h", remaining_pct=66.0)],
                    checked_at=format_utc(),
                )
            )
            store.save_status(
                ProviderStatus(
                    provider="claude",
                    installed=True,
                    authenticated=True,
                    healthy=True,
                    windows=[QuotaWindow(name="5h", remaining_pct=88.0)],
                    checked_at=format_utc(),
                )
            )
            store.append_event(
                RouteEvent(
                    timestamp=format_utc(),
                    kind="route_pick",
                    profile="coding",
                    provider="codex",
                    model="gpt-5.4",
                )
            )

            server = create_server(
                "127.0.0.1",
                0,
                config_path=config_path,
                state_dir=state_dir,
                token="secret-test-token",
            )
            host, port = server.server_address[:2]
            base_url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, _, html = _http_request(base_url, "/?token=secret-test-token")
                self.assertEqual(status, 200)
                for name, size, rel in (
                    ("favicon-16.png", 16, "icon"),
                    ("favicon-32.png", 32, "icon"),
                    ("apple-touch-icon.png", 180, "apple-touch-icon"),
                ):
                    with self.subTest(icon=name):
                        self.assertIn(f'rel="{rel}"'.encode(), html)
                        self.assertIn(f'href="{name}"'.encode(), html)
                        status, headers, png = _http_request(base_url, f"/{name}")
                        self.assertEqual(status, 200)
                        self.assertEqual(headers["Content-Type"], "image/png")
                        self.assertEqual(png[:8].hex(), "89504e470d0a1a0a")
                        self.assertEqual(int.from_bytes(png[16:20], "big"), size)
                        self.assertEqual(int.from_bytes(png[20:24], "big"), size)

                # Missing token -> 401
                status, _, _ = _http_request(base_url, "/api/status")
                self.assertEqual(status, 401)

                # Wrong token -> 401
                status, _, _ = _http_request(
                    base_url,
                    "/api/status",
                    headers={"Authorization": "Bearer wrong-token"},
                )
                self.assertEqual(status, 401)

                # Valid Bearer header -> 200
                status, _, body = _http_request(
                    base_url,
                    "/api/status",
                    headers={"Authorization": "Bearer secret-test-token"},
                )
                self.assertEqual(status, 200)
                payload = json.loads(body.decode("utf-8"))
                self.assertEqual(payload["providers"]["codex"]["windows"][0]["remaining_pct"], 66.0)

                # Valid query token -> 200 on /usage
                status, _, body = _http_request(
                    base_url,
                    "/usage?token=secret-test-token",
                )
                self.assertEqual(status, 200)
                self.assertIn("codex: OK | 5h 66%", body.decode("utf-8"))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
