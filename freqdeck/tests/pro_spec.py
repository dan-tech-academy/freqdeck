# ruff: noqa: S101, S106
import base64
import json
import re
import stat
import time
from html.parser import HTMLParser
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from freqdeck import app as deck_app
from freqdeck import license as deck_license
from freqdeck.license import POLAR_VALIDATE, encode, sign_license, verify_license
from freqdeck.secrets import mask_secret
from freqdeck.settings import PRO_STRATEGIES, Settings
from freqdeck.storage import read_config, read_json, write_config


ORG = "ea56d16c-1437-4f47-b58d-a4e00e5db382"
EMAIL = "trader@example.org"


@pytest.fixture
def signing_key():
    private = Ed25519PrivateKey.generate()
    return private, encode(private.public_key().public_bytes_raw())


def payload(**overrides):
    return {"tier": "pro", "email": EMAIL, "issued_at": 1, "expires_at": None} | overrides


def client_factory(tmp_path, signing_key, *, organization="", benefit="", admin="test-admin"):
    encryption_key = Fernet.generate_key().decode()
    backtest_dir = tmp_path / "backtest"
    backtest_dir.mkdir()
    app = deck_app.create_app(
        data_dir=tmp_path,
        encryption_key=encryption_key,
        backtest_dir=backtest_dir,
        backtest_key=encryption_key,
        session_key="unit-test",
        admin_password=admin,
        api_password="test-web",
        backtest_url="",
        tls=False,
        monitor_enabled=False,
        license_public_key=signing_key[1],
        polar_organization_id=organization,
        polar_benefit_id=benefit,
    )
    return TestClient(app, follow_redirects=False), encryption_key


class PasswordFields(HTMLParser):
    def __init__(self, response):
        super().__init__()
        assert response.status_code in {200, 422}
        self.fields = {}
        self.feed(response.text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") == "password":
            self.fields[attrs["name"]] = attrs


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        ("", ""),
        ("x", "*"),
        ("xy", "**"),
        ("xyz", "***"),
        ("abcd", "ab****d"),
        ("12345678", "12*****8"),
        ("ab" + "x" * 30 + "z", "ab************z"),
    ],
)
def test_mask_secret(raw, masked):
    assert mask_secret(raw) == masked


def test_admin_passwords_are_not_rendered(tmp_path, signing_key):
    client, _ = client_factory(tmp_path, signing_key, admin=None)
    with client:
        page = client.get("/setup/init")
        assert set(PasswordFields(page).fields) == {"password", "confirmation"}
        attempted = "test-initial-password"
        invalid = client.post(
            "/setup/init",
            data={"csrf": csrf(page), "password": attempted, "confirmation": "mismatch"},
        )
        assert invalid.status_code == 422 and attempted not in invalid.text


def test_saved_credentials_are_only_rendered_masked(tmp_path, signing_key, upstream):
    client, key = client_factory(tmp_path, signing_key)
    trading = {
        "api_key": "ab-key-private-z",
        "api_secret": "cd-secret-private-y",
        "passphrase": "ef-passphrase-private-x",
    }
    telegram = "12:abcdefghijklmnopqrstuvwxyz"
    signed_key = sign_license(payload(), signing_key[0])
    with client:
        assert set(PasswordFields(client.get("/setup/login")).fields) == {"password"}
        token = login(client)
        empty = PasswordFields(client.get("/setup/trading")).fields
        assert set(empty) == trading.keys()
        assert all("placeholder" not in field for field in empty.values())
        write_config(
            tmp_path / "settings.enc",
            key,
            Settings(
                revision="saved", telegram_token=telegram, telegram_chat_id="123", **trading
            ).model_dump(mode="json"),
        )
        assert activate(client, token, signed_key).status_code == 303
        for page in (client.get("/setup/trading"), set_trading(client, token, stake="0")):
            fields = PasswordFields(page).fields
            for name, secret in trading.items():
                assert secret not in page.text
                assert fields[name]["placeholder"] == f"Saved: {mask_secret(secret)}"
                assert "value" not in fields[name]
        for page in (
            client.get("/setup/telegram"),
            client.post(
                "/setup/telegram",
                data={
                    "csrf": token,
                    "telegram_token": "submitted-private",
                    "telegram_chat_id": "oops",
                },
            ),
        ):
            fields = PasswordFields(page).fields
            assert telegram not in page.text and "submitted-private" not in page.text
            assert fields["telegram_token"]["placeholder"] == f"Saved: {mask_secret(telegram)}"
        page = client.get("/setup/license")
        assert set(PasswordFields(page).fields) == {"key"}
        assert signed_key not in page.text and mask_secret(signed_key) in page.text
        assert read_json(tmp_path / "license.json")["key_preview"] == mask_secret(signed_key)


