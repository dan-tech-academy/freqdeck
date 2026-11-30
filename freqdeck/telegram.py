import re

import httpx


class TelegramError(Exception):
    pass


async def telegram_call(client: httpx.AsyncClient, token: str, method: str, payload: dict):
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,100}", token):
        raise TelegramError("Enter a valid BotFather token.")
    try:
        response = await client.post(f"https://api.telegram.org/bot{token}/{method}", json=payload)
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise TelegramError("Telegram is not reachable right now.") from None
    if response.status_code == 409:
        raise TelegramError(
            "Telegram is already being polled or has a webhook. "
            "Use a new token or enter the chat ID manually."
        )
    if not response.is_success or not result.get("ok"):
        raise TelegramError(
            "Telegram rejected the request. "
            "Check the token and chat ID, and send the bot a message first."
        )
    return result["result"]


async def detect_chats(client: httpx.AsyncClient, token: str) -> list[dict[str, str]]:
    updates = await telegram_call(
        client, token, "getUpdates", {"allowed_updates": ["message"], "limit": 100}
    )
    chats: dict[str, dict[str, str]] = {}
    for item in reversed(updates):
        chat = item.get("message", {}).get("chat", {})
        if chat.get("type") not in {"private", "group", "supergroup"}:
            continue
        chat_id = str(chat["id"])
        label = chat.get("title") or chat.get("username") or chat.get("first_name") or "Chat"
        chats.setdefault(chat_id, {"id": chat_id, "label": label})
    return list(chats.values())


async def send_message(client: httpx.AsyncClient, token: str, chat_id: str, text: str) -> None:
    if not re.fullmatch(r"-?[1-9]\d{0,18}", chat_id):
        raise TelegramError("Enter a valid numeric Telegram chat ID.")
    await telegram_call(client, token, "sendMessage", {"chat_id": chat_id, "text": text})
