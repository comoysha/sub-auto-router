import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from sub_auto_router.cli import main as cli_main
from sub_auto_router.config import (
    ENV_CONFIG_PATH,
    get_example_config_path,
    load_config,
    load_env_settings,
    resolve_config_path,
    save_config,
    validate_config,
)
from sub_auto_router.models import (
    AlertsConfig,
    Candidate,
    ProfileConfig,
    PromptDeliveryRule,
    ProviderConfig,
    RouterConfig,
)


class ConfigTests(unittest.TestCase):
    def test_example_config_loads_and_validates(self) -> None:
        example_path = get_example_config_path()
        self.assertIsNotNone(example_path)
        assert example_path is not None

        config = load_config(example_path)
        self.assertEqual(config.version, 1)
        self.assertEqual(validate_config(config), [])
        self.assertEqual(
            set(config.providers.keys()),
            {"codex", "claude", "kimi", "grok", "antigravity"},
        )
        self.assertIn("coding", config.profiles)
        self.assertIn("burn-quota", config.profiles)
        self.assertIn("high", config.profiles)
        self.assertIn("medium", config.profiles)
        self.assertIn("low", config.profiles)
        self.assertEqual(config.profiles["coding"].strategy, "fallback")
        self.assertEqual(config.profiles["burn-quota"].strategy, "burn-first")
        agy_delivery = config.providers["antigravity"].prompt_delivery
        self.assertIsInstance(agy_delivery, PromptDeliveryRule)
        assert isinstance(agy_delivery, PromptDeliveryRule)
        self.assertEqual(agy_delivery.strategy, "stream_json_chunked")
        self.assertEqual(agy_delivery.max_input_bytes, 150_000)
        self.assertEqual(agy_delivery.chunk_bytes, 150_000)
        self.assertEqual(agy_delivery.models, ("*",))

        # Verify reasoning_effort and extra_args exist in example candidates
        burn_candidates = config.profiles["burn-quota"].candidates
        self.assertEqual(burn_candidates[0].reasoning_effort, "low")
        self.assertEqual(burn_candidates[-1].extra_args, ("--sandbox",))
        for profile in config.profiles.values():
            for cand in profile.candidates:
                self.assertEqual(cand.reasoning_effort, "low")

    def test_fallback_to_example_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = Path(tmpdir) / "nonexistent.yaml"
            env = {ENV_CONFIG_PATH: str(missing_path)}
            resolved, is_example = resolve_config_path(env=env, fallback_to_example=True)
            self.assertTrue(is_example)
            self.assertEqual(resolved.name, "profiles.example.yaml")

            config = load_config(env=env, fallback_to_example=True)
            self.assertEqual(validate_config(config), [])

            with self.assertRaises(FileNotFoundError):
                load_config(env=env, fallback_to_example=False)

    def test_save_and_reload_roundtrip_with_reasoning_effort(self) -> None:
        original = RouterConfig(
            version=1,
            defaults={
                "profile": "coding",
                "reserve_pct": 10.0,
                "probe_cache_ttl_seconds": 30,
                "cooldown_seconds": 600,
            },
            providers={
                "codex": ProviderConfig(name="codex", enabled=True, binary="codex", reserve_pct=5.0),
                "claude": ProviderConfig(name="claude", enabled=True, binary="claude", reserve_pct=8.0),
            },
            profiles={
                "coding": ProfileConfig(
                    name="coding",
                    strategy="fallback",
                    description="Primary coding profile",
                    candidates=[
                        Candidate(
                            provider="codex",
                            model="gpt-5.4",
                            reasoning_effort="xhigh",
                            extra_args=("--full-auto", "--json"),
                        ),
                        Candidate(
                            provider="claude",
                            model="claude-sonnet-4-6",
                            reasoning_effort="medium",
                        ),
                    ],
                )
            },
            alerts=AlertsConfig(
                feishu_enabled=True,
                warn_remaining_pct=20.0,
                notify_on_failover=False,
                dedup_seconds=900,
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "nested" / "profiles.yaml"
            written = save_config(original, target)
            self.assertEqual(written, target)
            self.assertTrue(target.is_file())

            # Load via SUB_ROUTER_CONFIG env var
            reloaded = load_config(env={ENV_CONFIG_PATH: str(target)})
            self.assertEqual(validate_config(reloaded), [])
            self.assertEqual(reloaded.version, original.version)
            self.assertEqual(reloaded.defaults, original.defaults)
            self.assertEqual(reloaded.providers, original.providers)
            self.assertEqual(reloaded.profiles, original.profiles)
            self.assertEqual(reloaded.alerts, original.alerts)

            first = reloaded.profiles["coding"].candidates[0]
            self.assertEqual(first.reasoning_effort, "xhigh")
            self.assertEqual(first.extra_args, ("--full-auto", "--json"))

            second = reloaded.profiles["coding"].candidates[1]
            self.assertEqual(second.reasoning_effort, "medium")
            self.assertEqual(second.extra_args, ())

    def test_validate_config_catches_errors(self) -> None:
        bad = RouterConfig(
            version=2,
            defaults={"profile": "missing", "reserve_pct": 120, "cooldown_seconds": 0},
            providers={
                "codex": ProviderConfig(name="codex", enabled=True, binary="codex", reserve_pct=-1.0),
            },
            profiles={
                "broken": ProfileConfig(
                    name="broken",
                    strategy="random-walk",
                    candidates=[
                        Candidate(
                            provider="unknown_cli",
                            model="",
                            reasoning_effort="super-ultra",
                            extra_args=("",),
                        )
                    ],
                )
            },
            alerts=AlertsConfig(warn_remaining_pct=150.0, dedup_seconds=-10),
        )

        errors = validate_config(bad)
        joined = "\n".join(errors)
        self.assertIn("Unsupported config version", joined)
        self.assertIn("unknown profile 'missing'", joined)
        self.assertIn("defaults.reserve_pct", joined)
        self.assertIn("defaults.cooldown_seconds", joined)
        self.assertIn("reserve_pct must be between 0 and 100", joined)
        self.assertIn("invalid strategy", joined)
        self.assertIn("unknown provider 'unknown_cli'", joined)
        self.assertIn("non-empty model", joined)
        self.assertIn("invalid reasoning_effort", joined)
        self.assertIn("extra_args[0]", joined)
        self.assertIn("warn_remaining_pct", joined)
        self.assertIn("dedup_seconds", joined)

    def test_load_env_settings(self) -> None:
        defaults = load_env_settings(env={})
        self.assertIsNone(defaults.feishu_notify_webhook)
        self.assertEqual(defaults.host, "127.0.0.1")
        self.assertEqual(defaults.port, 8787)
        self.assertIsNone(defaults.token)

        custom = load_env_settings(
            env={
                "FEISHU_NOTIFY_WEBHOOK": "https://example.invalid/hook/placeholder",
                "SUB_ROUTER_HOST": "0.0.0.0",
                "SUB_ROUTER_PORT": "9090",
                "SUB_ROUTER_TOKEN": "demo-token",
            }
        )
        self.assertEqual(custom.feishu_notify_webhook, "https://example.invalid/hook/placeholder")
        self.assertEqual(custom.host, "0.0.0.0")
        self.assertEqual(custom.port, 9090)
        self.assertEqual(custom.token, "demo-token")
        self.assertEqual(custom.to_dict(redact_secrets=True)["token"], "***")
        self.assertEqual(custom.to_dict(redact_secrets=True)["feishu_notify_webhook"], "***")

        with self.assertRaises(ValueError):
            load_env_settings(env={"SUB_ROUTER_PORT": "not-a-port"})
        with self.assertRaises(ValueError):
            load_env_settings(env={"SUB_ROUTER_PORT": "70000"})

    def test_cli_profiles_commands(self) -> None:
        example = get_example_config_path()
        assert example is not None

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli_main(["--config", str(example), "--json", "profiles", "list"])
        self.assertEqual(code, 0)
        listed = json.loads(stdout.getvalue())
        names = {p["name"] for p in listed["profiles"]}
        self.assertEqual(names, {
            "coding", "burn-quota", "high", "medium", "low",
            "reading-prep", "digest-cheap", "digest-writer",
        })

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli_main(["--config", str(example), "--json", "profiles", "show", "burn-quota"])
        self.assertEqual(code, 0)
        shown = json.loads(stdout.getvalue())
        self.assertEqual(shown["strategy"], "burn-first")
        self.assertEqual(shown["candidates"][0]["reasoning_effort"], "low")

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli_main(["--config", str(example), "profiles", "validate"])
        self.assertEqual(code, 0)
        self.assertIn("OK:", stdout.getvalue())

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = cli_main(["--config", str(example), "profiles", "show", "does-not-exist"])
        self.assertEqual(code, 1)

    def test_prompt_delivery_roundtrip_single_list_empty_and_omitted(self) -> None:
        original = RouterConfig(
            version=1,
            providers={
                "codex": ProviderConfig(name="codex", binary="codex"),
                "antigravity": ProviderConfig(
                    name="antigravity",
                    binary="agy",
                    prompt_delivery=PromptDeliveryRule(
                        strategy="stream_json_chunked",
                        enabled=True,
                        encoding="utf-8",
                        max_input_bytes=120_000,
                        chunk_bytes=100_000,
                        models=("gemini-*",),
                    ),
                ),
                "claude": ProviderConfig(
                    name="claude",
                    binary="claude",
                    prompt_delivery=(
                        PromptDeliveryRule(strategy="passthrough", enabled=False, models=("claude-haiku-*",)),
                        PromptDeliveryRule(
                            strategy="stream_json_chunked",
                            enabled=True,
                            encoding="utf-8",
                            max_input_bytes=80_000,
                            models=("*",),
                        ),
                    ),
                ),
                "grok": ProviderConfig(name="grok", binary="grok", prompt_delivery=()),
            },
            profiles={
                "coding": ProfileConfig(
                    name="coding",
                    strategy="fallback",
                    candidates=[Candidate("codex", "gpt-test")],
                )
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "profiles.yaml"
            save_config(original, target)
            raw_yaml = target.read_text(encoding="utf-8")
            self.assertIn("prompt_delivery:", raw_yaml)
            reloaded = load_config(target)
            self.assertEqual(validate_config(reloaded), [])
            self.assertIsNone(reloaded.providers["codex"].prompt_delivery)
            self.assertEqual(
                reloaded.providers["antigravity"].prompt_delivery,
                original.providers["antigravity"].prompt_delivery,
            )
            self.assertEqual(
                reloaded.providers["claude"].prompt_delivery,
                original.providers["claude"].prompt_delivery,
            )
            self.assertEqual(reloaded.providers["grok"].prompt_delivery, ())

    def test_validate_prompt_delivery_errors_and_from_dict_guards(self) -> None:
        bad = RouterConfig(
            version=1,
            providers={
                "codex": ProviderConfig(
                    name="codex",
                    binary="codex",
                    prompt_delivery=(
                        PromptDeliveryRule(strategy="unknown_strat", enabled=True, max_input_bytes=2048),
                        PromptDeliveryRule(strategy="stream_json_chunked", encoding="bad-codec-xyz", max_input_bytes=2048),
                        PromptDeliveryRule(strategy="stream_json_chunked", max_input_bytes=512),
                        PromptDeliveryRule(strategy="stream_json_chunked", max_input_bytes=4096, chunk_bytes=8192),
                        PromptDeliveryRule(strategy="stream_json_chunked", max_input_bytes=True),  # type: ignore[arg-type]
                        PromptDeliveryRule(strategy="stream_json_chunked", max_input_bytes=4096, models=()),
                    ),
                )
            },
            profiles={
                "coding": ProfileConfig(
                    name="coding",
                    strategy="fallback",
                    candidates=[Candidate("codex", "gpt-test")],
                )
            },
        )
        joined = "\n".join(validate_config(bad))
        self.assertIn("unknown_strat", joined)
        self.assertIn("bad-codec-xyz", joined)
        self.assertIn("max_input_bytes must be an integer >= 1024", joined)
        self.assertIn("chunk_bytes (8192) must be <= max_input_bytes (4096)", joined)
        self.assertIn("got True", joined)
        self.assertIn("models must be a non-empty tuple", joined)

        with self.assertRaises(ValueError):
            PromptDeliveryRule.from_dict({"models": "gemini-*"})
        with self.assertRaises(ValueError):
            PromptDeliveryRule.from_dict({"models": []})
        with self.assertRaises(ValueError):
            PromptDeliveryRule.from_dict({"enabled": "false"})
        with self.assertRaises(ValueError):
            ProviderConfig.from_dict({"prompt_delivery": "invalid"}, name="codex")


if __name__ == "__main__":
    unittest.main()
