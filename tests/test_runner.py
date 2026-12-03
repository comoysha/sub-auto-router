from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sub_auto_router import cli
from sub_auto_router.config import save_config
from sub_auto_router.models import (
    Candidate,
    ProfileConfig,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouterConfig,
    format_utc,
)
from sub_auto_router.runner import ExecutionResult, run_profile
from sub_auto_router.state import StateStore


def _make_config(*, default_cooldown_seconds: int = 600) -> RouterConfig:
    return RouterConfig(
        version=1,
        defaults={
            "profile": "coding",
            "reserve_pct": 5.0,
            "probe_cache_ttl_seconds": 60,
            "default_cooldown_seconds": default_cooldown_seconds,
        },
        providers={
            "codex": ProviderConfig(name="codex", enabled=True, binary="codex", reserve_pct=5.0),
            "claude": ProviderConfig(name="claude", enabled=True, binary="claude", reserve_pct=5.0),
            "grok": ProviderConfig(name="grok", enabled=True, binary="grok", reserve_pct=5.0),
        },
        profiles={
            "coding": ProfileConfig(
                name="coding",
                strategy="fallback",
                candidates=[
                    Candidate(provider="codex", model="gpt-5.4", reasoning_effort="high"),
                    Candidate(provider="claude", model="claude-sonnet-4-6", reasoning_effort="medium"),
                    Candidate(provider="grok", model="grok-code-fast-1"),
                ],
            )
        },
    )


def _healthy_statuses() -> dict[str, ProviderStatus]:
    now_str = format_utc()
    return {
        "codex": ProviderStatus(
            provider="codex",
            installed=True,
            authenticated=True,
            healthy=True,
            windows=[QuotaWindow(name="5h", remaining_pct=80.0, window_seconds=18000)],
            checked_at=now_str,
        ),
        "claude": ProviderStatus(
            provider="claude",
            installed=True,
            authenticated=True,
            healthy=True,
            windows=[QuotaWindow(name="5h", remaining_pct=70.0, window_seconds=18000)],
            checked_at=now_str,
        ),
        "grok": ProviderStatus(
            provider="grok",
            installed=True,
            authenticated=True,
            healthy=True,
            windows=[],
            checked_at=now_str,
        ),
    }


class RunnerTests(unittest.TestCase):
    def test_dry_run_returns_command_and_records_route_event_without_executing(self) -> None:
        config = _make_config()
        executed = False

        def fail_executor(cmd: list[str]) -> ExecutionResult:
            nonlocal executed
            executed = True
            return ExecutionResult(returncode=0)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["exec", "hello"],
                config,
                store,
                dry_run=True,
                executor=fail_executor,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            events = store.list_events()

        self.assertFalse(executed)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.returncode, 0)
        self.assertIsNotNone(result.decision.selected)
        assert result.decision.selected is not None
        self.assertEqual(result.decision.selected.provider, "codex")
        self.assertEqual(
            result.command,
            ["codex", "--model", "gpt-5.4", "-c", "model_reasoning_effort=high", "exec", "hello"],
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "route")
        self.assertEqual(events[0].provider, "codex")

    def test_normal_execution_succeeds_without_cooldown(self) -> None:
        config = _make_config()
        seen_commands: list[list[str]] = []

        def fake_executor(cmd: list[str]) -> ExecutionResult:
            seen_commands.append(cmd)
            return ExecutionResult(returncode=0, stdout="all done\n", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["-p", "refactor"],
                config,
                store,
                executor=fake_executor,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            cooldowns = store.get_active_cooldowns()
            events = store.list_events()

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "all done\n")
        self.assertEqual(len(seen_commands), 1)
        self.assertEqual(len(result.attempts), 1)
        self.assertFalse(result.attempts[0].rate_limited)
        self.assertEqual(cooldowns, {})
        self.assertEqual([e.kind for e in events], ["route"])

    def test_rate_limit_triggers_cooldown_and_failover_to_next_candidate(self) -> None:
        config = _make_config(default_cooldown_seconds=720)
        executed_commands: list[list[str]] = []

        def fake_executor(cmd: list[str]) -> ExecutionResult:
            executed_commands.append(cmd)
            if cmd[0] == "codex":
                return ExecutionResult(
                    returncode=1,
                    stdout="",
                    stderr="Error 429: usage_limit_reached",
                )
            return ExecutionResult(returncode=0, stdout="claude succeeded\n", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["--print", "fix tests"],
                config,
                store,
                max_retries=3,
                executor=fake_executor,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            codex_cd = store.get_cooldown("codex")
            claude_cd = store.get_cooldown("claude")
            events = store.list_events(newest_first=False)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "claude succeeded\n")
        self.assertIsNotNone(result.decision.selected)
        assert result.decision.selected is not None
        self.assertEqual(result.decision.selected.provider, "claude")
        self.assertEqual(len(executed_commands), 2)
        self.assertEqual(executed_commands[0][0], "codex")
        self.assertEqual(
            executed_commands[1],
            ["claude", "--model", "claude-sonnet-4-6", "--effort", "medium", "--print", "fix tests"],
        )
        self.assertEqual(len(result.attempts), 2)
        self.assertTrue(result.attempts[0].rate_limited)
        self.assertFalse(result.attempts[1].rate_limited)

        self.assertIsNotNone(codex_cd)
        assert codex_cd is not None
        self.assertEqual(codex_cd["reason"], "rate_limit")
        self.assertGreater(codex_cd["remaining_seconds"], 600)
        self.assertIsNone(claude_cd)

        self.assertEqual([e.kind for e in events], ["route", "failover", "route"])
        self.assertEqual(events[1].provider, "codex")

    def test_all_candidates_exhausted_returns_nonzero(self) -> None:
        config = _make_config()

        def always_429(cmd: list[str]) -> ExecutionResult:
            return ExecutionResult(returncode=1, stdout="", stderr="HTTP 429 rate limit exceeded")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["hello"],
                config,
                store,
                max_retries=5,
                executor=always_429,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            active_cooldowns = store.get_active_cooldowns()
            events = store.list_events(newest_first=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(result.decision.selected)
        self.assertEqual(len(result.attempts), 3)
        self.assertEqual(set(active_cooldowns.keys()), {"codex", "claude", "grok"})
        self.assertEqual(events[-1].kind, "route_exhausted")

    def test_max_retries_cap_stops_before_exhausting_all_candidates(self) -> None:
        config = _make_config()

        def always_429(cmd: list[str]) -> ExecutionResult:
            return ExecutionResult(returncode=42, stdout="", stderr="Too Many Requests")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["hello"],
                config,
                store,
                max_retries=1,
                executor=always_429,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            active_cooldowns = store.get_active_cooldowns()

        self.assertEqual(result.returncode, 42)
        self.assertEqual(len(result.attempts), 2)
        self.assertEqual(set(active_cooldowns.keys()), {"codex", "claude"})
        self.assertIn("max_retries=1", result.error or "")

    def test_non_rate_limit_failure_does_not_failover_or_cooldown(self) -> None:
        config = _make_config()

        def syntax_error(cmd: list[str]) -> ExecutionResult:
            return ExecutionResult(returncode=2, stdout="", stderr="unknown option --bogus")

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            result = run_profile(
                "coding",
                ["--bogus"],
                config,
                store,
                executor=syntax_error,
                probe_fn=lambda *_: _healthy_statuses(),
            )
            active_cooldowns = store.get_active_cooldowns()

        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(result.attempts), 1)
        self.assertEqual(active_cooldowns, {})


