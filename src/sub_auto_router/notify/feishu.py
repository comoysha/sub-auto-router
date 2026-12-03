"""飞书群通知（自定义机器人 Webhook）。

安全规范：
- 显式禁用代理（ProxyHandler({})）直连飞书 Webhook，超时 5s。
- 支持注入 poster 以便单元测试不发真实网络请求。
- 失败永不抛异常，且日志中严禁打印完整 Webhook URL。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any, Callable, Dict, Optional

PROJECT = "sub-auto-router"
WEBHOOK_ENV = "FEISHU_NOTIFY_WEBHOOK"
TIMEOUT_SECONDS = 5
LEVEL_COLORS: Dict[str, str] = {
    "error": "red",
    "warning": "orange",
    "success": "green",
    "info": "blue",
}

# poster(url, payload) -> 飞书响应（已解析的 JSON）。测试时注入假的，不真发。
Poster = Callable[[str, Dict[str, Any]], Any]


def resolve_webhook_url(
    webhook_url: Optional[str] = None,
    *,
    webhook_env: str = WEBHOOK_ENV,
) -> str:
    """解析飞书 Webhook URL：优先显式参数，其次环境变量。"""
    if webhook_url is not None and webhook_url.strip():
        return webhook_url.strip()
    env_name = (webhook_env or WEBHOOK_ENV).strip()
    return os.environ.get(env_name, "").strip()


def _http_post(url: str, payload: Dict[str, Any]) -> Any:
    """直连飞书 Webhook（显式禁用代理，超时 5s）。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))


def post_feishu_message(
    payload: Dict[str, Any],
    *,
    webhook_url: Optional[str] = None,
    webhook_env: str = WEBHOOK_ENV,
    poster: Optional[Poster] = None,
) -> bool:
    """发送一条飞书消息。仅当飞书确认收下（code == 0）才返回 True；永不抛异常。"""
    url = resolve_webhook_url(webhook_url, webhook_env=webhook_env)
    if not url:
        return False

    try:
        data = (poster or _http_post)(url, payload)
    except Exception as exc:  # noqa: BLE001 - 通知失败不能影响主流程
        # 仅打印异常类型：异常消息中可能包含完整 Webhook URL，严禁输出到日志
        print(f"[feishu] 发送失败: {type(exc).__name__}", file=sys.stderr)
        return False

    if not isinstance(data, dict):
        print("[feishu] 响应不是 JSON 对象，视为未送达", file=sys.stderr)
        return False

    code = data.get("code", data.get("StatusCode"))
    if code != 0:
        print(f"[feishu] 飞书未收下: code={code} msg={data.get('msg')}", file=sys.stderr)
        return False

    return True


def notify_text(
    title: str,
    body: str = "",
    *,
    webhook_url: Optional[str] = None,
    webhook_env: str = WEBHOOK_ENV,
    poster: Optional[Poster] = None,
) -> bool:
    """发送纯文本通知，第一行自动加项目名前缀。"""
    text = f"[{PROJECT}] {title}" + (f"\n{body}" if body else "")
    return post_feishu_message(
        {"msg_type": "text", "content": {"text": text}},
        webhook_url=webhook_url,
        webhook_env=webhook_env,
        poster=poster,
    )


def notify_card(
    title: str,
    markdown: str,
    *,
    level: str = "info",
    note: str = "",
    webhook_url: Optional[str] = None,
    webhook_env: str = WEBHOOK_ENV,
    poster: Optional[Poster] = None,
) -> bool:
    """发送交互卡片通知。level: error / warning / success / info。"""
    elements: list[Dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": markdown}}
    ]
    if note:
        elements.append({"tag": "hr"})
        elements.append(
            {"tag": "note", "elements": [{"tag": "lark_md", "content": note}]}
        )
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": LEVEL_COLORS.get(level, "blue"),
            "title": {"tag": "plain_text", "content": f"[{PROJECT}] {title}"},
        },
        "elements": elements,
    }
    return post_feishu_message(
        {"msg_type": "interactive", "card": card},
        webhook_url=webhook_url,
        webhook_env=webhook_env,
        poster=poster,
    )


def send_test_notification(
    *,
    webhook_url: Optional[str] = None,
    webhook_env: str = WEBHOOK_ENV,
    poster: Optional[Poster] = None,
) -> bool:
    """发送一条测试卡片通知，用于验证飞书 Webhook 配置是否可用。"""
    return notify_card(
        title="通知测试成功",
        markdown="**Sub Auto Router** 飞书通知通道已连通。\n\n后续将在额度预警、故障切换或巡检异常时向此群推送卡片。",
        level="success",
        note="来自 sub-auto-router 测试消息",
        webhook_url=webhook_url,
        webhook_env=webhook_env,
        poster=poster,
    )
