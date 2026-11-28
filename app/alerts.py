from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import urlsplit

import httpx

from common.config import Settings


def summarize(payload: dict) -> str:
    if review := payload.get("review"):
        return "\n".join([review["summary"], *review["corrections"], *review["unresolved"]])
    if verification := payload.get("verification"):
        return "\n".join([f"核验 · {verification['status']}", verification["summary"], *verification["citations"]])
    strategy = payload["strategy"]
    checks = payload.get("quant", {})
    lines = [
        strategy["summary"],
        f"修辞概率 {strategy['rhetoric_probability']:.0%}　落地概率 {strategy['implementation_probability']:.0%}",
        "多方 · " + strategy["bull_case"],
        "空方 · " + strategy["bear_case"],
    ]
    if checks.get("flags"):
        lines.append("量化提醒 · " + " / ".join(checks["flags"]))
    for signal in checks.get("signals", [])[:6]:
        research = signal.get("historical_car", {})
        horizons = [f"{h}: {stats['average_car']:+.2%} (n={stats['n']})"
                    for h, stats in research.items() if stats.get("average_car") is not None]
        info = " · ".join(horizons) if horizons else "样本不足"
        lines.append(f"{signal['ticker']} {signal['direction']} · 历史 CAR {info}")
    return "\n".join(lines)


class Alerts:
    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self.client = client
        self.token = settings.telegram_bot_token.get_secret_value()
        self.chat = settings.telegram_chat_id
        self.feishu = settings.feishu_webhook.get_secret_value()
        self.signing_key = settings.feishu_webhook_secret.get_secret_value()
        if self.feishu:
            url = urlsplit(self.feishu)
            if (url.scheme != "https" or url.netloc not in {"open.feishu.cn", "open.larksuite.com"}
                    or not url.path.startswith("/open-apis/bot/v2/hook/")):
                raise ValueError("Expected a Feishu/Lark bot webhook")

    async def send(self, target: str, payload: dict) -> None:
        title = f"{payload['priority']} · {payload['title']}"
        if target == "telegram" and self.token and self.chat:
            body = f"{title}\n{summarize(payload)}"
            reply = await self.client.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat, "text": body[:3900], "link_preview_options": {"is_disabled": True}},
            )
            reply.raise_for_status()
            if reply.json().get("ok") is not True:
                raise RuntimeError("Telegram rejected the alert")
        if target == "feishu" and self.feishu:
            body = {
                "msg_type": "interactive",
                "card": {
                    "header": {"title": {"tag": "plain_text", "content": title[:140]}},
                    "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": summarize(payload)[:3500]}}],
                },
            }
            if self.signing_key:
                timestamp = str(int(time.time()))
                key = f"{timestamp}\n{self.signing_key}".encode()
                body["timestamp"] = timestamp
                body["sign"] = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
            reply = await self.client.post(self.feishu, json=body)
            reply.raise_for_status()
            if reply.json().get("code", reply.json().get("StatusCode")) != 0:
                raise RuntimeError("Feishu rejected the alert")
