from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from sub_auto_router.config import save_config
from sub_auto_router.models import Candidate, ProfileConfig, ProviderConfig, ProviderStatus, RouterConfig
from sub_auto_router.orca_bridge import OrcaOptions, route_to_orca
from sub_auto_router.server import create_server
from sub_auto_router.state import StateStore


class OrcaBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = StateStore(root / "state")
        names = ["kimi", "codex", "claude", "grok"]
        config = RouterConfig(
            providers={name: ProviderConfig(name) for name in names},
            profiles={
                "cheap": ProfileConfig("cheap", "fallback", [
                    Candidate("kimi", "kimi-model"),
                    Candidate("codex", "codex-model", "low"),
                    Candidate("claude", "claude-model"),
                ]),
                "writer": ProfileConfig("writer", "fallback", [Candidate("grok", "grok-model")]),
            },
        )
        save_config(config, root / "config.yaml")
        self.server = create_server(
            "127.0.0.1", 0, config_path=root / "config.yaml", state_dir=self.state.state_dir,
            token="test-token",
            probe_all_fn=lambda: {name: ProviderStatus(name, True, True, True) for name in names},
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.calls = []

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def run_bridge(self, replies, **options):
        def fake_orca(command, *, input_text, timeout):
            self.calls.append((command, input_text))
            return next(replies)
        with patch("sub_auto_router.orca_bridge._call_orca", side_effect=fake_orca):
            return route_to_orca(OrcaOptions(
                profile="cheap", router_url=self.url, router_token="test-token", binary="fake-orca",
                **options,
            ))

    def test_confirmed_provider_failure_reports_and_retries_same_chain(self):
        installed = {"ok": True, "result": {"agents": [{"id": "codex"}, {"id": "claude"}]}}
        rejected = {"ok": False, "error": {
            "code": "rate_limit", "data": {"started": False, "retryAfterSeconds": 20},
        }}
        accepted = {"ok": True, "result": {
            "outcome": {"kind": "structured", "handle": "test"}, "prompt": {"outcome": "journaled"},
        }}
        result = self.run_bridge(iter([(0, installed), (1, rejected), (0, accepted)]), prompt="test")
        self.assertTrue(result["started"], result)
        self.assertEqual(result["selected"]["provider"], "claude")
        self.assertEqual(result["attempts"], ["codex", "claude"])
        self.assertEqual(self.state.get_cooldown("codex")["reason"], "rate_limit")
        self.assertIn("--effort", self.calls[1][0])
        self.assertEqual(self.calls[2][0][-2:], ["--model", "claude-model"])

    def test_ambiguous_worker_receipt_never_creates_another_task(self):
        installed = {"ok": True, "result": {"agents": [{"id": "codex"}, {"id": "claude"}]}}
        ambiguous = {"ok": True, "result": {"stage": "outcome_unknown", "dispatchId": "existing"}}
        result = self.run_bridge(
            iter([(0, installed), (1, ambiguous)]), prompt="test", mode="worker",
            environment="paired-test", worktree="name:example",
        )
        self.assertFalse(result["started"])
        self.assertEqual(result["attempts"], ["codex"])
        self.assertEqual(result["receipt"], ambiguous)
        self.assertEqual(self.calls[0][0][-4:], ["--environment", "paired-test", "--worktree", "name:example"])
        self.assertIn("--on", self.calls[1][0])
        self.assertIn("--spec-file", self.calls[1][0])
        self.assertEqual(self.calls[1][1], "test")
        self.assertFalse(self.state.get_active_cooldowns())

    def test_uninstalled_candidate_falls_back_before_launch(self):
        installed = {"ok": True, "result": {"agents": [{"id": "claude"}]}}
        accepted = {"ok": True, "result": {"launch": {"outcome": {"kind": "terminal", "handle": "test"}}}}
        result = self.run_bridge(iter([(0, installed), (0, accepted)]), prompt="test")
        self.assertTrue(result["started"])
        self.assertEqual(result["attempts"], ["codex", "claude"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.state.list_events()[0].reason, "execution_error")
        self.assertFalse(self.state.get_active_cooldowns())

    def test_worker_ready_keeps_original_task_when_retrying(self):
        installed = {"ok": True, "result": {"agents": [{"id": "claude"}]}}
        accepted = {"ok": True, "result": {
            "state": "ready", "stage": "input_accepted", "turnStart": "observed", "dispatchId": "new",
        }}
        result = self.run_bridge(
            iter([(0, installed), (0, accepted)]), mode="worker", task="task-existing",
            retry_of="failed-dispatch", exclude_provider="codex",
        )
        self.assertTrue(result["started"], result)
        command, stdin = self.calls[1]
        self.assertIn("--task", command)
        self.assertIn("task-existing", command)
        self.assertIn("failed-dispatch", command)
        self.assertNotIn("--spec-file", command)
        self.assertIsNone(stdin)