def csrf(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def login(client):
    token = csrf(client.get("/setup/login"))
    response = client.post("/setup/login", data={"csrf": token, "password": "test-admin"})
    assert response.status_code == 303
    return csrf(client.get("/setup/license"))


def activate(client, token, key):
    return client.post("/setup/license", data={"csrf": token, "action": "activate", "key": key})


def set_trading(client, token, **overrides):
    values = {
        "csrf": token,
        "mode": "dry",
        "exchange": "okx",
        "pairs": "BTC/USDT",
        "strategy": "EmaCross",
        "stake": "50",
        "max_open_trades": "2",
        "max_drawdown": "10",
    }
    return client.post("/setup/trading", data=values | overrides)


def profile_action(client, token, action, **fields):
    return client.post(f"/setup/profiles/{action}", data={"csrf": token} | fields)


@pytest.fixture
def upstream(monkeypatch):
    calls = []
    polar = {"status": 200, "grant": "granted", "organization": ORG}

    def respond(request):
        if str(request.url) != POLAR_VALIDATE:
            assert request.url.path == "/api/v1/show_config"
            return httpx.Response(200, json={"state": "stopped"})
        assert request.method == "POST"
        calls.append(json.loads(request.content))
        if polar["status"] != 200:
            return httpx.Response(polar["status"])
        return httpx.Response(
            200,
            json={
                "status": polar["grant"],
                "organization_id": polar["organization"],
                **({"benefit_id": polar["benefit"]} if "benefit" in polar else {}),
                "customer": polar.get("customer", {"email": EMAIL}),
                "created_at": "2026-04-05T01:02:03Z",
                "expires_at": None,
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    monkeypatch.setattr(deck_app, "check_exchange_pairs", lambda settings: True)
    return calls, polar


def test_signed_license_verifies_and_rejects_tampering_expiry_and_wrong_key(signing_key):
    private, public = signing_key
    key = sign_license(payload(), private)
    assert key.startswith("FDPRO.")
    verified = verify_license(key, public)
    assert (verified.email, verified.issued_at, verified.expires_at) == (EMAIL, 1, None)
    _, encoded, signature = key.split(".")
    decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    tampered = encode(decoded.replace(b"trader", b"anyone"))
    for unusable in (f"FDPRO.{tampered}.{signature}", f"FDPRO.{encoded}.!", "FDPRO.a.b"):
        with pytest.raises(ValueError, match="Invalid"):
            verify_license(unusable, public)
    with pytest.raises(ValueError, match="Invalid"):
        verify_license(key)
    with pytest.raises(ValueError, match="expired"):
        verify_license(sign_license(payload(expires_at=2), private), public)
    for values in ({"tier": "free"}, {"email": "no-at-symbol"}, {"expires_at": True}):
        with pytest.raises(ValueError, match="Invalid"):
            verify_license(sign_license(payload(**values), private), public)


def test_activate_and_deactivate_offline_license(tmp_path, signing_key, upstream):
    client, _ = client_factory(tmp_path, signing_key)
    path = tmp_path / "license.json"
    with client:
        assert client.get("/setup/license").headers["location"] == "/setup/login"
        assert client.post("/setup/license").headers["location"] == "/setup/login"
        token = login(client)
        assert "Current plan: Free" in client.get("/setup/license").text
        key = sign_license(payload(expires_at=2_100_000_000), signing_key[0])
        assert activate(client, "wrong", key).status_code == 403
        assert not path.exists()
        assert activate(client, token, key).headers["location"] == "/setup/license"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        page = client.get("/setup/license")
        assert "Current plan: Pro" in page.text and EMAIL in page.text and "UTC" in page.text
        assert key not in page.text
        assert activate(client, token, "FDPRO.bad.key").status_code == 422
        assert "Current plan: Pro" in client.get("/setup/license").text
        assert (
            client.post("/setup/license", data={"csrf": token, "action": "deactivate"}).status_code
            == 303
        )
        assert not path.exists()
        assert "Current plan: Free" in client.get("/setup/license").text
        assert not upstream[0]


def test_expired_activated_license_returns_to_free(tmp_path, signing_key, monkeypatch):
    now = int(time.time())
    key = sign_license(payload(issued_at=now - 1, expires_at=now + 60), signing_key[0])
    client, _ = client_factory(tmp_path, signing_key)
    with client:
        assert activate(client, login(client), key).status_code == 303
        monkeypatch.setattr(deck_license, "time", SimpleNamespace(time=lambda: now + 60))
        assert "Current plan: Free" in client.get("/setup/license").text


def test_polar_validation_fallback_and_errors(tmp_path, signing_key, upstream):
    calls, polar = upstream
    client, _ = client_factory(tmp_path, signing_key, organization=ORG)
    with client:
        token = login(client)
        assert activate(client, token, "FDPRO.broken.signature").status_code == 422
        assert not calls
        for status, grant, organization, expected in (
            (404, "granted", ORG, 422),
            (503, "granted", ORG, 503),
            (200, "disabled", ORG, 422),
            (200, "granted", "wrong-organization", 422),
            (200, "granted", ORG, 303),
        ):
            polar.update(status=status, grant=grant, organization=organization)
            assert activate(client, token, "polar-demo").status_code == expected
            assert calls[-1] == {"key": "polar-demo", "organization_id": ORG}
        assert EMAIL in client.get("/setup/license").text
        record = read_json(tmp_path / "license.json")
        assert record["source"] == "polar" and "key" not in record
        page = client.get("/setup/license").text
        assert "polar-demo" not in page and "po*******o" in page
        assert record["key_preview"] == "po*******o"


def test_polar_disabled_rejects_non_offline_key_without_network(tmp_path, signing_key, upstream):
    client, _ = client_factory(tmp_path, signing_key)
    with client:
        response = activate(client, login(client), "polar-demo")
        assert response.status_code == 422
        assert "starting with FDPRO" in response.text
        assert not upstream[0]


def test_polar_configured_benefit_must_match(tmp_path, signing_key, upstream):
    _, polar = upstream
    client, _ = client_factory(tmp_path, signing_key, organization=ORG, benefit="pro-benefit")
    with client:
        token = login(client)
        assert activate(client, token, "polar-demo").status_code == 422
        polar["benefit"] = "other-benefit"
        assert activate(client, token, "polar-demo").status_code == 422
        assert not (tmp_path / "license.json").exists()
        polar["benefit"] = "pro-benefit"
        assert activate(client, token, "polar-demo").status_code == 303
        assert "Current plan: Pro" in client.get("/setup/license").text
        restricted = deck_license.LicenseStore(
            tmp_path / "license.json", signing_key[1], ORG, "other-benefit"
        )
        assert restricted.active() is None


@pytest.mark.parametrize(
    ("customer", "label"),
    [
        ({"name": "Example Trading Team"}, "Example Trading Team"),
        ({"name": "Example Trading Team", "email": ""}, "Example Trading Team"),
        ({"email": " ", "name": ""}, "Polar license"),
        (None, "Polar license"),
    ],
)
def test_polar_team_key_without_email(tmp_path, signing_key, upstream, customer, label):
    _, polar = upstream
    polar["customer"] = customer
    client, _ = client_factory(tmp_path, signing_key, organization=ORG)
    with client:
        assert activate(client, login(client), "polar-demo").status_code == 303
        page = client.get("/setup/license")
        assert "Current plan: Pro" in page.text
        assert f"<dd>{label}</dd>" in page.text


@pytest.mark.parametrize("strategy", PRO_STRATEGIES)
def test_free_and_pro_strategy_gating(tmp_path, signing_key, upstream, strategy):
    client, key = client_factory(tmp_path, signing_key)
    with client:
        token = login(client)
        trading = client.get("/setup/trading").text
        assert f'<option value="{strategy}" disabled>' in trading
        assert "(Pro)" in trading
        assert set_trading(client, token, strategy="EmaCross").status_code == 303
        response = set_trading(client, token, strategy=strategy)
        assert response.status_code == 422
        assert 'This strategy requires FreqDeck Pro. <a href="/setup/license">' in response.text
        assert read_config(tmp_path / "settings.enc", key)["strategy"] == "EmaCross"
        assert activate(client, token, sign_license(payload(), signing_key[0])).status_code == 303
        assert f'<option value="{strategy}">' in client.get("/setup/trading").text
        assert set_trading(client, token, strategy=strategy).status_code == 303
        assert read_config(tmp_path / "settings.enc", key)["strategy"] == strategy


def test_free_profile_limit_and_authorization(tmp_path, signing_key, upstream):
    client, key = client_factory(tmp_path, signing_key)
    with client:
        assert client.post("/setup/profiles/create").headers["location"] == "/setup/login"
        token = login(client)
        dashboard = client.get("/setup/dashboard").text
        assert "<strong>Default</strong>" in dashboard and "Create profile" not in dashboard
        assert profile_action(client, "wrong", "create", name="Extra").status_code == 403
        for action in ("create", "switch", "delete"):
            assert profile_action(client, token, action, name="Extra").status_code == 422
        assert not (tmp_path / "profiles.enc").exists()
        assert set_trading(client, token).status_code == 303
        assert list(read_config(tmp_path / "profiles.enc", key)["entries"]) == ["default"]


def test_pro_profiles_limit_switch_persistence_and_deletion(tmp_path, signing_key, upstream):
    client, key = client_factory(tmp_path, signing_key)
    profile_path = tmp_path / "profiles.enc"
    active_path = tmp_path / "settings.enc"
    backtest_path = tmp_path / "backtest" / "settings.enc"
    original = Settings(revision="existing", stake=75, api_key="sample-private-credential")
    write_config(active_path, key, original.model_dump(mode="json"))
    with client:
        token = login(client)
        assert activate(client, token, sign_license(payload(), signing_key[0])).status_code == 303
        assert profile_action(client, token, "create", name=" ").status_code == 422
        for name in ("Swing", "Trend", "Range", "Sandbox"):
            assert profile_action(client, token, "create", name=name).status_code == 303
        assert profile_action(client, token, "create", name="Six").status_code == 422
        assert "All five profile slots are in use" in client.get("/setup/dashboard").text
        book = read_config(profile_path, key)
        swing = next(i for i, entry in book["entries"].items() if entry["name"] == "Swing")
        assert book["entries"]["default"]["settings"]["stake"] == "75"
        assert stat.S_IMODE(profile_path.stat().st_mode) == 0o600
        assert b"sample-private-credential" not in profile_path.read_bytes()
        assert profile_action(client, token, "delete", profile_id="default").status_code == 422
        assert profile_action(client, token, "switch", profile_id="missing").status_code == 422
        assert profile_action(client, token, "switch", profile_id=swing).status_code == 303
        assert not active_path.exists() and not backtest_path.exists()
        assert set_trading(client, token, profile_id="default").status_code == 409
        assert set_trading(client, token, strategy="AtrBreakout", stake="25").status_code == 303
        swing_settings = Settings.model_validate(read_config(active_path, key))
        config_secrets = {"api_password": "web", "api_jwt": "jwt", "ws_token": "ws"}
        assert swing_settings.strategy == "AtrBreakout"
        assert swing_settings.config(**config_secrets)["db_url"] == (
            f"sqlite:////freqtrade/user_data/tradesv3-{swing}.sqlite"
        )
        assert "db_url" not in swing_settings.config(**config_secrets, backtest=True)
        assert profile_action(client, token, "switch", profile_id="default").status_code == 303
        active = read_config(active_path, key)
        assert active["revision"] != "existing" and active["stake"] == "75"
        assert active["api_key"] == "sample-private-credential"
        assert Settings.model_validate(active).config(**config_secrets)["db_url"] == (
            "sqlite:////freqtrade/user_data/binance.dryrun.sqlite"
        )
        assert read_config(backtest_path, key)["api_key"] == ""
        assert profile_action(client, token, "delete", profile_id=swing).status_code == 303
        assert swing not in read_config(profile_path, key)["entries"]
        assert profile_action(client, token, "create", name="trend").status_code == 422


def test_interrupted_profile_switch_can_be_retried(tmp_path, signing_key, upstream, monkeypatch):
    client, key = client_factory(tmp_path, signing_key)
    book_path = tmp_path / "profiles.enc"
    active_path = tmp_path / "settings.enc"
    with client:
        token = login(client)
        assert activate(client, token, sign_license(payload(), signing_key[0])).status_code == 303
        assert set_trading(client, token, stake="75").status_code == 303
        assert profile_action(client, token, "create", name="Swing").status_code == 303
        swing = next(i for i in read_config(book_path, key)["entries"] if i != "default")
        assert profile_action(client, token, "switch", profile_id=swing).status_code == 303
        assert set_trading(client, token, stake="25").status_code == 303
        assert profile_action(client, token, "switch", profile_id="default").status_code == 303

        def fail_runtime_write(path, key, data):
            if path == active_path:
                raise OSError("interrupted switch")
            write_config(path, key, data)

        with monkeypatch.context() as patch:
            patch.setattr(deck_app, "write_config", fail_runtime_write)
            with pytest.raises(OSError, match="interrupted switch"):
                profile_action(client, token, "switch", profile_id=swing)
        assert read_config(book_path, key)["active"] == swing
        assert read_config(active_path, key)["stake"] == "75"
        assert profile_action(client, token, "switch", profile_id=swing).status_code == 303
        assert read_config(active_path, key)["stake"] == "25"
        assert read_config(book_path, key)["entries"]["default"]["settings"]["stake"] == "75"
