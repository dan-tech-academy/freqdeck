# ruff: noqa: S101
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from dashboard_spec import csrf, login, make_app
from fastapi.testclient import TestClient

from freqdeck.bot import BACKTEST_API, TRADE_API
from freqdeck.monitor import check_bot
from freqdeck.settings import Settings
from freqdeck.storage import read_json


HX = {"HX-Request": "true"}
JOB_IDS = [str(UUID(int=1)), str(UUID(int=2))]


def mock_http(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.parametrize("close_open,fail_exit", [(False, False), (True, False), (True, True)])
def test_emergency_stop(tmp_path, monkeypatch, close_open, fail_exit):
    calls = []

    def handler(request):
        url = str(request.url)
        command = request.url.path.split("/")[-1]
        if url.startswith(TRADE_API) and command == "show_config":
            return httpx.Response(200, json={"state": "running"})
        if command == "forceexit":
            assert json.loads(request.content) == {"tradeid": "all", "ordertype": "market"}
        calls.append(command)
        if command == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {}})
        if command == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {}})
        return httpx.Response(502 if command == "forceexit" and fail_exit else 200)

    mock_http(monkeypatch, handler)
    app = make_app(tmp_path, configured=True)
    with TestClient(app, follow_redirects=False) as client:
        assert client.post("/setup/bot/kill", headers=HX).headers["HX-Redirect"] == "/setup/login"
        login(client)
        page = client.get("/setup/dashboard")
        assert "Emergency Stop" in page.text
        assert "Also close open trades" in page.text
        assert 'hx-confirm="Stop the bot?' in page.text
        token = csrf(page)
        assert client.post("/setup/bot/kill", data={"csrf": "bad"}, headers=HX).status_code == 403
        assert not calls
        data = {"csrf": token}
        settings = {"telegram_token": "123:" + "a" * 35, "telegram_chat_id": "789"}
        assert client.post("/setup/telegram", data=data | settings).status_code == 303
        calls.clear()
        if close_open:
            data["close_open"] = "on"
        result = client.post("/setup/bot/kill", data=data, headers=HX)
        assert result.status_code == 200
        assert 'id="bot-controls"' in result.text
        assert (
            "Emergency stop incomplete" in result.text
            if fail_exit
            else "Emergency stop sent." in result.text
        )
        assert ("Exit orders requested." in result.text) == (close_open and not fail_exit)
    assert calls == ["stopbuy", *(["forceexit"] if close_open else []), "stop", "sendMessage"]


def test_native_protections_and_disabled_limits():
    kwargs = {"api_password": "", "api_jwt": "", "ws_token": ""}
    settings = Settings(max_drawdown=Decimal("13.5"))
    configs = [settings.config(**kwargs), settings.config(**kwargs, backtest=True)]
    assert configs[0]["freqdeck_protections"] == configs[1]["freqdeck_protections"]
    assert "protections" not in configs[0]
    protections = {p["method"]: p for p in configs[0]["freqdeck_protections"]}
    assert protections["MaxDrawdown"]["max_allowed_drawdown"] == 0.135
    assert protections["CooldownPeriod"]["stop_duration"] == 30
    assert protections["StoplossGuard"]["trade_limit"] == 3
    disabled = Settings(cooldown_minutes=0, stoploss_guard_limit=0, daily_loss_cap=0)
    assert [p["method"] for p in disabled.config(**kwargs)["freqdeck_protections"]] == [
        "MaxDrawdown"
    ]


@pytest.mark.parametrize("telegram", [False, True])
def test_daily_realized_loss_cap(tmp_path, telegram):
    settings = Settings(
        revision="saved",
        telegram_token=("123:" + "a" * 35) if telegram else "",
        telegram_chat_id="789" if telegram else "",
    )
    now = datetime.now(UTC).date()
    state = "running"
    ratio = -0.049
    stopped = 0
    texts = []
    path = tmp_path / "monitor.json"

    def handler(request):
        nonlocal state, stopped
        endpoint = request.url.path.split("/")[-1]
        if endpoint == "show_config":
            return httpx.Response(200, json={"bot_name": settings.bot_name, "state": state})
        if endpoint == "daily":
            rows = (
                []
                if request.url.params["timescale"] == "2"
                else [{"date": str(now), "rel_profit": ratio}]
            )
            return httpx.Response(200, json={"data": rows})
        if endpoint == "stopbuy":
            stopped += 1
            state = "paused"
            return httpx.Response(200)
        texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def simulate():
        nonlocal ratio, state
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

            async def poll(active):
                await check_bot(client, active, TRADE_API, "web", path)

            await poll(settings)
            assert not stopped
            ratio = -0.055
            await poll(settings)
            assert stopped == 1
            await poll(settings)
            assert stopped == 1
            state = "stopped"
            await poll(settings)
            assert stopped == 1
            state = "running"
            await poll(settings)
            assert stopped == 2

    asyncio.run(simulate())
    if telegram:
        assert len(texts) == 1
        assert "5.50%" in texts[0]
        assert read_json(path)["loss_notices"] == {"default": str(now)}
    else:
        assert not texts


