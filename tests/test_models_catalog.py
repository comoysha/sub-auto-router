from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from sub_auto_router.cli import main as cli_main
from sub_auto_router.config import save_config
from sub_auto_router.models import (
    AlertsConfig,
    Candidate,
    ModelOption,
    ProfileConfig,
    ProviderConfig,
    ProviderModelCatalog,
    RouterConfig,
)
from sub_auto_router.providers import discover_all_models
from sub_auto_router.providers.antigravity import (
    AntigravityProvider,
    parse_antigravity_models_output,
)
from sub_auto_router.providers.claude import ClaudeProvider
from sub_auto_router.providers.codex import CodexProvider
from sub_auto_router.providers.grok import GrokProvider
from sub_auto_router.providers.kimi import KimiProvider
from sub_auto_router.server.app import create_server
from sub_auto_router.state import StateStore


class ProviderModelDiscoveryTests(unittest.TestCase):
    def test_codex_reads_desktop_and_standard_model_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "models_cache.codex_work_desktop.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {
                                "slug": "gpt-6.2-sol",
                                "display_name": "GPT-6.2-Sol",
                                "description": "Fast everyday coding model",
                                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (root / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": [
                            {"slug": "gpt-6.2-sol", "display_name": "Duplicate"},
                            {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            catalog = CodexProvider(codex_home=root).list_models()

        self.assertEqual(catalog.provider, "codex")
        self.assertEqual([m.id for m in catalog.models], ["gpt-6.2-sol", "gpt-6-luna"])
        self.assertEqual(catalog.models[0].efforts, ("low", "high"))
        self.assertIn("models_cache.codex_work_desktop.json", catalog.source)

    def test_claude_returns_evergreen_aliases_and_catalog_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat_dir = Path(tmp)
            (cat_dir / "published-floor.json").write_text("{}", encoding="utf-8")
            (cat_dir / "a.json").write_text(
                json.dumps(
                    {
                        "fetchedAt": 2000,
                        "catalog": {
                            "config": {
                                "models": [
                                    {
                                        "id": "claude-opus-5-5",
                                        "name": "Opus 5.5",
                                        "disabled": True,
                                        "runtime": {"effort_levels": ["low", "medium", "high"]},
                                    }
                                ]
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            (cat_dir / "b.json").write_text(
                json.dumps(
                    {
                        "fetchedAt": 1000,
                        "catalog": {
                            "config": {
                                "models": [
                                    {
                                        "id": "claude-opus-5-5",
                                        "name": "Opus 5.5",
                                        "disabled": False,
                                    },
                                    {
                                        "id": "claude-sonnet-5-5",
                                        "name": "Sonnet 5.5",
                                    },
                                ]
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            catalog = ClaudeProvider(model_catalog_dir=cat_dir).list_models()

        ids = [m.id for m in catalog.models]
        self.assertEqual(ids[:4], ["opus", "sonnet", "haiku", "fable"])
        self.assertTrue(all(m.is_alias for m in catalog.models[:4]))
        self.assertIn("claude-opus-5-5", ids)
        self.assertIn("claude-sonnet-5-5", ids)
        opus = next(m for m in catalog.models if m.id == "claude-opus-5-5")
        self.assertFalse(opus.disabled)
        self.assertEqual(opus.efforts, ("low", "medium", "high"))

    def test_kimi_parses_config_toml_models_with_default_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            toml_path = Path(tmp) / "config.toml"
            toml_path.write_text(
                'default_model = "kimi-code/k3.1-pro"\n'
                '[models."kimi-code/k3"]\n'
                'model = "k3"\n'
                'max_context_size = 1048576\n'
                '[models."kimi-code/k3.1-pro"]\n'
                'model = "k3.1-pro"\n'
                'max_context_size = 1048576\n',
                encoding="utf-8",
            )
            catalog = KimiProvider(model_config_paths=[toml_path]).list_models()

        self.assertEqual([m.id for m in catalog.models], ["kimi-code/k3.1-pro", "kimi-code/k3"])
        self.assertTrue(catalog.models[0].is_default)
        self.assertEqual(catalog.models[0].description, "1024K ctx")

    def test_grok_reads_local_cache_and_falls_back_to_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            grok_home = Path(tmp)
            ah = grok_home / "agent-host"
            ah.mkdir()
            (ah / "models_cache.json").write_text(
                json.dumps(
                    {
                        "models": {
                            "0000": {
                                "name": "grok-4.7",
                                "clientDisplayName": "Grok 4.7",
                                "defaultOn": True,
                                "parameterDefinitions": [
                                    {
                                        "id": "reasoning_effort",
                                        "parameterType": {
                                            "enumParameter": {
                                                "values": [{"value": "low"}, {"value": "high"}]
                                            }
                                        },
                                    }
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            catalog = GrokProvider(grok_home=grok_home).list_models()

        self.assertEqual([m.id for m in catalog.models], ["grok-4.7"])
        self.assertTrue(catalog.models[0].is_default)
        self.assertEqual(catalog.models[0].efforts, ("low", "high"))

        # CLI fallback when no cache exists
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.CompletedProcess(
                ["/mock/grok", "models"],
                0,
                stdout="Available models:\n  * grok-4.7 (default)\n  - grok-4.6\n",
                stderr="",
            )
            provider = GrokProvider(
                grok_home=Path(tmp),
                models_runner=lambda cmd, t: proc,
            )
            with mock.patch.object(GrokProvider, "find_binary", return_value="/mock/grok"):
                cli_cat = provider.list_models()
        self.assertEqual([m.id for m in cli_cat.models], ["grok-4.7", "grok-4.6"])
        self.assertTrue(cli_cat.models[0].is_default)

    def test_antigravity_collapses_effort_suffixes(self) -> None:
        raw = (
            "\rFetching available models...\r"
            "gemini-4-carbon-high    Gemini 4 Carbon (High)\n"
            "gemini-4-carbon-low     Gemini 4 Carbon (Low)\n"
            "gemini-4-neon-medium    Gemini 4 Neon (Medium)\n"
            "gemini-pro-orchestrator Orchestrator (Carbon)\n"
        )
        models = parse_antigravity_models_output(raw)
        self.assertEqual([m.id for m in models], ["gemini-4-carbon", "gemini-4-neon", "gemini-pro-orchestrator"])
        self.assertEqual(models[0].label, "Gemini 4 Carbon")
        self.assertEqual(models[0].efforts, ("low", "high"))

        proc = subprocess.CompletedProcess(["/mock/agy", "models"], 0, stdout=raw, stderr="")
        provider = AntigravityProvider(command_runner=lambda cmd, t: proc)
        with mock.patch.object(AntigravityProvider, "find_binary", return_value="/mock/agy"):
            cat = provider.list_models()
        self.assertEqual(len(cat.models), 3)


class DiscoverCacheAndApiTests(unittest.TestCase):
    def test_state_store_and_discover_all_models_caching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(state_dir=tmp)
            config = RouterConfig(
                version=1,
                defaults={"model_cache_ttl_seconds": 3600},
                providers={"codex": ProviderConfig(name="codex", enabled=True, binary="codex")},
                profiles={},
                alerts=AlertsConfig(),
            )
            calls = {"n": 0}

            class FakeProvider(CodexProvider):
                def list_models(self, cfg=None, timeout=15):
                    calls["n"] += 1
                    return ProviderModelCatalog(
                        provider="codex",
                        models=[ModelOption(id=f"model-v{calls['n']}")],
                        source="fake",
                    )

            now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
            first = discover_all_models(
                config,
                state_store=store,
                refresh=False,
                now=now,
                providers={"codex": FakeProvider()},
            )
            second = discover_all_models(
                config,
                state_store=store,
                refresh=False,
                now=now + timedelta(minutes=10),
                providers={"codex": FakeProvider()},
            )
            refreshed = discover_all_models(
                config,
                state_store=store,
                refresh=True,
                now=now + timedelta(minutes=11),
                providers={"codex": FakeProvider()},
            )

        self.assertEqual(first["codex"].models[0].id, "model-v1")
        self.assertEqual(second["codex"].models[0].id, "model-v1")
        self.assertEqual(refreshed["codex"].models[0].id, "model-v2")
        self.assertEqual(calls["n"], 2)

    def test_http_api_models_and_cli_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "profiles.yaml"
            state_dir = Path(tmp) / "state"
            cfg = RouterConfig(
                version=1,
                defaults={"profile": "coding"},
                providers={"codex": ProviderConfig(name="codex", enabled=True, binary="codex")},
                profiles={
                    "coding": ProfileConfig(
                        name="coding",
                        strategy="fallback",
                        candidates=[Candidate(provider="codex", model="gpt-6.2-sol", reasoning_effort="low")],
                    )
                },
                alerts=AlertsConfig(),
            )
            save_config(cfg, cfg_path)

            fake_catalog = {
                "codex": ProviderModelCatalog(
                    provider="codex",
                    models=[ModelOption(id="gpt-6.2-sol", label="GPT-6.2-Sol", efforts=("low", "high"))],
                    source="models_cache.json",
                    checked_at="2026-12-06T12:00:00Z",
                )
            }
            server = create_server(
                "127.0.0.1",
                0,
                config_path=cfg_path,
                state_dir=state_dir,
                discover_models_fn=lambda *a, **kw: fake_catalog,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/models") as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["providers"]["codex"]["models"][0]["id"], "gpt-6.2-sol")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

            out = io.StringIO()
            with (
                mock.patch("sub_auto_router.cli.discover_all_models", return_value=fake_catalog),
                redirect_stdout(out),
            ):
                rc = cli_main(["--config", str(cfg_path), "--state-dir", str(state_dir), "models", "--json"])
            self.assertEqual(rc, 0)
            parsed = json.loads(out.getvalue())
            self.assertEqual(parsed["codex"]["models"][0]["id"], "gpt-6.2-sol")


if __name__ == "__main__":
    unittest.main()
