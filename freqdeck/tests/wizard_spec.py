# ruff: noqa: S101, S105, S106
import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import ccxt
import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from freqdeck.app import create_app
from freqdeck.settings import Settings
from freqdeck.storage import read_config


@pytest.fixture
def browser(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ccxt.okx,
        "load_markets",
        lambda self: {"BTC/USDT": {"spot": True}, "ETH/USDT": {"spot": True}},
    )
    key = Fernet.generate_key().decode()
    backtest_dir = tmp_path / "backtest"
    backtest_dir.mkdir()
    app = create_app(
        data_dir=tmp_path,
        encryption_key=key,
        backtest_dir=backtest_dir,
        backtest_key=key,
        session_key="unit-test",
        admin_password="test-admin",
        api_password="test-web",
        backtest_url="http://testserver:8082",
        tls=False,
        monitor_enabled=False,
        proxy_host="127.0.0.1",
    )
    with TestClient(app, follow_redirects=False) as client:
        yield client, tmp_path / "settings.enc", key


def csrf(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def login(client):
    token = csrf(client.get("/setup/login"))
    assert (
        client.post("/setup/login", data={"csrf": token, "password": "test-admin"}).status_code
        == 303
    )
    return csrf(client.get("/setup/trading"))


def trading_fields(token, **overrides):
    return {
        "csrf": token,
        "exchange": "okx",
        "pairs": "btc/usdt, ETH/USDT, BTC/USDT",
        "strategy": "EmaCross",
        "stake": "50.00",
        "max_open_trades": "2",
        "max_drawdown": "13",
        "mode": "dry",
    } | overrides


def test_admin_session_and_csrf(browser):
    client, _, _ = browser
    assert client.get("/setup/trading").headers["location"] == "/setup/login"
    assert client.post("/setup/login", data={"password": "test-admin"}).status_code == 403
    token = csrf(client.get("/setup/login"))
    assert (
        client.post("/setup/login", data={"csrf": token, "password": "incorrect"}).status_code
        == 401
    )
    logged_in_token = login(client)
    assert logged_in_token != token
    assert client.post("/setup/trading", data=trading_fields(token)).status_code == 403
    assert client.post("/setup/logout", data={"csrf": logged_in_token}).status_code == 303
    assert client.get("/setup/trading").status_code == 303


def test_login_throttle_only_trusts_forwarded_addresses_from_proxy(browser):
    client, _, _ = browser
    values = {"csrf": csrf(client.get("/setup/login")), "password": "wrong"}
    for index in range(5):
        headers = {"x-forwarded-for": f"198.51.100.{index + 1}"}
        assert client.post("/setup/login", data=values, headers=headers).status_code == 401
    assert client.post("/setup/login", data=values, headers=headers).status_code == 429

    with TestClient(client.app, follow_redirects=False, client=("127.0.0.1", 34567)) as proxy:
        one = {"x-forwarded-for": "203.0.113.20"}
        two = {"x-forwarded-for": "203.0.113.21"}
        values["csrf"] = csrf(proxy.get("/setup/login"))
        for _ in range(5):
            assert proxy.post("/setup/login", data=values, headers=one).status_code == 401
        assert proxy.post("/setup/login", data=values, headers=one).status_code == 429
        values["password"] = "test-admin"
        assert proxy.post("/setup/login", data=values, headers=two).status_code == 303


def test_dry_default_encryption_and_sanitized_backtest(browser):
    client, file, key = browser
    token = login(client)
    assert 'type="radio" name="mode" value="dry" checked' in client.get("/setup/trading").text
    values = trading_fields(
        token, api_key="some-key", api_secret="some-secret", passphrase="some-passphrase"
    )
    assert (
        client.post("/setup/trading", data=values).headers["location"] == "/setup/telegram?saved=1"
    )
    settings = Settings.model_validate(read_config(file, key))
    assert settings.dry_run and settings.pairs == "BTC/USDT, ETH/USDT"
    assert settings.api_secret == "some-secret"
    assert b"some-secret" not in file.read_bytes()
    assert "some-secret" not in client.get("/setup/trading").text
    config_secrets = {"api_password": "web", "api_jwt": "jwt", "ws_token": "ws"}
    config = settings.config(**config_secrets)
    assert config["initial_state"] == "stopped"
    assert config["freqdeck_max_drawdown"] == 0.13
    assert config["exchange"]["key"] == config["exchange"]["secret"] == ""
    backtest = settings.config(**config_secrets, backtest=True)
    assert backtest["dry_run"] and "telegram" not in backtest and "db_url" not in backtest


def test_exchange_pair_validation_and_outage(browser, monkeypatch):
    client, file, _ = browser
    values = trading_fields(login(client), pairs="BTC/USDT, UNKNOWN/USDT")
    response = client.post("/setup/trading", data=values)
    assert response.status_code == 422
    assert "Unavailable spot pairs on OKX: UNKNOWN/USDT" in response.text
    assert not file.exists()

    def unreachable(self):
        raise ccxt.NetworkError("offline")

    monkeypatch.setattr(ccxt.okx, "load_markets", unreachable)
    response = client.post("/setup/trading", data=values)
    assert response.status_code == 303
    assert file.exists()
    assert "saved without verification" in client.get(response.headers["location"]).text


def test_live_requires_confirmation_and_exchange_credentials(browser):
    client, file, key = browser
    token = login(client)
    live = trading_fields(token, mode="live", api_key="live-key", api_secret="live-secret")
    response = client.post("/setup/trading", data=live)
    assert response.status_code == 422
    assert 'type="radio" name="mode" value="live" checked' in response.text
    assert not file.exists()
    assert client.post("/setup/trading", data=live | {"confirmation": "LIVE"}).status_code == 422
    assert (
        client.post(
            "/setup/trading",
            data=live | {"confirmation": "LIVE", "passphrase": "live-passphrase"},
        ).status_code
        == 303
    )
    settings = Settings.model_validate(read_config(file, key))
    assert not settings.dry_run
    web = {"api_password": "web", "api_jwt": "jwt", "ws_token": "ws"}
    config = settings.config(**web)
    assert config["exchange"]["password"] == "live-passphrase"
    assert config["db_url"].endswith("/okx.live.sqlite")
    assert settings.config(**web, backtest=True)["exchange"]["password"] == ""
    backtest_settings = read_config(file.parent / "backtest" / "settings.enc", key)
    assert backtest_settings["dry_run"] and not backtest_settings["api_secret"]
    assert (
        client.post(
            "/setup/trading",
            data=trading_fields(token, mode="live", exchange="binance", confirmation="LIVE"),
        ).status_code
        == 422
    )


def test_wizard_allows_self_hosted_roboto(browser):
    client, _, _ = browser
    login_page = client.get("/setup/login")
    assert "font-src 'self'" in login_page.headers["content-security-policy"]
    font = client.get("/setup/static/fonts/roboto-latin-400-normal.woff2")
    assert font.status_code == 200
    assert font.content.startswith(b"wOF2")


def test_telegram_progress_depends_on_saved_trading_settings(browser):
    client, _, _ = browser
    token = login(client)
    trading, telegram = (
        r'<li aria-label="Trading(?:, complete)?"([^>]*)>1</li>',
        r'<li aria-label="Telegram"([^>]*)>2</li>',
    )
    before = client.get("/setup/telegram").text
    assert 'aria-current="step"' in re.search(trading, before)[1]
    assert 'class="completed"' not in re.search(trading, before)[1]
    assert 'aria-current="step"' not in re.search(telegram, before)[1]

    assert client.post("/setup/trading", data=trading_fields(token)).status_code == 303
    after = client.get("/setup/telegram").text
    assert 'class="completed"' in re.search(trading, after)[1]
    assert 'aria-current="step"' in re.search(telegram, after)[1]


def test_telegram_detect_test_save_and_disable(browser):
    client, file, key = browser
    csrf_token = login(client)
    assert client.post("/setup/trading", data=trading_fields(csrf_token)).status_code == 303
    backtest_file = file.parent / "backtest" / "settings.enc"
    backtest_before = backtest_file.read_bytes()
    telegram_token = "123456:" + "a" * 35
    calls = []

    def telegram_api(request):
        assert request.url.host == "api.telegram.org"
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        payload = (
            [
                {"message": {"chat": {"id": 789, "type": "private", "first_name": "<Alice>"}}},
                {"message": {"chat": {"id": 789, "type": "private", "first_name": "<Alice>"}}},
            ]
            if method == "getUpdates"
            else {"message_id": 1}
        )
        return httpx.Response(200, json={"ok": True, "result": payload})

    with client.portal.wrap_async_context_manager(
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_api))
    ) as mock:
        client.app.state.http = mock
        data = {"csrf": csrf_token, "telegram_token": telegram_token, "telegram_chat_id": "789"}
        response = client.post("/setup/telegram/detect", data=data)
        assert response.status_code == 200 and response.text.count("<code>789</code>") == 1
        assert "&lt;Alice&gt;" in response.text
        assert "Test message sent" in client.post("/setup/telegram/test", data=data).text
        assert calls == ["getUpdates", "sendMessage"]

        revision = read_config(file, key)["revision"]
        assert client.post("/setup/telegram", data=data).headers["location"] == "/setup/ready"
        assert calls[-2:] == ["getMe", "sendMessage"]
    settings = Settings.model_validate(read_config(file, key))
    assert settings.revision != revision
    assert telegram_token not in client.get("/setup/telegram").text
    config = settings.config(api_password="web", api_jwt="jwt", ws_token="ws")
    assert config["telegram"]["authorized_users"] == ["789"]
    assert (
        client.post("/setup/telegram", data={"csrf": csrf_token, "action": "disable"}).status_code
        == 303
    )
    assert read_config(file, key)["telegram_token"] == ""
    assert backtest_file.read_bytes() == backtest_before
    assert (
        client.post("/setup/trading", data=trading_fields(csrf_token, stake="100")).status_code
        == 303
    )
    assert read_config(backtest_file, key)["stake"] == "100"


