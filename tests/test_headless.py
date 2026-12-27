from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sub_auto_router.config import save_config
from sub_auto_router.models import (
    Candidate,
    ProfileConfig,
    PromptDeliveryRule,
    ProviderConfig,
    ProviderStatus,
    RouterConfig,
)
from sub_auto_router.state import StateStore

FAKE_CLI = r'''
import hashlib
import json
import os
import sys
from pathlib import Path

provider = Path(sys.argv[0]).name
args = sys.argv[1:]
for var in ("OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "KIMI_API_KEY", "XAI_API_KEY", "GOOGLE_API_KEY"):
    assert var not in os.environ
assert os.environ["SAR_TEST_LOGIN_PATH"] == "kept"
assert os.environ["TZ"] == "Asia/Shanghai"

def answer(prompt):
    assert prompt not in args
    return hashlib.sha256(prompt.encode()).hexdigest()

if provider == "kimi":
    assert args == ["acp"]
    for line in sys.stdin:
        data = json.loads(line)
        method = data["method"]
        params = data["params"]
        result = {}
        if method == "initialize":
            result = {"protocolVersion": 1}
        elif method == "session/new":
            result = {"sessionId": "mock", "configOptions": [{"id": "model", "currentValue": "default"}]}
        elif method == "session/set_config_option":
            assert params["value"] == "kimi-model"
        elif method == "session/prompt":
            chunk = {"sessionUpdate": "agent_message_chunk", "content": {
                "type": "text", "text": answer(params["prompt"][0]["text"]),
            }}
            print(json.dumps({"method": "session/update", "params": {"update": chunk}}), flush=True)
            result = {"stopReason": "end_turn"}
        else:
            raise ValueError(method)
        print(json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result}), flush=True)
elif provider == "antigravity":
    assert "--input-format" in args
    lines = [line for line in sys.stdin if line.strip()]
    model = args[args.index("--model") + 1] if "--model" in args else ""
    if model == "single-turn-only":
        assert len(lines) == 1, f"expected 1 turn, got {len(lines)}"
        request = json.loads(lines[0])
        assert request["event"] == "user"
        response = answer(request["message"]["content"][0]["text"])
        print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response}}))
    elif len(lines) == 1:
        request = json.loads(lines[0])
        assert request["event"] == "user"
        response = answer(request["message"]["content"][0]["text"])
        print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response}}))
    else:
        parts = []
        for idx, raw in enumerate(lines, start=1):
            request = json.loads(raw)
            assert request["event"] == "user"
            text = request["message"]["content"][0]["text"]
            assert len(text.encode("utf-8")) <= 150_000, len(text.encode("utf-8"))
            header, body = text.split("\n\n", 1)
            if idx < len(lines):
                assert header.startswith(f"[PART {idx}/{len(lines)}] "), header
                parts.append(body)
                print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK"}}))
            else:
                assert header.startswith(f"[PART {idx}/{len(lines)} - FINAL] "), header
                parts.append(body)
                response = answer("".join(parts))
                print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response}}))
else:
    if provider == "codex":
        assert args[0] == "exec" and args[-1] == "-"
        prompt = sys.stdin.read()
    elif provider == "claude":
        assert "--print" in args
        prompt = sys.stdin.read()
    elif provider == "grok":
        assert "--single" not in args
        prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
    else:
        raise ValueError(provider)
    if args[args.index("--model") + 1] == "rate-limited":
        print("HTTP 429 Too Many Requests", file=sys.stderr)
        sys.exit(1)
    if args[args.index("--model") + 1] == "auth-failure":
        print("401 Unauthorized", file=sys.stderr)
        sys.exit(1)
    if args[args.index("--model") + 1] == "timeout":
        import time
        time.sleep(5)
    if args[args.index("--model") + 1] != "empty":
        print(answer(prompt), end="")
'''


class HeadlessCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = RouterConfig(defaults={"probe_cache_ttl_seconds": 600})
        self.store = StateStore(self.root / "state")
        for provider in ("codex", "claude", "kimi", "grok", "antigravity"):
            script = self.root / provider
            script.write_text(f"#!{sys.executable}\n" + FAKE_CLI, encoding="utf-8")
            script.chmod(0o700)
            self.config.providers[provider] = ProviderConfig(provider, binary=str(script))
            self.config.profiles[provider] = ProfileConfig(
                provider, "fallback", [Candidate(provider, f"{provider}-model")],
            )
            self.store.save_status(ProviderStatus(provider, True, True, True))

    def execute(self, name, prompt, *args):
        path = save_config(self.config, self.root / "config.yaml")
        env = {**os.environ, "SAR_TEST_LOGIN_PATH": "kept"}
        for key in ("OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "KIMI_API_KEY", "XAI_API_KEY", "GOOGLE_API_KEY"):
            env[key] = "mock-parent-credential"
        return subprocess.run(
            [
                sys.executable, "-m", "sub_auto_router.cli", "--config", str(path),
                "--state-dir", str(self.store.state_dir), "exec", name, "--stdin", *args,
            ],
            input=prompt, text=True, capture_output=True, env=env, timeout=15,
        )

    def test_all_five_receive_full_input_through_stdin(self):
        prompt = "字幕 α 文本\n" * 50_000
        expected = hashlib.sha256(prompt.encode()).hexdigest()
        for provider in self.config.providers:
            with self.subTest(provider=provider):
                result = self.execute(provider, prompt)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)
        self.assertNotIn("字幕", self.store.events_path.read_text())
        self.assertNotIn("mock-parent-credential", self.store.events_path.read_text())

    def test_same_chain_fallback_excludes_all_models_of_failed_provider(self):
        self.config.profiles["digest-cheap"] = ProfileConfig("digest-cheap", "fallback", [
            Candidate("codex", "rate-limited"), Candidate("codex", "unused"), Candidate("claude", "claude-model"),
        ])
        self.config.profiles["digest-writer"] = ProfileConfig("digest-writer", "fallback", [
            Candidate("grok", "grok-model"),
        ])
        result = self.execute("digest-cheap", "input", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            [a["provider"] for a in json.loads(result.stdout)["attempts"]], ["codex", "claude"],
        )
        self.assertEqual(self.store.get_cooldown("codex")["reason"], "rate_limit")
        self.config.profiles["digest-cheap"].candidates[-1].model = "auth-failure"
        exhausted = self.execute("digest-cheap", "input")
        self.assertNotEqual(exhausted.returncode, 0)
        self.assertEqual(exhausted.stdout, "")
        self.assertEqual(self.store.get_cooldown("claude")["reason"], "auth_expired")
        self.assertFalse(any(event.profile == "digest-writer" for event in self.store.list_events()))

    def test_timeout_uses_next_provider_within_one_cli_call(self):
        self.config.profiles["digest"] = ProfileConfig("digest", "fallback", [
            Candidate("codex", "timeout"), Candidate("grok", "grok-model"),
        ])
        result = self.execute("digest", "payload", "--timeout", "0.5", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([(a["provider"], a["returncode"]) for a in data["attempts"]],
                         [("codex", 124), ("grok", 0)])
        self.assertEqual(data["stdout"].strip(), hashlib.sha256(b"payload").hexdigest())
        self.assertFalse(self.store.get_active_cooldowns())

    def test_empty_response_and_timeout_fail_without_provider_cooldown(self):
        candidate = self.config.profiles["codex"].candidates[0]
        candidate.model = "empty"
        result = self.execute("codex", "input")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("empty response", result.stderr)
        candidate.model = "timeout"
        result = self.execute("codex", "input", "--timeout", "0.5")
        self.assertEqual((result.returncode, result.stdout), (124, ""))
        self.assertIn("timed out", result.stderr)
        self.assertFalse(self.store.get_active_cooldowns())

    def test_antigravity_explicit_disable_falls_back_to_single_turn(self):
        self.config.providers["antigravity"].prompt_delivery = PromptDeliveryRule(
            strategy="passthrough",
            enabled=False,
        )
        self.config.profiles["antigravity"].candidates = [
            Candidate("antigravity", "single-turn-only"),
        ]
        prompt = "超长单轮文本 α\n" * 20_000
        self.assertGreater(len(prompt.encode("utf-8")), 150_000)
        result = self.execute("antigravity", prompt)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), hashlib.sha256(prompt.encode()).hexdigest())
