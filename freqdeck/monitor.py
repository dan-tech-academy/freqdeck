import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .bot import BotAPI
from .settings import Settings
from .storage import read_json, write_json
from .telegram import TelegramError, send_message


async def enforce_daily_cap(client, settings, base_url, api_password, state, today, bot_state):
    if bot_state not in {"running", "paused"}:
        return
    auth = ("freqdeck", api_password)
    try:
        response = await client.get(f"{base_url}/daily", params={"timescale": 1}, auth=auth)
        response.raise_for_status()
        for row in response.json()["data"]:
            if row["date"] == today:
                loss = -Decimal(str(row["rel_profit"])) * 100
                break
        else:
            return
        if not loss.is_finite() or loss < settings.daily_loss_cap:
            return
        if bot_state == "running":
            await BotAPI(client, api_password, base_url).command("stopbuy")
        notices = state.setdefault("loss_notices", {})
        if settings.telegram_token and notices.get(settings.profile_id) != today:
            await send_message(
                client,
                settings.telegram_token,
                settings.telegram_chat_id,
                f"FreqDeck: today's realized loss reached {loss:.2f}% UTC "
                f"(cap {settings.daily_loss_cap}%). New entries are paused.",
            )
            state["loss_notices"] = {key: day for key, day in notices.items() if day == today} | {
                settings.profile_id: today
            }
    except (TelegramError, httpx.HTTPError, ValueError, InvalidOperation, KeyError, TypeError):
        return


async def check_bot(client, settings: Settings, base_url: str, api_password: str, path: Path):
    state = read_json(path, {})
    if state.get("revision") != settings.revision:
        state = {"revision": settings.revision} | {
            key: state[key] for key in ("summary", "loss_notices") if key in state
        }
    auth = ("freqdeck", api_password)
    try:
        response = await client.get(f"{base_url}/show_config", auth=auth)
        response.raise_for_status()
        config = response.json()
        reachable = config.get("bot_name") == settings.bot_name
    except (httpx.HTTPError, ValueError, AttributeError):
        config = {}
        reachable = False

    try:
        if not reachable:
            state["misses"] = state.get("misses", 0) + 1
            if settings.telegram_token and state["misses"] >= 4 and not state.get("alerted"):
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
        today = datetime.now(UTC).date()
        if settings.daily_loss_cap:
            await enforce_daily_cap(
                client,
                settings,
                base_url,
                api_password,
                state,
                today.isoformat(),
                config.get("state"),
            )
        if not settings.telegram_token:
            return
        yesterday = (today - timedelta(days=1)).isoformat()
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
    except (TelegramError, httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    finally:
        write_json(path, state)


async def monitor(
    client, get_settings, base_url: str, api_password: str, path: Path, settings_lock
):
    while True:
        async with settings_lock:
            settings = get_settings()
            if settings.revision and (settings.telegram_token or settings.daily_loss_cap):
                await check_bot(client, settings, base_url, api_password, path)
        await asyncio.sleep(30)
