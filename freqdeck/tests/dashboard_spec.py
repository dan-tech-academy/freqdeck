# ruff: noqa: S101, S105
import base64
import re
import stat
import time
from threading import Event

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from freqdeck.app import SETUP_WINDOW, create_app
from freqdeck.bot import BACKTEST_API, TRADE_API
from freqdeck.proxy import ADMIN_LOAD
from freqdeck.secrets import BACKTEST_KEYS, MANAGER_KEYS, initialize_secrets, runtime_secrets
from freqdeck.settings import Settings
from freqdeck.storage import read_json, write_config


ADMIN_PASSWORD = "test-admin"
API_PASSWORD = "test-web"


def csrf(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def make_app(tmp_path, *, password=ADMIN_PASSWORD, dynamic=False, configured=False, **ports):
    key = Fernet.generate_key().decode()
    backtest = tmp_path / "backtest"
    backtest.mkdir(exist_ok=True)
    if configured:
        write_config(
            tmp_path / "settings.enc", key, Settings(revision="saved").model_dump(mode="json")
        )
    return create_app(
        data_dir=tmp_path,
        encryption_key=key,
        backtest_dir=backtest,
        backtest_key=key,
        session_key="test-session-key",
        admin_password=password,
        api_password=API_PASSWORD,
        backtest_url="",
        tls=False,
        monitor_enabled=False,
        dynamic_proxy=dynamic,
        **ports,
    )


def login(client):
    token = csrf(client.get("/setup/login"))
    return client.post("/setup/login", data={"csrf": token, "password": ADMIN_PASSWORD})


def test_secrets_generate_once_and_isolate_backtest(tmp_path):
    backtest = tmp_path / "backtest"
    backtest.mkdir()
    assert runtime_secrets(tmp_path, {}) is None
    secrets = initialize_secrets(tmp_path, backtest, {})
    assert set(secrets) == set(MANAGER_KEYS)
    assert len(set(secrets.values())) == len(MANAGER_KEYS)
    for key in ("DECK_ENCRYPTION_KEY", "BT_ENCRYPTION_KEY"):
        Fernet(secrets[key])
    main_path, backtest_path = tmp_path / "secrets.json", backtest / "secrets.json"
    assert read_json(main_path) == secrets
    assert read_json(backtest_path) == {
        key: secrets[source] for key, source in BACKTEST_KEYS.items()
    }
    for path in (main_path, backtest_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert initialize_secrets(tmp_path, backtest, {}) == secrets
    assert runtime_secrets(backtest, {}) == read_json(backtest_path)


def test_secrets_environment_overrides_disk_and_supports_legacy_runtime(tmp_path):
    backtest = tmp_path / "backtest"
    backtest.mkdir()
    legacy = {
        "DECK_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "FT_API_PASSWORD": API_PASSWORD,
        "FT_API_JWT": "test-jwt",
        "FT_WS_TOKEN": "test-ws",
    }
    assert runtime_secrets(tmp_path, legacy) == legacy
    assert runtime_secrets(tmp_path, {"FT_API_PASSWORD": API_PASSWORD}) is None
    env = legacy | {"BT_API_JWT": "test-backtest-jwt", "DECK_SESSION_KEY": "test-session"}
    first = initialize_secrets(tmp_path, backtest, env)
    assert first == first | env
    assert runtime_secrets(tmp_path, {"FT_API_PASSWORD": ""}) == legacy
    assert runtime_secrets(tmp_path, {"FT_API_PASSWORD": "override"}) == (
        legacy | {"FT_API_PASSWORD": "override"}
    )
    changed = initialize_secrets(tmp_path, backtest, {"BT_API_JWT": "new-backtest-jwt"})
    assert changed == first | {"BT_API_JWT": "new-backtest-jwt"}
    assert runtime_secrets(backtest, {})["FT_API_JWT"] == "new-backtest-jwt"


def test_admin_setup_validation_signed_in_and_persisted(tmp_path):
    app = make_app(tmp_path, password=None)
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/setup/").headers["location"] == "/setup/init"
        assert client.get("/setup/login").headers["location"] == "/setup/init"
        assert client.post("/setup/login").headers["location"] == "/setup/init"
        token = csrf(client.get("/setup/init"))
        values = {"password": ADMIN_PASSWORD, "confirmation": ADMIN_PASSWORD}
        assert client.post("/setup/init", data=values).status_code == 403
        assert (
            client.post(
                "/setup/init", data=values | {"csrf": token, "password": "short"}
            ).status_code
            == 422
        )
        mismatch = client.post("/setup/init", data=values | {"csrf": token, "confirmation": ""})
        assert mismatch.status_code == 422
        assert "Passwords do not match" in mismatch.text
        assert not (tmp_path / "admin.json").exists()
        assert (
            client.post("/setup/init", data=values | {"csrf": token}).headers["location"]
            == "/setup/trading"
        )
        assert csrf(client.get("/setup/trading")) != token
        assert client.post("/setup/init").headers["location"] == "/setup/login"
    path = tmp_path / "admin.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ADMIN_PASSWORD not in path.read_text()
    record = read_json(path)
    assert len(bytes.fromhex(record["salt"])) == 16
    assert len(bytes.fromhex(record["hash"])) == 64
    with TestClient(make_app(tmp_path, password=None), follow_redirects=False) as client:
        token = csrf(client.get("/setup/login"))
        assert (
            client.post("/setup/login", data={"csrf": token, "password": "wrong"}).status_code
            == 401
        )
        assert login(client).headers["location"] == "/setup/trading"
        assert read_json(path) == record


def test_admin_setup_expires_at_15_minutes_and_restart_reopens(tmp_path):
    app = make_app(tmp_path, password=None)
    start = time.monotonic()
    with TestClient(app, follow_redirects=False) as client:
        assert start + SETUP_WINDOW <= app.state.setup_deadline <= time.monotonic() + SETUP_WINDOW
        assert SETUP_WINDOW == 900
        token = csrf(client.get("/setup/init"))
        app.state.setup_deadline = time.monotonic()
        expired = client.get("/setup/init")
        assert expired.status_code == 403
        assert "Restart the manager container" in expired.text
        assert (
            client.post(
                "/setup/init",
                data={"csrf": token, "password": ADMIN_PASSWORD, "confirmation": ADMIN_PASSWORD},
            ).status_code
            == 403
        )
        assert not (tmp_path / "admin.json").exists()
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/setup/init").status_code == 200


def test_environment_admin_skips_initialization(tmp_path):
    with TestClient(make_app(tmp_path), follow_redirects=False) as client:
        assert client.get("/setup/").headers["location"] == "/setup/login"
        assert client.get("/setup/init").headers["location"] == "/setup/login"
        assert login(client).status_code == 303
        assert not (tmp_path / "admin.json").exists()


@pytest.fixture
def upstream(monkeypatch):
    calls = []
    settings = {"bot_state": "stopped", "fail": "", "loads": Event()}

    def respond(request):
        url = str(request.url)
        calls.append((request.method, url, request.headers, request.content))
        if url == ADMIN_LOAD:
            settings["loads"].set()
            return httpx.Response(500 if settings["fail"] == "proxy" else 200)
        path = request.url.path.rsplit("/", 1)[-1]
        if path == settings["fail"]:
            return httpx.Response(503)
        if url == f"{TRADE_API}/show_config":
            return httpx.Response(200, json={"state": settings["bot_state"]})
        if url == f"{TRADE_API}/start":
            settings["bot_state"] = "running"
            return httpx.Response(200)
        if url == f"{TRADE_API}/stop":
            settings["bot_state"] = "stopped"
            return httpx.Response(200)
        if url in {f"{TRADE_API}/token/login", f"{BACKTEST_API}/token/login"}:
            return httpx.Response(200, json={"access_token": "access", "refresh_token": "refresh"})
        raise AssertionError(f"Unexpected upstream: {url}")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    return calls, settings


def test_dashboard_bot_controls_auth_csrf_commands_and_unavailable(tmp_path, upstream):
    calls, settings = upstream
    app = make_app(tmp_path, configured=True)
    with TestClient(app, follow_redirects=False) as client:
        assert client.post("/setup/bot/start").headers["location"] == "/setup/login"
        assert not calls
        assert login(client).headers["location"] == "/setup/dashboard"
        page = client.get("/setup/dashboard")
        assert "Start bot" in page.text
        assert "Configuration summary" in page.text
        assert client.get("/setup/ready").status_code == 200
        token = csrf(page)
        assert client.post("/setup/bot/start", data={"csrf": "wrong"}).status_code == 403
        assert all(url.endswith("/show_config") for _, url, _, _ in calls)
        for command, button in [("start", "Stop bot"), ("stop", "Start bot")]:
            response = client.post(
                f"/setup/bot/{command}", data={"csrf": token}, headers={"HX-Request": "true"}
            )
            assert response.status_code == 200
            assert button in response.text and "<html" not in response.text
            _, url, headers, _ = calls[-2]
            assert url == f"{TRADE_API}/{command}"
            assert (
                headers["authorization"]
                == "Basic " + base64.b64encode(f"freqdeck:{API_PASSWORD}".encode()).decode()
            )
        settings["fail"] = "start"
        assert (
            "Could not start"
            in client.post(
                "/setup/bot/start", data={"csrf": token}, headers={"HX-Request": "true"}
            ).text
        )
        settings["fail"] = "show_config"
        assert "Starting or unreachable" in client.get("/setup/bot/status").text


def test_dashboard_without_configuration_does_not_call_bot(tmp_path, upstream):
    with TestClient(make_app(tmp_path), follow_redirects=False) as client:
        login(client)
        page = client.get("/setup/dashboard")
        assert "Not configured" in page.text
        assert "Start bot" not in page.text
        assert client.post("/setup/bot/start", data={"csrf": csrf(page)}).status_code == 503
        assert upstream[0] == []


def test_dashboard_backtest_link_uses_published_http_port(tmp_path):
    app = make_app(tmp_path, backtest_port=9082)
    for origin, expected in (
        ("http://testserver:9080", "http://testserver:9082"),
        ("https://testserver", "https://testserver:8443"),
    ):
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            login(client)
            page = client.get("/setup/dashboard")
            assert f'href="{expected}/setup/frequi/backtest"' in page.text


def test_clearing_domain_from_https_redirects_to_published_http_port(tmp_path, upstream):
    app = make_app(tmp_path, dynamic=True, deck_port=9080)
    _, settings = upstream
    with TestClient(app, base_url="https://bot.example.org", follow_redirects=False) as client:
        assert settings["loads"].wait(1)
        login(client)
        token = csrf(client.get("/setup/dashboard"))
        client.post("/setup/domain", data={"csrf": token, "domain": "bot.example.org"})
        response = client.post("/setup/domain", data={"csrf": token, "domain": ""})
        assert response.status_code == 303
        assert response.headers["location"] == "http://bot.example.org:9080/setup/dashboard"


def test_domain_validation_persists_loads_clears_and_keeps_last_good(tmp_path, upstream):
    calls, settings = upstream
    domain_path = tmp_path / "domain.json"
    app = make_app(tmp_path, dynamic=True)
    with TestClient(app, follow_redirects=False) as client:
        assert settings["loads"].wait(1)
        assert client.post("/setup/domain").headers["location"] == "/setup/login"
        login(client)
        token = csrf(client.get("/setup/dashboard"))
        assert client.post("/setup/domain", data={"domain": "bot.example.org"}).status_code == 403
        assert (
            client.post(
                "/setup/domain", data={"csrf": token, "domain": "https://bot.example.org:44/"}
            ).status_code
            == 422
        )
        assert len(calls) == 1 and not domain_path.exists()

        assert (
            client.post(
                "/setup/domain", data={"csrf": token, "domain": " Bot.Example.ORG "}
            ).status_code
            == 303
        )
        assert read_json(domain_path) == {"domain": "bot.example.org"}
        method, url, headers, content = calls[-1]
        assert (method, url, headers["content-type"]) == ("POST", ADMIN_LOAD, "text/caddyfile")
        assert b"bot.example.org {" in content and b"bot.example.org:8443 {" in content
        assert b"admin 0.0.0.0:2019" in content
        assert b":8080 {\n    redir https://bot.example.org{uri} 307\n}" in content
        assert b":8082 {\n    redir https://bot.example.org:8443{uri} 307\n}" in content

        settings["fail"] = "proxy"
        assert (
            client.post(
                "/setup/domain", data={"csrf": token, "domain": "other.example.org"}
            ).status_code
            == 503
        )
        assert read_json(domain_path) == {"domain": "bot.example.org"}
    settings["fail"] = ""
    settings["loads"].clear()
    with TestClient(app, follow_redirects=False) as client:
        assert settings["loads"].wait(1)
        assert b"bot.example.org {" in calls[-1][3]
        login(client)
        token = csrf(client.get("/setup/dashboard"))
        assert client.post("/setup/domain", data={"csrf": token, "domain": ""}).status_code == 303
        assert read_json(domain_path) == {"domain": ""}
        content = calls[-1][3]
        assert b"bot.example.org" not in content
        assert b":8080 {\n    import trade\n}" in content
        assert b":8082 {\n    import backtest\n}" in content


def test_frequi_handoff_uses_native_api_tokens_after_sign_in(tmp_path, upstream):
    calls, settings = upstream
    with TestClient(make_app(tmp_path), follow_redirects=False) as client:
        assert client.get("/setup/frequi").headers["location"] == "/setup/login"
        assert client.get("/setup/frequi/backtest").status_code == 401
        assert client.get("/setup/frequi/session").status_code == 401
        assert client.get("/setup/frequi/backtest/session").status_code == 401
        assert not calls
        login(client)
        page = client.get("/setup/frequi")
        assert page.headers["cache-control"] == "no-store"
        assert "/setup/static/frequi.js" in page.text and API_PASSWORD not in page.text
        assert "accessToken" not in page.text and "refreshToken" not in page.text
        session = client.get("/setup/frequi/session")
        assert session.headers["cache-control"] == "no-store"
        entry = session.json()
        assert entry["accessToken"] == "access" and entry["refreshToken"] == "refresh"
        assert calls[-1][0:2] == ("POST", f"{TRADE_API}/token/login")
        assert client.get("/setup/frequi/backtest").status_code == 200
        assert client.get("/setup/frequi/backtest/session").status_code == 200
        assert calls[-1][0:2] == ("POST", f"{BACKTEST_API}/token/login")
        settings["fail"] = "login"
        assert client.get("/setup/frequi/session").status_code == 503


def test_https_session_cannot_be_replayed_from_http(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app, follow_redirects=False) as plain:
        assert login(plain).status_code == 303
        cookie = plain.cookies["session"]
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as secure:
        assert (
            secure.get(
                "/setup/dashboard", headers={"Cookie": f"__Secure-session={cookie}"}
            ).headers["location"]
            == "/setup/login"
        )
        assert "Secure" in login(secure).headers["set-cookie"]
        assert secure.get("/setup/dashboard").status_code == 200
