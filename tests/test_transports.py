from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from sub_auto_router.config import validate_config
from sub_auto_router.models import (
    Candidate,
    ProfileConfig,
    PromptDeliveryRule,
    ProviderConfig,
    RouterConfig,
)
from sub_auto_router.providers import AntigravityProvider, CodexProvider
from sub_auto_router.transports import (
    TRANSPORTS,
    PassthroughTransport,
    PromptTransport,
    StreamJsonChunkedTransport,
    build_chunk_messages,
    get_transport,
    register_transport,
    resolve_prompt_delivery,
    split_text_by_bytes,
)


def _write_fake_stream_cli(root: Path, script_body: str, name: str = "fake_stream") -> str:
    path = root / name
    path.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
    path.chmod(0o700)
    return str(path)


class SplitTextByBytesTests(unittest.TestCase):
    def test_multibyte_cjk_emoji_and_long_single_line_lossless(self) -> None:
        samples = [
            "第一行中文内容\n第二行 🚀✨🎯\n第三行 English line\r\n第四行",
            "无换行超长中文😀" * 500,
            "a" * 37 + "\n" + "汉" * 120 + "\n" + "🧩" * 80,
            "",
            "单行恰好",
        ]
        for max_bytes in (4, 15, 64, 256):
            for text in samples:
                with self.subTest(max_bytes=max_bytes, length=len(text)):
                    chunks = split_text_by_bytes(text, max_bytes, encoding="utf-8")
                    self.assertEqual("".join(chunks), text)
                    for chunk in chunks:
                        encoded = chunk.encode("utf-8")
                        self.assertLessEqual(len(encoded), max_bytes)
                        self.assertEqual(encoded.decode("utf-8"), chunk)

    def test_invalid_limits_and_oversized_char(self) -> None:
        with self.assertRaises(ValueError):
            split_text_by_bytes("abc", 0)
        with self.assertRaises(ValueError):
            split_text_by_bytes("abc", -10)
        with self.assertRaises(ValueError):
            split_text_by_bytes("abc", True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            split_text_by_bytes("🚀", 3, encoding="utf-8")
        with self.assertRaises(LookupError):
            split_text_by_bytes("abc", 10, encoding="no-such-codec")


class BuildChunkMessagesTests(unittest.TestCase):
    def test_every_emitted_message_respects_chunk_bytes_including_digit_rollover(self) -> None:
        prompt = ("测试行 🚀 内容 abcdefghij\n" * 400)
        for chunk_bytes in (400, 1024, 1500):
            with self.subTest(chunk_bytes=chunk_bytes):
                messages = build_chunk_messages(prompt, chunk_bytes=chunk_bytes, encoding="utf-8")
                self.assertGreater(len(messages), 1)
                for msg in messages:
                    self.assertLessEqual(len(msg.encode("utf-8")), chunk_bytes)
                bodies = [msg.split("\n\n", 1)[1] for msg in messages]
                self.assertEqual("".join(bodies), prompt)
                self.assertIn(f"[PART 1/{len(messages)}]", messages[0])
                self.assertIn(f"[PART {len(messages)}/{len(messages)} - FINAL]", messages[-1])

    def test_digit_rollover_over_ten_chunks(self) -> None:
        prompt = "中文片段\n" * 600
        messages = build_chunk_messages(prompt, chunk_bytes=512, encoding="utf-8")
        self.assertGreaterEqual(len(messages), 10)
        for msg in messages:
            self.assertLessEqual(len(msg.encode("utf-8")), 512)
        self.assertEqual("".join(msg.split("\n\n", 1)[1] for msg in messages), prompt)

    def test_chunk_bytes_too_small_for_header_raises(self) -> None:
        with self.assertRaises(ValueError):
            build_chunk_messages("hello world" * 100, chunk_bytes=64, encoding="utf-8")


class StreamJsonChunkedTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.transport = StreamJsonChunkedTransport()
        self.candidate = Candidate("antigravity", "gemini-4-neon")

    def test_short_input_sends_single_message(self) -> None:
        captured = self.root / "captured.jsonl"
        cli = _write_fake_stream_cli(
            self.root,
            f"""
import json, sys
from pathlib import Path
lines = [line for line in sys.stdin if line.strip()]
Path({str(captured)!r}).write_text("".join(lines), encoding="utf-8")
msg = json.loads(lines[0])
text = msg["message"]["content"][0]["text"]
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": f"echo:{{len(text)}}"}}}}))
""",
        )
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=4096,
            chunk_bytes=2048,
            models=("*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, "短提示词", {}, 10, policy)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, "echo:4")
        sent = captured.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(sent), 1)
        self.assertEqual(json.loads(sent[0])["message"]["content"][0]["text"], "短提示词")

    def test_long_input_chunks_in_single_process_and_enforces_byte_budget(self) -> None:
        captured = self.root / "sent.jsonl"
        cli = _write_fake_stream_cli(
            self.root,
            f"""
import json, os, sys
from pathlib import Path
lines = [line for line in sys.stdin if line.strip()]
Path({str(captured)!r}).write_text("".join(lines), encoding="utf-8")
parts = []
for idx, line in enumerate(lines, start=1):
    req = json.loads(line)
    assert req["event"] == "user"
    text = req["message"]["content"][0]["text"]
    _, body = text.split("\\n\\n", 1)
    parts.append(body)
    if idx < len(lines):
        print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "OK"}}}}))
    else:
        print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": f"pid={{os.getpid()}}:len={{len(''.join(parts))}}"}}}}))
""",
        )
        prompt = "中文长提示词 🚀\n" * 300
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=2048,
            chunk_bytes=1200,
            models=("gemini-*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, prompt, {}, 10, policy)
        self.assertEqual((rc, err), (0, ""))
        self.assertTrue(out.endswith(f":len={len(prompt)}"))
        sent_msgs = [json.loads(line)["message"]["content"][0]["text"] for line in captured.read_text(encoding="utf-8").splitlines()]
        self.assertGreater(len(sent_msgs), 2)
        for msg in sent_msgs:
            self.assertLessEqual(len(msg.encode("utf-8")), 1200)
        bodies = [msg.split("\n\n", 1)[1] for msg in sent_msgs]
        self.assertEqual("".join(bodies), prompt)

    def test_omitted_chunk_bytes_defaults_to_max_input_bytes_and_model_mismatch_skips_chunking(self) -> None:
        captured = self.root / "captured_default_chunk.jsonl"
        cli = _write_fake_stream_cli(
            self.root,
            f"""
import json, sys
from pathlib import Path
lines = [line for line in sys.stdin if line.strip()]
Path({str(captured)!r}).write_text("".join(lines), encoding="utf-8")
for idx in range(len(lines)):
    resp = "OK" if idx + 1 < len(lines) else f"turns={{len(lines)}}"
    print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": resp}}}}))
""",
        )
        prompt = "超长文本 α\n" * 300
        # Model mismatch skips chunking even when prompt > max_input_bytes
        mismatch_policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1200,
            chunk_bytes=None,
            models=("other-*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, prompt, {}, 10, mismatch_policy)
        self.assertEqual((rc, err, out), (0, "", "turns=1"))
        self.assertEqual(len(captured.read_text(encoding="utf-8").splitlines()), 1)

        # Model match with chunk_bytes=None uses max_input_bytes
        match_policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1200,
            chunk_bytes=None,
            models=("gemini-*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, prompt, {}, 10, match_policy)
        self.assertEqual((rc, err), (0, ""))
        sent_msgs = [
            json.loads(line)["message"]["content"][0]["text"]
            for line in captured.read_text(encoding="utf-8").splitlines()
        ]
        self.assertGreater(len(sent_msgs), 1)
        self.assertEqual(out, f"turns={len(sent_msgs)}")
        for msg in sent_msgs:
            self.assertLessEqual(len(msg.encode("utf-8")), 1200)

    def test_intermediate_failure_returns_nonzero_with_empty_stdout(self) -> None:
        cli = _write_fake_stream_cli(
            self.root,
            """
import json, sys
lines = [line for line in sys.stdin if line.strip()]
for idx in range(len(lines)):
    if idx == 1:
        print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": "boom"}}))
    else:
        print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK"}}))
""",
        )
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1024,
            chunk_bytes=1024,
            models=("*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, "长内容\n" * 400, {}, 10, policy)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("Chunk 2/", err)
        self.assertIn("boom", err)

    def test_missing_result_turns_returns_nonzero_with_empty_stdout(self) -> None:
        cli = _write_fake_stream_cli(
            self.root,
            """
import json, sys
lines = [line for line in sys.stdin if line.strip()]
assert len(lines) >= 2
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK"}}))
""",
        )
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1024,
            chunk_bytes=1024,
            models=("*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, "长内容\n" * 400, {}, 10, policy)
        self.assertNotEqual(rc, 0)
        self.assertEqual(out, "")
        self.assertIn("1/", err)

    def test_nonzero_exit_code_fails_even_when_results_succeed(self) -> None:
        cli = _write_fake_stream_cli(
            self.root,
            """
import json, sys
lines = [line for line in sys.stdin if line.strip()]
for _ in lines:
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "partial"}}))
print("fatal stderr", file=sys.stderr)
sys.exit(2)
""",
        )
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1024,
            chunk_bytes=1024,
            models=("*",),
        )
        rc, out, err = self.transport.execute([cli], self.candidate, "长内容\n" * 400, {}, 10, policy)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("fatal stderr", err)

    def test_timeout_and_missing_binary_codes(self) -> None:
        policy = PromptDeliveryRule(
            strategy="stream_json_chunked",
            enabled=True,
            encoding="utf-8",
            max_input_bytes=1024,
            models=("*",),
        )
        slow_cli = _write_fake_stream_cli(self.root, "import time\ntime.sleep(5)\n", name="slow")
        rc, out, err = self.transport.execute([slow_cli], self.candidate, "hello", {}, 0.2, policy)
        self.assertEqual((rc, out), (124, ""))
        self.assertIn("timed out", err)

        missing = str(self.root / "does-not-exist-cli")
        rc, out, err = self.transport.execute([missing], self.candidate, "hello", {}, 2, policy)
        self.assertEqual((rc, out), (127, ""))
        self.assertTrue(err)


class ResolveAndRegistryTests(unittest.TestCase):
    def test_glob_matching_and_config_overrides(self) -> None:
        agy = AntigravityProvider()
        codex = CodexProvider()

        # Default fallback for Antigravity
        default_policy = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-4-neon"), None)
        self.assertEqual(default_policy.strategy, "stream_json_chunked")
        self.assertTrue(default_policy.enabled)
        self.assertEqual(default_policy.max_input_bytes, 150_000)
        self.assertEqual(default_policy.chunk_bytes, 150_000)
        self.assertEqual(default_policy.models, ("*",))

        # Default fallback for Codex is passthrough
        codex_default = resolve_prompt_delivery(codex, Candidate("codex", "gpt-6.2-sol"), None)
        self.assertEqual(codex_default.strategy, "passthrough")
        self.assertTrue(codex_default.enabled)

        # Glob matches gemini-* only, non-matching does NOT fall back to provider default
        glob_cfg = RouterConfig(
            providers={
                "antigravity": ProviderConfig(
                    "antigravity",
                    prompt_delivery=PromptDeliveryRule(
                        strategy="stream_json_chunked",
                        enabled=True,
                        encoding="utf-8",
                        max_input_bytes=80_000,
                        chunk_bytes=60_000,
                        models=("gemini-*",),
                    ),
                )
            }
        )
        matched = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-4-carbon"), glob_cfg)
        self.assertEqual(matched.strategy, "stream_json_chunked")
        self.assertEqual(matched.max_input_bytes, 80_000)
        self.assertEqual(matched.chunk_bytes, 60_000)

        unmatched = resolve_prompt_delivery(agy, Candidate("antigravity", "other-model"), glob_cfg)
        self.assertEqual(unmatched.strategy, "passthrough")
        self.assertTrue(unmatched.enabled)

        # Explicit enabled: false overrides provider default
        disabled_cfg = RouterConfig(
            providers={
                "antigravity": ProviderConfig(
                    "antigravity",
                    prompt_delivery=PromptDeliveryRule(strategy="passthrough", enabled=False),
                )
            }
        )
        disabled = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-4-neon"), disabled_cfg)
        self.assertEqual(disabled.strategy, "passthrough")
        self.assertFalse(disabled.enabled)

        # Rule list: first match wins; explicit empty list disables provider default
        list_cfg = RouterConfig(
            providers={
                "antigravity": ProviderConfig(
                    "antigravity",
                    prompt_delivery=(
                        PromptDeliveryRule(strategy="passthrough", enabled=False, models=("gemini-tiny-*",)),
                        PromptDeliveryRule(
                            strategy="stream_json_chunked",
                            enabled=True,
                            max_input_bytes=120_000,
                            models=("gemini-*",),
                        ),
                    ),
                )
            }
        )
        tiny = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-tiny-1"), list_cfg)
        self.assertEqual((tiny.strategy, tiny.enabled), ("passthrough", False))
        regular = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-4-neon"), list_cfg)
        self.assertEqual((regular.strategy, regular.max_input_bytes), ("stream_json_chunked", 120_000))

        empty_cfg = RouterConfig(providers={"antigravity": ProviderConfig("antigravity", prompt_delivery=())})
        empty = resolve_prompt_delivery(agy, Candidate("antigravity", "gemini-4-neon"), empty_cfg)
        self.assertEqual((empty.strategy, empty.enabled), ("passthrough", True))

        # provider=None falls back to passthrough
        none_res = resolve_prompt_delivery(None, Candidate("unknown", "m1"), None)
        self.assertEqual((none_res.strategy, none_res.enabled), ("passthrough", True))

    def test_register_custom_transport_and_validate_config(self) -> None:
        class DummyTransport(PromptTransport):
            name = "dummy_test_transport"

            def execute(self, command, candidate, prompt, env, timeout, policy):
                return 0, f"dummy:{candidate.model}", ""

        plugin = DummyTransport()
        self.addCleanup(lambda: TRANSPORTS.pop(plugin.name, None))
        register_transport(plugin)
        self.assertIs(get_transport(plugin.name), plugin)

        cfg = RouterConfig(
            providers={
                "codex": ProviderConfig(
                    "codex",
                    prompt_delivery=PromptDeliveryRule(
                        strategy=plugin.name,
                        enabled=True,
                        max_input_bytes=4096,
                    ),
                )
            },
            profiles={
                "p": ProfileConfig("p", "fallback", [Candidate("codex", "gpt-test")]),
            },
        )
        self.assertEqual(validate_config(cfg), [])

        with self.assertRaises(KeyError):
            get_transport("nonexistent_transport")
        with self.assertRaises(TypeError):
            register_transport("not-a-transport")  # type: ignore[arg-type]

    def test_passthrough_transport_plain_and_stream_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            transport = PassthroughTransport()
            plain_cli = _write_fake_stream_cli(
                root,
                "import sys\nprint('plain:' + sys.stdin.read(), end='')\n",
                name="plain",
            )
            rc, out, err = transport.execute(
                [plain_cli], Candidate("codex", "m"), "abc", {}, 5, PromptDeliveryRule()
            )
            self.assertEqual((rc, out, err), (0, "plain:abc", ""))

            agy_cli = _write_fake_stream_cli(
                root,
                """
import json, sys
req = json.loads(sys.stdin.readline())
text = req["message"]["content"][0]["text"]
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok:" + text}}))
""",
                name="agy_single",
            )
            rc, out, err = transport.execute(
                [agy_cli], Candidate("antigravity", "gemini-4-neon"), "xyz", {}, 5, PromptDeliveryRule()
            )
            self.assertEqual((rc, out, err), (0, "ok:xyz", ""))


if __name__ == "__main__":
    unittest.main()
