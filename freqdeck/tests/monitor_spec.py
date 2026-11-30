# ruff: noqa: S101
import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx

from freqdeck.monitor import check_bot
from freqdeck.settings import Settings


def test_monitor_alerts_once_and_sends_daily_pnl_after_recovery(tmp_path):
    path = tmp_path / "monitor.json"
    settings = Settings(revision="test", telegram_token="123:" + "a" * 35, telegram_chat_id="789")
    yesterday = str(datetime.now(UTC).date() - timedelta(days=1))
    reachable = False
    texts = []

    def handler(request):
        if request.url.path.endswith("/show_config"):
            return (
                httpx.Response(200, json={"bot_name": settings.bot_name})
                if reachable
                else httpx.Response(502)
            )
        if request.url.path.endswith("/daily"):
            return httpx.Response(
                200, json={"data": [{"date": yesterday, "abs_profit": -2.5, "trade_count": 1}]}
            )
        texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def simulate():
        nonlocal reachable
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(5):
                await check_bot(client, settings, "http://trade/api/v1", "api", path)
            reachable = True
            for _ in range(2):
                await check_bot(client, settings, "http://trade/api/v1", "api", path)
            saved = settings.model_copy(update={"revision": "saved"})
            await check_bot(client, saved, "http://trade/api/v1", "api", path)

    asyncio.run(simulate())
    assert len(texts) == 2
    assert "unreachable" in texts[0]
    assert f"{yesterday} UTC: -2.5000 USDT realized" in texts[1]