@pytest.mark.parametrize("failed_method", ["getMe", "sendMessage"])
def test_telegram_save_rejects_invalid_connection(browser, failed_method):
    client, file, _ = browser
    token = login(client)
    assert client.post("/setup/trading", data=trading_fields(token)).status_code == 303
    before = file.read_bytes()
    calls = []

    def telegram_api(request):
        method = request.url.path.rsplit("/", 1)[1]
        calls.append(method)
        if method == failed_method:
            return httpx.Response(400, json={"ok": False})
        return httpx.Response(200, json={"ok": True, "result": {}})

    with client.portal.wrap_async_context_manager(
        httpx.AsyncClient(transport=httpx.MockTransport(telegram_api))
    ) as mock:
        client.app.state.http = mock
        telegram_token = "123456:" + "a" * 35
        data = {"csrf": token, "telegram_token": telegram_token, "telegram_chat_id": "789"}
        response = client.post("/setup/telegram", data=data)

    assert response.status_code == 422
    assert "Telegram rejected the request" in response.text
    assert telegram_token not in response.text
    assert calls == (["getMe"] if failed_method == "getMe" else ["getMe", "sendMessage"])
    assert file.read_bytes() == before


@pytest.mark.parametrize("slow_section", ["trading", "telegram"])
def test_overlapping_wizard_saves_preserve_both_sections(browser, monkeypatch, slow_section):
    client, file, key = browser
    csrf_token = login(client)
    assert client.post("/setup/trading", data=trading_fields(csrf_token)).status_code == 303
    verification_started = Event()
    resume_verification = Event()

    def pause_verification():
        verification_started.set()
        assert resume_verification.wait(timeout=5)

    load_markets = ccxt.okx.load_markets

    def exchange_markets(exchange):
        if slow_section == "trading":
            pause_verification()
        return load_markets(exchange)

    async def telegram_api(request):
        if slow_section == "telegram" and request.url.path.endswith("/getMe"):
            await asyncio.to_thread(pause_verification)
        return httpx.Response(200, json={"ok": True, "result": {}})

    monkeypatch.setattr(ccxt.okx, "load_markets", exchange_markets)
    telegram_token = "123456:" + "a" * 35
    data = {
        "trading": trading_fields(csrf_token, stake="100"),
        "telegram": {
            "csrf": csrf_token,
            "telegram_token": telegram_token,
            "telegram_chat_id": "789",
        },
    }
    fast_section = "telegram" if slow_section == "trading" else "trading"
    with (
        client.portal.wrap_async_context_manager(
            httpx.AsyncClient(transport=httpx.MockTransport(telegram_api))
        ) as mock,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        client.app.state.http = mock
        pending = worker.submit(client.post, f"/setup/{slow_section}", data=data[slow_section])
        try:
            assert verification_started.wait(timeout=5)
            assert client.post(f"/setup/{fast_section}", data=data[fast_section]).status_code == 303
        finally:
            resume_verification.set()
        assert pending.result(timeout=5).status_code == 303

    settings = read_config(file, key)
    assert settings["stake"] == "100"
    assert settings["telegram_token"] == telegram_token
    assert settings["telegram_chat_id"] == "789"
    assert read_config(file.parent / "backtest" / "settings.enc", key)["stake"] == "100"
