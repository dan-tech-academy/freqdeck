import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from .settings import Settings
from .storage import read_json, write_json
from .telegram import TelegramError, send_message


async def check_bot(client, settings: Settings, base_url: str, api_password: str, path: Path):
    state = read_json(path, {})
    if state.get("revision") != settings.revision:
        state = {"revision": settings.revision} | (
            {"summary": state["summary"]} if "summary" in state else {}
        )
    auth = ("freqdeck", api_password)
    try:
        response = await client.get(f"{base_url}/show_config", auth=auth)
        response.raise_for_status()
        reachable = response.json().get("bot_name") == settings.bot_name
    except (httpx.HTTPError, ValueError):
        reachable = False

    try:
        if not reachable:
            state["misses"] = state.get("misses", 0) + 1
            if state["misses"] >= 4 and not state.get("alerted"):
                await send_message(
                    client,
                    settings.telegram_token,
                    settings.telegram_chat_id,
                    "FreqDeck: the Freqtrade API is unreachable. Check the VPS and container logs.",
                )
                state["alerted"] = True
            return

        state.pop("misses", None)
        state.pop("alerted", None)
        yesterday = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
        if state.get("summary") == yesterday:
            return
        response = await client.get(f"{base_url}/daily", params={"timescale": 2}, auth=auth)
        response.raise_for_status()
        pnl = next((row for row in response.json()["data"] if row["date"] == yesterday), None)
        if pnl is not None:
            mode = "dry-run" if settings.dry_run else "LIVE"
            await send_message(
                client,
                settings.telegram_token,
                settings.telegram_chat_id,
                f"FreqDeck {mode} for {yesterday} UTC: "
                f"{pnl['abs_profit']:+.4f} USDT realized across "
                f"{pnl['trade_count']} closed trades.",
            )
            state["summary"] = yesterday
    except (TelegramError, httpx.HTTPError, ValueError):
        pass
    finally:
        write_json(path, state)


async def monitor(client, get_settings, base_url: str, api_password: str, path: Path):
    while True:
        settings = get_settings()
        if settings.revision and settings.telegram_token:
            await check_bot(client, settings, base_url, api_password, path)
        await asyncio.sleep(30)
