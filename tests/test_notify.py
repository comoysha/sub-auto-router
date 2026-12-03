from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sub_auto_router.notify import (
    WEBHOOK_ENV,
    evaluate_alerts,
    notify_card,
    notify_failover,
    notify_text,
    post_feishu_message,
    run_watch,
    send_test_notification,
)


class FeishuNotifyTests(unittest.TestCase):
    def test_no_webhook_silently_skips(self) -> None:
        called = False

        def fake_poster(url: str, payload: dict) -> dict:
            nonlocal called
            called = True
            return {"code": 0}

        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stderr(stderr):
                ok = post_feishu_message({"msg_type": "text"}, poster=fake_poster)

        self.assertFalse(ok)
        self.assertFalse(called)
        self.assertEqual(stderr.getvalue(), "")

    def test_code_zero_returns_true(self) -> None:
        captured: list[tuple[str, dict]] = []

        def fake_poster(url: str, payload: dict) -> dict:
            captured.append((url, payload))
            return {"code": 0, "msg": "ok"}

        ok = post_feishu_message(
            {"msg_type": "text", "content": {"text": "hello"}},
            webhook_url="https://example.invalid/hook/secret-token-123",
            poster=fake_poster,
        )
        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "https://example.invalid/hook/secret-token-123")

    def test_exception_caught_without_leaking_webhook_url(self) -> None:
        secret_url = "https://open.feishu.cn/open-apis/bot/v2/hook/super-secret-xyz"

        def failing_poster(url: str, payload: dict) -> dict:
            raise RuntimeError(f"connection failed for {url}")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ok = post_feishu_message(
                {"msg_type": "text"},
                webhook_url=secret_url,
                poster=failing_poster,
            )

        self.assertFalse(ok)
        err_output = stderr.getvalue()
        self.assertIn("RuntimeError", err_output)
        self.assertNotIn("super-secret-xyz", err_output)
        self.assertNotIn(secret_url, err_output)

    def test_notify_card_and_test_notification_format(self) -> None:
        payloads: list[dict] = []

        def fake_poster(url: str, payload: dict) -> dict:
            payloads.append(payload)
            return {"StatusCode": 0}

        ok_card = notify_card(
            title="额度预警",
            markdown="**codex** 剩余 10%",
            level="warning",
            note="测试备注",
            webhook_url="https://example.invalid/hook/test",
            poster=fake_poster,
        )
        ok_text = notify_text(
            "状态同步",
            "全部正常",
            webhook_url="https://example.invalid/hook/test",
            poster=fake_poster,
        )
        ok_test = send_test_notification(
            webhook_url="https://example.invalid/hook/test",
            poster=fake_poster,
        )

        self.assertTrue(ok_card)
        self.assertTrue(ok_text)
        self.assertTrue(ok_test)
        self.assertEqual(len(payloads), 3)

        card_payload = payloads[0]
        self.assertEqual(card_payload["msg_type"], "interactive")
        self.assertEqual(card_payload["card"]["header"]["template"], "orange")
        self.assertIn("sub-auto-router", card_payload["card"]["header"]["title"]["content"])
        self.assertEqual(len(card_payload["card"]["elements"]), 3)

        text_payload = payloads[1]
        self.assertEqual(text_payload["msg_type"], "text")
        self.assertIn("[sub-auto-router] 状态同步", text_payload["content"]["text"])

        test_payload = payloads[2]
        self.assertEqual(test_payload["card"]["header"]["template"], "green")


class AlertsTests(unittest.TestCase):
    def _make_config(self, warn_pct: float = 15.0, dedup_seconds: int = 3600) -> SimpleNamespace:
        return SimpleNamespace(
            alerts=SimpleNamespace(
                enabled=True,
                warn_remaining_pct=warn_pct,
                dedup_seconds=dedup_seconds,
                webhook_url="https://example.invalid/hook/alerts",
                webhook_env=WEBHOOK_ENV,
            )
        )

    def test_low_quota_and_dedup_and_retrigger_after_expiry(self) -> None:
        sent: list[dict] = []

        def fake_poster(url: str, payload: dict) -> dict:
            sent.append(payload)
            return {"code": 0}

        statuses = [
            SimpleNamespace(
                provider="codex",
                enabled=True,
                installed=True,
                healthy=True,
                windows=[
                    SimpleNamespace(name="5h", remaining_pct=12.0, active=True, reset_at="14:00"),
                    SimpleNamespace(name="weekly", remaining_pct=80.0, active=True),
                ],
            ),
            SimpleNamespace(
                provider="kimi",
                enabled=True,
                installed=True,
                healthy=False,
                error="probe timeout",
                windows=[],
            ),
            SimpleNamespace(
                provider="grok",
                enabled=True,
                installed=False,
                healthy=False,
                error="not installed",
                windows=[],
            ),
        ]

        cfg = self._make_config(warn_pct=15.0, dedup_seconds=600)

        with tempfile.TemporaryDirectory() as tmpdir:
            state_store = SimpleNamespace(state_dir=Path(tmpdir))

            # 1) 首次触发：codex 低额度 + kimi 巡检异常（grok 未安装不触发）
            first = evaluate_alerts(statuses, cfg, state_store, now=1000, notify=True, poster=fake_poster)
            self.assertEqual(len(first), 2)
            self.assertEqual({a["key"] for a in first}, {"low_quota:codex:5h", "unhealthy:kimi"})
            self.assertTrue(all(a["notified"] for a in first))
            self.assertEqual(len(sent), 2)

            state_file = Path(tmpdir) / "alert_state.json"
            self.assertTrue(state_file.exists())
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["low_quota:codex:5h"], 1000.0)

            # 2) 去重窗口内不重复推送
            second = evaluate_alerts(statuses, cfg, state_store, now=1300, notify=True, poster=fake_poster)
            self.assertEqual(second, [])
            self.assertEqual(len(sent), 2)

            # 3) 超过去重窗口后重新触发
            third = evaluate_alerts(statuses, cfg, state_store, now=1601, notify=True, poster=fake_poster)
            self.assertEqual(len(third), 2)
            self.assertEqual(len(sent), 4)

    def test_notify_failover_and_run_watch(self) -> None:
        sent: list[dict] = []

        def fake_poster(url: str, payload: dict) -> dict:
            sent.append(payload)
            return {"code": 0}

        cfg = self._make_config(warn_pct=20.0, dedup_seconds=300)

        ok = notify_failover(
            profile="coding",
            from_provider="claude",
            to_provider="codex",
            reason="rate limited (429)",
            config=cfg,
            poster=fake_poster,
        )
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        card_text = sent[0]["card"]["elements"][0]["text"]["content"]
        self.assertIn("coding", card_text)
        self.assertIn("claude → codex", card_text)
        self.assertIn("429", card_text)

        statuses = [
            {
                "provider": "claude",
                "enabled": True,
                "installed": True,
                "healthy": True,
                "windows": [{"name": "5h", "remaining_pct": 5.0}],
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            summary = run_watch(cfg, Path(tmpdir), statuses, notify=True, poster=fake_poster, now=2000)
            self.assertEqual(summary["triggered"], 1)
            self.assertEqual(summary["notified"], 1)
            self.assertEqual(summary["alerts"][0]["level"], "error")


if __name__ == "__main__":
    unittest.main()
