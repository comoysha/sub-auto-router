import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sub_auto_router.cli import main as cli_main
from sub_auto_router.models import ProviderStatus, QuotaWindow, RouteEvent, format_utc
from sub_auto_router.state import ENV_STATE_DIR, StateStore


class StateStoreTests(unittest.TestCase):
    def test_cooldown_lifecycle_and_expiry(self) -> None:
        base_time = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = StateStore(state_dir=tmpdir)
            self.assertEqual(store.get_active_cooldowns(now=base_time), {})
            self.assertFalse(store.is_in_cooldown("codex", now=base_time))

            record = store.set_cooldown("codex", 300, reason="http_429", now=base_time)
            self.assertEqual(record["provider"], "codex")
            self.assertEqual(record["reason"], "http_429")
            self.assertEqual(record["until"], "2026-06-01T12:05:00Z")

            # Active before expiry
            at_120s = base_time + timedelta(seconds=120)
            self.assertTrue(store.is_in_cooldown("codex", now=at_120s))
            active = store.get_active_cooldowns(now=at_120s)
            self.assertIn("codex", active)
            self.assertEqual(active["codex"]["remaining_seconds"], 180)

            # Expired at exact boundary and after
            at_300s = base_time + timedelta(seconds=300)
            self.assertFalse(store.is_in_cooldown("codex", now=at_300s))
            self.assertEqual(store.get_active_cooldowns(now=at_300s), {})

            # Manual clear
            store.set_cooldown("claude", 600, reason="quota_exhausted", now=base_time)
            self.assertTrue(store.is_in_cooldown("claude", now=base_time))
            self.assertTrue(store.clear_cooldown("claude"))
            self.assertFalse(store.clear_cooldown("claude"))
            self.assertFalse(store.is_in_cooldown("claude", now=base_time))

            with self.assertRaises(ValueError):
                store.set_cooldown("codex", 0, reason="invalid", now=base_time)

    def test_probe_status_cache_ttl(self) -> None:
        base_time = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            store = StateStore(state_dir=tmpdir)
            status = ProviderStatus(
                provider="codex",
                installed=True,
                authenticated=True,
                healthy=True,
                windows=[
                    QuotaWindow(
                        name="5h",
                        remaining_pct=72.5,
                        resets_at="2026-06-01T15:00:00Z",
                        window_seconds=18000,
                    )
                ],
                checked_at=format_utc(base_time),
            )
            store.save_status(status)

            # Hit within TTL
            hit = store.get_cached_status("codex", ttl_seconds=60, now=base_time + timedelta(seconds=45))
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.provider, "codex")
            self.assertEqual(len(hit.windows), 1)
            self.assertEqual(hit.windows[0].remaining_pct, 72.5)

            # Hit at exact TTL boundary
            boundary = store.get_cached_status("codex", ttl_seconds=60, now=base_time + timedelta(seconds=60))
            self.assertIsNotNone(boundary)

            # Miss past TTL
            miss = store.get_cached_status("codex", ttl_seconds=60, now=base_time + timedelta(seconds=61))
            self.assertIsNone(miss)

            # Disabled TTL
            self.assertIsNone(store.get_cached_status("codex", ttl_seconds=0, now=base_time))
            self.assertIsNone(store.get_cached_status("unknown", ttl_seconds=60, now=base_time))

    def test_events_jsonl_log_and_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = StateStore(state_dir=tmpdir)
            self.assertEqual(store.list_events(), [])

            for idx in range(5):
                store.append_event(
                    RouteEvent(
                        timestamp=f"2026-06-01T12:0{idx}:00Z",
                        kind="route",
                        profile="coding",
                        provider="codex",
                        model="gpt-5.4",
                        reason=f"step-{idx}",
                        details={"attempt": idx},
                    )
                )

            # Inject a blank line and malformed line to ensure resilience
            with store.events_path.open("a", encoding="utf-8") as handle:
                handle.write("\nnot-valid-json\n")

            latest_three = store.list_events(limit=3)
            self.assertEqual([e.reason for e in latest_three], ["step-4", "step-3", "step-2"])
            self.assertEqual(latest_three[0].details, {"attempt": 4})

            chronological = store.list_events(limit=2, newest_first=False)
            self.assertEqual([e.reason for e in chronological], ["step-3", "step-4"])
            self.assertEqual(store.list_events(limit=0), [])

    def test_env_state_dir_and_cli_cooldown_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = StateStore(env={ENV_STATE_DIR: tmpdir})
            self.assertEqual(store.state_dir, Path(tmpdir))

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli_main(
                    [
                        "--state-dir",
                        tmpdir,
                        "--json",
                        "cooldown",
                        "set",
                        "kimi",
                        "--seconds",
                        "120",
                        "--reason",
                        "rate_limit",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["provider"], "kimi")
            self.assertEqual(payload["reason"], "rate_limit")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli_main(["--state-dir", tmpdir, "--json", "cooldown", "list"])
            self.assertEqual(code, 0)
            listed = json.loads(stdout.getvalue())
            self.assertIn("kimi", listed)

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli_main(["--state-dir", tmpdir, "--json", "cooldown", "clear", "kimi"])
            self.assertEqual(code, 0)
            cleared = json.loads(stdout.getvalue())
            self.assertTrue(cleared["cleared"])

            # Verify events were recorded by CLI actions
            events = store.list_events(limit=10)
            self.assertEqual([e.kind for e in events], ["cooldown_clear", "cooldown_set"])


if __name__ == "__main__":
    unittest.main()