@pytest.mark.parametrize(
    "profit,trades,verdict", [(-17.5, 8, "Drawdown exceeded"), (0, 0, "No trades completed.")]
)
def test_backtest_run_poll_and_result(tmp_path, monkeypatch, profit, trades, verdict):
    posts = []
    polls = 0
    settings = Settings(revision="saved")
    end = datetime.now(UTC).date()
    start = end - timedelta(days=7)

    def handler(request):
        nonlocal polls
        url = str(request.url)
        assert request.headers["authorization"].startswith("Basic ")
        if url == f"{BACKTEST_API}/show_config":
            return httpx.Response(200, json={"bot_name": settings.backtest_name})
        assert url == f"{BACKTEST_API}/backtest"
        if request.method == "POST":
            posts.append(json.loads(request.content))
            return httpx.Response(200, json={"running": True})
        polls += 1
        if polls == 1:
            return httpx.Response(200, json={"status": "running", "running": True})
        stats = {
            "pairlist": ["BTC/USDT", "ETH/USDT"],
            "profit_total_abs": profit,
            "profit_total": profit / 1000,
            "max_drawdown_account": 0.12 if trades else 0,
            "total_trades": trades,
            "winrate": 0.25 if trades else 0,
            "backtest_start_ts": datetime.combine(start, datetime.min.time(), UTC).timestamp()
            * 1000,
            "backtest_end_ts": datetime.combine(end, datetime.min.time(), UTC).timestamp() * 1000,
        }
        return httpx.Response(
            200,
            json={
                "status": "ended",
                "running": False,
                "backtest_result": {"strategy": {"EmaCross": stats}},
            },
        )

    mock_http(monkeypatch, handler)
    with TestClient(make_app(tmp_path, configured=True), follow_redirects=False) as client:
        assert client.get("/setup/backtest").headers["location"] == "/setup/login"
        login(client)
        page = client.get("/setup/backtest")
        assert "Open FreqUI Backtest" in page.text
        assert "BTC/USDT, ETH/USDT" in page.text
        data = {
            "csrf": csrf(page),
            "revision": settings.revision,
            "profile_id": settings.profile_id,
            "days": "7",
        }
        assert (
            client.post("/setup/backtest/run", data=data | {"csrf": ""}, headers=HX).status_code
            == 403
        )
        assert (
            "Choose a 7, 30, or 90 day window"
            in client.post("/setup/backtest/run", data=data | {"days": "3"}, headers=HX).text
        )
        assert not posts
        assert (
            'hx-trigger="every 2s"'
            in client.post("/setup/backtest/run", data=data, headers=HX).text
        )
        assert 'hx-trigger="every 2s"' in client.get("/setup/backtest/status", headers=HX).text
        result = client.get("/setup/backtest/status", headers=HX).text
        assert 'hx-trigger="every 2s"' not in result
        assert f"{profit:+.2f} USDT" in result
        assert "Win Rate" in result and "Total Trades" in result and "Max Drawdown" in result
        assert "Pre-Live Verdict" in result and verdict in result
    assert posts == [
        {
            "strategy": "EmaCross",
            "timeframe": "15m",
            "timerange": f"{start:%Y%m%d}-{end:%Y%m%d}",
            "stake_amount": "50",
            "max_open_trades": 3,
            "enable_protections": True,
            "backtest_cache": "none",
        }
    ]


def test_backtest_missing_candles_download_and_retry(tmp_path, monkeypatch):
    settings = Settings(revision="saved")
    downloads = []
    runs = []

    def handler(request):
        endpoint = request.url.path.split("/")[-1]
        if endpoint == "show_config":
            return httpx.Response(200, json={"bot_name": settings.backtest_name})
        if endpoint == "download_data":
            payload = json.loads(request.content)
            assert payload["pairs"] == ["BTC/USDT", "ETH/USDT"]
            assert payload["timeframes"] == ["15m"]
            downloads.append(payload["prepend_data"])
            return httpx.Response(200, json={"job_id": JOB_IDS[len(downloads) - 1]})
        if endpoint in JOB_IDS:
            return httpx.Response(200, json={"status": "success", "running": False})
        assert endpoint == "backtest"
        if request.method == "DELETE":
            return httpx.Response(200, json={"status": "reset"})
        if request.method == "POST":
            runs.append(json.loads(request.content))
            return httpx.Response(200, json={"running": True})
        return httpx.Response(
            200,
            json={
                "status": "error",
                "status_msg": "Backtest failed with No data found. Terminating.",
                "running": False,
            },
        )

    mock_http(monkeypatch, handler)
    with TestClient(make_app(tmp_path, configured=True), follow_redirects=False) as client:
        login(client)
        page = client.get("/setup/backtest")
        data = {
            "csrf": csrf(page),
            "revision": settings.revision,
            "profile_id": settings.profile_id,
            "days": "30",
        }
        client.post("/setup/backtest/run", data=data, headers=HX)
        failed = client.get("/setup/backtest/status", headers=HX).text
        assert "Not enough historical candles" in failed
        assert "Download candles and retry" in failed
        assert 'hx-trigger="every 2s"' not in failed
        assert (
            "Downloading historical candles"
            in client.post("/setup/backtest/download", data=data, headers=HX).text
        )
        assert (
            "Downloading historical candles"
            in client.get("/setup/backtest/status", headers=HX).text
        )
        assert "Running backtest" in client.get("/setup/backtest/status", headers=HX).text
    assert downloads == [True, False]
    assert len(runs) == 2 and runs[0] == runs[1]