class CliStatusPickRunTests(unittest.TestCase):
    def test_cli_status_pick_and_run_dry_run(self) -> None:
        config = _make_config()
        statuses = _healthy_statuses()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "profiles.yaml"
            state_dir = Path(tmp) / "state"
            save_config(config, cfg_path)

            # status --json --provider codex,grok
            out = io.StringIO()
            with (
                mock.patch.object(cli, "probe_all", return_value={"codex": statuses["codex"], "grok": statuses["grok"]}) as mock_probe,
                redirect_stdout(out),
            ):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-dir",
                        str(state_dir),
                        "status",
                        "--json",
                        "--refresh",
                        "--provider",
                        "codex,grok",
                    ]
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(set(parsed.keys()), {"codex", "grok"})
            mock_probe.assert_called_once()
            self.assertTrue(mock_probe.call_args.kwargs["refresh"])
            self.assertEqual(mock_probe.call_args.kwargs["provider_names"], ["codex", "grok"])

            # pick coding --json --refresh
            out = io.StringIO()
            with (
                mock.patch.object(cli, "probe_all", return_value=statuses),
                redirect_stdout(out),
            ):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-dir",
                        str(state_dir),
                        "pick",
                        "coding",
                        "--json",
                        "--refresh",
                    ]
                )
            self.assertEqual(rc, 0)
            pick_data = json.loads(out.getvalue())
            self.assertEqual(pick_data["selected"]["provider"], "codex")
            self.assertEqual(
                pick_data["command"],
                ["codex", "--model", "gpt-5.4", "-c", "model_reasoning_effort=high"],
            )

            # run coding --dry-run --json -- -p "hello"
            out = io.StringIO()
            with (
                mock.patch("sub_auto_router.runner.probe_all", return_value=statuses),
                redirect_stdout(out),
            ):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-dir",
                        str(state_dir),
                        "run",
                        "coding",
                        "--dry-run",
                        "--max-retries",
                        "2",
                        "--json",
                        "--",
                        "-p",
                        "hello",
                    ]
                )
            self.assertEqual(rc, 0)
            run_data = json.loads(out.getvalue())
            self.assertTrue(run_data["dry_run"])
            self.assertEqual(
                run_data["command"],
                ["codex", "--model", "gpt-5.4", "-c", "model_reasoning_effort=high", "-p", "hello"],
            )

            # Unknown profile fails cleanly with exit 1
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "--state-dir",
                        str(state_dir),
                        "pick",
                        "nonexistent",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertIn("Unknown profile", err.getvalue())


if __name__ == "__main__":
    unittest.main()
