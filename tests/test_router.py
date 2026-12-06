import unittest
from datetime import datetime, timedelta, timezone

from sub_auto_router.models import (
    AlertsConfig,
    Candidate,
    ProfileConfig,
    ProviderConfig,
    ProviderStatus,
    QuotaWindow,
    RouteDecision,
    RouterConfig,
    format_utc,
)
from sub_auto_router.router import pick_candidate, score_burn_first


def _make_config(
    *,
    strategy: str,
    candidates: list[Candidate],
    disabled: set[str] | None = None,
    reserve_pct: float = 5.0,
) -> RouterConfig:
    disabled = disabled or set()
    providers = {
        name: ProviderConfig(
            name=name,
            enabled=name not in disabled,
            binary=name,
            reserve_pct=reserve_pct,
        )
        for name in ("codex", "claude", "kimi", "grok", "antigravity")
    }
    return RouterConfig(
        version=1,
        defaults={"profile": "test", "reserve_pct": reserve_pct},
        providers=providers,
        profiles={
            "test": ProfileConfig(
                name="test",
                strategy=strategy,
                candidates=candidates,
            )
        },
        alerts=AlertsConfig(),
    )


def _healthy_status(
    provider: str,
    *,
    windows: list[QuotaWindow] | None = None,
    cooldown_until: str | None = None,
    cooldown_reason: str | None = None,
) -> ProviderStatus:
    return ProviderStatus(
        provider=provider,
        installed=True,
        authenticated=True,
        healthy=True,
        windows=list(windows) if windows is not None else [],
        cooldown_until=cooldown_until,
        cooldown_reason=cooldown_reason,
    )


class RouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_fallback_skips_all_hard_failure_modes_in_order(self) -> None:
        candidates = [
            Candidate("codex", "gpt-5.4", reasoning_effort="high"),
            Candidate("claude", "claude-sonnet-4-6", reasoning_effort="medium"),
            Candidate("kimi", "kimi-for-coding"),
            Candidate("grok", "grok-code-fast-1"),
            Candidate("antigravity", "gemini-2.5-pro", reasoning_effort="low", extra_args=("--safe",)),
        ]
        config = _make_config(strategy="fallback", candidates=candidates, disabled={"codex"}, reserve_pct=5.0)
        statuses = {
            "codex": _healthy_status("codex"),
            "claude": ProviderStatus(
                provider="claude",
                installed=True,
                authenticated=True,
                healthy=True,
                cooldown_until=format_utc(self.now + timedelta(minutes=10)),
                cooldown_reason="http_429",
            ),
            "kimi": ProviderStatus(
                provider="kimi",
                installed=True,
                authenticated=False,
                healthy=False,
                error="login_required",
            ),
            "grok": _healthy_status(
                "grok",
                windows=[
                    QuotaWindow(
                        name="5h",
                        remaining_pct=5.0,  # Equal to reserve_pct -> hard skip
                        resets_at=format_utc(self.now + timedelta(hours=2)),
                        window_seconds=18000,
                    )
                ],
            ),
            "antigravity": _healthy_status(
                "antigravity",
                # Expired cooldown must NOT block selection
                cooldown_until=format_utc(self.now - timedelta(seconds=1)),
                cooldown_reason="old",
                windows=[
                    QuotaWindow(
                        name="5h",
                        remaining_pct=40.0,
                        resets_at=format_utc(self.now + timedelta(hours=3)),
                        window_seconds=18000,
                    )
                ],
            ),
        }

        decision = pick_candidate("test", config, statuses, now=self.now)
        self.assertIsNotNone(decision.selected)
        assert decision.selected is not None
        self.assertEqual(decision.selected.provider, "antigravity")
        self.assertEqual(decision.selected.model, "gemini-2.5-pro")
        self.assertEqual(decision.selected.reasoning_effort, "low")
        self.assertEqual(decision.selected.extra_args, ("--safe",))
        self.assertEqual(
            [s.provider for s in decision.skipped],
            ["codex", "claude", "kimi", "grok"],
        )
        self.assertEqual(decision.skipped[0].reason, "provider_disabled")
        self.assertIn("cooldown", decision.skipped[1].reason)
        self.assertEqual(decision.skipped[2].reason, "not_authenticated")
        self.assertIn("quota_low", decision.skipped[3].reason)

        # Verify RouteDecision serialization round-trip
        rehydrated = RouteDecision.from_dict(decision.to_dict())
        self.assertEqual(rehydrated, decision)

    def test_burn_first_prefers_shorter_reset_and_higher_remaining(self) -> None:
        candidates = [
            Candidate("codex", "gpt-5.4"),
            Candidate("claude", "claude-opus-4-6"),
            Candidate("kimi", "kimi-for-coding"),
            Candidate("grok", "grok-code-fast-1"),
        ]
        config = _make_config(strategy="burn-first", candidates=candidates)

        # codex: 80% left, resets in 10h -> 8 %/h
        # claude: 80% left, resets in 2h -> 40 %/h  (WINNER)
        # kimi: 30% left, resets in 2h -> 15 %/h
        # grok: no window telemetry -> fallback last
        statuses = {
            "codex": _healthy_status(
                "codex",
                windows=[QuotaWindow("weekly", 80.0, format_utc(self.now + timedelta(hours=10)), 604800)],
            ),
            "claude": _healthy_status(
                "claude",
                windows=[QuotaWindow("5h", 80.0, format_utc(self.now + timedelta(hours=2)), 18000)],
            ),
            "kimi": _healthy_status(
                "kimi",
                windows=[QuotaWindow("5h", 30.0, format_utc(self.now + timedelta(hours=2)), 18000)],
            ),
            "grok": _healthy_status("grok", windows=[]),
        }

        decision = pick_candidate("test", config, statuses, now=self.now)
        self.assertIsNotNone(decision.selected)
        assert decision.selected is not None
        self.assertEqual(decision.selected.provider, "claude")
        self.assertEqual(decision.skipped, [])

        self.assertGreater(
            score_burn_first(statuses["claude"], self.now) or 0.0,
            score_burn_first(statuses["kimi"], self.now) or 0.0,
        )
        self.assertGreater(
            score_burn_first(statuses["kimi"], self.now) or 0.0,
            score_burn_first(statuses["codex"], self.now) or 0.0,
        )
        self.assertIsNone(score_burn_first(statuses["grok"], self.now))

    def test_burn_first_windowless_fallback_and_tie_break(self) -> None:
        candidates = [
            Candidate("grok", "grok-code-fast-1"),
            Candidate("codex", "gpt-5.4"),
            Candidate("claude", "claude-sonnet-4-6"),
        ]
        config = _make_config(strategy="burn-first", candidates=candidates)

        # grok has no windows; codex and claude have identical score -> codex wins by order
        reset = format_utc(self.now + timedelta(hours=4))
        statuses = {
            "grok": _healthy_status("grok", windows=[]),
            "codex": _healthy_status("codex", windows=[QuotaWindow("5h", 60.0, reset, 18000)]),
            "claude": _healthy_status("claude", windows=[QuotaWindow("5h", 60.0, reset, 18000)]),
        }

        decision = pick_candidate("test", config, statuses, now=self.now)
        self.assertIsNotNone(decision.selected)
        assert decision.selected is not None
        self.assertEqual(decision.selected.provider, "codex")

        # When only windowless candidates remain, preserve original order (grok first)
        only_windowless_statuses = {
            "grok": _healthy_status("grok", windows=[]),
            "codex": ProviderStatus(provider="codex", installed=False),
            "claude": _healthy_status("claude", windows=[]),
        }
        decision2 = pick_candidate("test", config, only_windowless_statuses, now=self.now)
        self.assertIsNotNone(decision2.selected)
        assert decision2.selected is not None
        self.assertEqual(decision2.selected.provider, "grok")
        self.assertEqual(len(decision2.skipped), 1)
        self.assertEqual(decision2.skipped[0].reason, "not_installed")

    def test_all_candidates_exhausted_returns_none(self) -> None:
        candidates = [
            Candidate("codex", "gpt-5.4"),
            Candidate("claude", "claude-sonnet-4-6"),
            Candidate("kimi", "kimi-for-coding"),
        ]
        config = _make_config(strategy="fallback", candidates=candidates)
        statuses = {
            "codex": ProviderStatus(provider="codex", installed=False),
            "claude": ProviderStatus(
                provider="claude",
                installed=True,
                authenticated=True,
                healthy=False,
                error="probe_timeout",
            ),
            # kimi intentionally missing from statuses -> status_unavailable
        }

        decision = pick_candidate("test", config, statuses, now=self.now)
        self.assertIsNone(decision.selected)
        self.assertEqual(len(decision.skipped), 3)
        self.assertEqual(
            [s.reason for s in decision.skipped],
            ["not_installed", "unhealthy: probe_timeout", "status_unavailable"],
        )

    def test_unknown_profile_and_invalid_strategy(self) -> None:
        config = _make_config(strategy="fallback", candidates=[Candidate("codex", "gpt-5.4")])
        with self.assertRaises(KeyError):
            pick_candidate("missing", config, {}, now=self.now)

        bad_config = _make_config(strategy="unsupported", candidates=[Candidate("codex", "gpt-5.4")])
        with self.assertRaises(ValueError):
            pick_candidate("test", bad_config, {"codex": _healthy_status("codex")}, now=self.now)

    def test_grouped_windows_only_check_matching_model_family(self) -> None:
        ag_status = _healthy_status(
            "antigravity",
            windows=[
                QuotaWindow(name="Gemini Models/weekly", remaining_pct=0.0, window_seconds=604800),
                QuotaWindow(name="Gemini Models/5h", remaining_pct=0.0, window_seconds=18000),
                QuotaWindow(name="Claude and GPT models/weekly", remaining_pct=100.0, window_seconds=604800),
                QuotaWindow(name="Claude and GPT models/5h", remaining_pct=100.0, window_seconds=18000),
            ],
        )
        config = _make_config(
            strategy="fallback",
            candidates=[
                Candidate("antigravity", "gemini-4-neon"),
                Candidate("antigravity", "claude-sonnet-5-5"),
            ],
        )
        decision = pick_candidate("test", config, {"antigravity": ag_status}, now=self.now)
        self.assertIsNotNone(decision.selected)
        assert decision.selected is not None
        self.assertEqual(decision.selected.model, "claude-sonnet-5-5")
        self.assertEqual(len(decision.skipped), 1)
        self.assertIn("Gemini Models/weekly", decision.skipped[0].reason)


if __name__ == "__main__":
    unittest.main()
