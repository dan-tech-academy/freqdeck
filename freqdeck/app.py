import asyncio
import hmac
import os
import secrets
import socket
import time
import uuid
from contextlib import asynccontextmanager, suppress
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlunsplit

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection

from .admin import Admin, password_record
from .backtest import LOOKBACKS, BacktestAPI, BacktestRun
from .bot import BACKTEST_API, TRADE_API, BotAPI
from .license import DEFAULT_PUBLIC_KEY, MAX_KEY_LENGTH, LicenseStore, LicenseUnavailable
from .monitor import monitor
from .performance import PerformanceAPI, format_number
from .profiles import PROFILE_LIMIT, PROFILE_NAME_LIMIT, ProfileStore
from .proxy import domain_name, load_proxy, restore_proxy
from .secrets import initialize_secrets, mask_secret
from .settings import (
    EXCHANGES,
    PRO_STRATEGIES,
    STRATEGIES,
    ProStrategyRequired,
    Settings,
    check_exchange_pairs,
    update_trading,
)
from .storage import read_config, read_json, write_config, write_json
from .telegram import TelegramError, detect_chats, send_message, telegram_call


PACKAGE = Path(__file__).parent
templates = Jinja2Templates(directory=PACKAGE / "templates")
TELEGRAM_TEST = "FreqDeck is connected. This is a test notification."
SETUP_WINDOW = 900


def same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


async def from_proxy(request: HTTPConnection, proxy_host: str | None) -> bool:
    if not proxy_host or not request.client:
        return False
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(proxy_host, None)
        return ip_address(request.client.host) in {
            ip_address(address[4][0]) for address in addresses
        }
    except (ValueError, socket.gaierror):
        return False


async def client_address(request: Request, proxy_host: str | None) -> str:
    peer = request.client.host if request.client else "unknown"
    forwarded = request.headers.getlist("x-forwarded-for")
    if len(forwarded) != 1 or not await from_proxy(request, proxy_host):
        return peer
    try:
        return str(ip_address(forwarded[0]))
    except ValueError:
        return peer


class SetupSessions:
    def __init__(self, app, secret_key, tls, proxy_host):
        self.tls = tls
        self.proxy_host = proxy_host
        options = {"path": "/setup", "max_age": 28800}
        self.secure = SessionMiddleware(
            app,
            secret_key=f"https:{secret_key}",
            https_only=True,
            session_cookie="__Secure-session",
            **options,
        )
        self.plain = SessionMiddleware(app, secret_key=secret_key, **options)

    async def __call__(self, scope, receive, send):
        secure = self.tls or scope.get("scheme") == "https"
        if not secure and scope["type"] == "http":
            request = HTTPConnection(scope)
            secure = request.headers.get("x-forwarded-proto") == "https" and await from_proxy(
                request, self.proxy_host
            )
        scope["freqdeck.tls"] = secure
        await (self.secure if secure else self.plain)(scope, receive, send)


def validation_error(exc: ValueError) -> str:
    if not isinstance(exc, ValidationError):
        return str(exc)
    issue = exc.errors(include_input=False, include_url=False, include_context=False)[0]
    label = str(issue["loc"][0]).replace("_", " ").capitalize() if issue["loc"] else ""
    message = issue["msg"].removeprefix("Value error, ")
    return f"{label}: {message}" if label else message


def create_app(  # noqa: C901
    *,
    data_dir: Path,
    encryption_key: str,
    backtest_dir: Path,
    backtest_key: str,
    session_key: str,
    admin_password: str | None,
    api_password: str,
    backtest_url: str,
    tls: bool,
    monitor_enabled: bool = True,
    proxy_host: str | None = None,
    dynamic_proxy: bool = False,
    deck_port: int = 8080,
    backtest_port: int = 8082,
    license_public_key: str = DEFAULT_PUBLIC_KEY,
    polar_organization_id: str = "",
    polar_benefit_id: str = "",
) -> FastAPI:
    config_file = data_dir / "settings.enc"
    admin = Admin(data_dir / "admin.json", admin_password)
    domain_file = data_dir / "domain.json"
    profiles = ProfileStore(data_dir / "profiles.enc", encryption_key)
    licenses = LicenseStore(
        data_dir / "license.json", license_public_key, polar_organization_id, polar_benefit_id
    )
    login_failures: dict[str, tuple[int, float]] = {}
    settings_lock = asyncio.Lock()
    admin_lock = asyncio.Lock()
    domain_lock = asyncio.Lock()
    backtest_lock = asyncio.Lock()
    backtest_run: BacktestRun | None = None

    def get_domain():
        return read_json(domain_file, {}).get("domain", "")

    def get_settings():
        return Settings.model_validate(read_config(config_file, encryption_key) or {})

    backtest_file = backtest_dir / "settings.enc"

    def sync_backtest_settings(settings: Settings):
        if not settings.revision:
            backtest_file.unlink(missing_ok=True)
            return
        backtest = settings.backtest_settings()
        previous = read_config(backtest_file, backtest_key)
        if previous is None or previous.get("revision") != backtest["revision"]:
            write_config(backtest_file, backtest_key, backtest)

    def save_settings(settings: Settings):
        sync_backtest_settings(settings)
        if not settings.revision:
            config_file.unlink(missing_ok=True)
            return
        write_config(config_file, encryption_key, settings.model_dump(mode="json"))

    def save_active_settings(settings: Settings) -> None:
        book = profiles.load()
        settings = settings.model_copy(update={"profile_id": book.active})
        save_settings(settings)
        book.entries[book.active].settings = settings
        profiles.save(book)

    def check_profile(profile_id: str) -> None:
        if profile_id != profiles.load().active:
            raise HTTPException(409, "The active profile changed. Reload and try again.")

    @asynccontextmanager
    async def lifespan(app):
        sync_backtest_settings(get_settings())
        app.state.setup_deadline = time.monotonic() + SETUP_WINDOW
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            app.state.http = client
            workers = []
            if monitor_enabled:
                workers.append(
                    asyncio.create_task(
                        monitor(
                            client,
                            get_settings,
                            TRADE_API,
                            api_password,
                            data_dir / "monitor.json",
                            settings_lock,
                        )
                    )
                )
            if dynamic_proxy:
                workers.append(asyncio.create_task(restore_proxy(client, get_domain, domain_lock)))
            try:
                yield
            finally:
                for task in workers:
                    task.cancel()
                for task in workers:
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SetupSessions, secret_key=session_key, tls=tls, proxy_host=proxy_host)
    app.mount("/setup/static", StaticFiles(directory=PACKAGE / "static"))

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/setup/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "font-src 'self'; connect-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    def render(request, page, status=200, **context):
        if "csrf" not in request.session:
            request.session["csrf"] = secrets.token_urlsafe(32)
        return templates.TemplateResponse(
            request,
            f"{page}.html",
            {
                "csrf": request.session["csrf"],
                "backtest_url": backtest_link(request),
                "tls": request.scope["freqdeck.tls"],
                **context,
            },
            status_code=status,
        )

    async def form(request):
        values = dict(await request.form())
        if not same(
            str(values.get("csrf", "")), request.session.get("csrf") or secrets.token_urlsafe()
        ):
            raise HTTPException(403, "Invalid form token. Reload the page and try again.")
        return {key: value for key, value in values.items() if isinstance(value, str)}

    def signed_in(request):
        return request.session.get("authenticated") is True

    def redirect(path):
        return RedirectResponse(f"/setup/{path}", status_code=303)

    def backtest_link(request):
        if backtest_url:
            return f"{backtest_url.rstrip('/')}/setup/frequi/backtest"
        host = request.url.hostname or "localhost"
        host = f"[{host}]" if ":" in host else host
        secure = request.scope["freqdeck.tls"]
        return urlunsplit(
            (
                "https" if secure else "http",
                f"{host}:{8443 if secure else backtest_port}",
                "/setup/frequi/backtest",
                "",
                "",
            )
        )

    def landing():
        return "dashboard" if get_settings().revision else "trading"

    def sign_in(request):
        request.session.clear()
        request.session.update(authenticated=True, csrf=secrets.token_urlsafe(32))

    def setup_expired(request):
        return time.monotonic() >= request.app.state.setup_deadline

    @app.get("/setup/init")
    async def init_admin(request: Request):
        if admin.configured():
            return redirect("login")
        expired = setup_expired(request)
        return render(request, "init", 403 if expired else 200, expired=expired)

    @app.post("/setup/init")
    async def save_admin(request: Request):
        async with admin_lock:
            if admin.configured():
                return redirect("login")
            if setup_expired(request):
                return render(request, "init", 403, expired=True)
            values = await form(request)
            password = values.get("password", "")
            if not 8 <= len(password) <= 128:
                return render(request, "init", 422, error="Use 8 to 128 characters.")
            if not same(password, values.get("confirmation", "")):
                return render(request, "init", 422, error="Passwords do not match.")
            record = await asyncio.to_thread(password_record, password)
            if setup_expired(request):
                return render(request, "init", 403, expired=True)
            write_json(admin.path, record)
        sign_in(request)
        return redirect("trading")

    @app.get("/setup/")
    async def index(request: Request):
        if not admin.configured():
            return redirect("init")
        return redirect(landing() if signed_in(request) else "login")

    @app.get("/setup/login")
    async def login(request: Request):
        if not admin.configured():
            return redirect("init")
        return redirect(landing()) if signed_in(request) else render(request, "login")

    @app.post("/setup/login")
    async def authenticate(request: Request):
        if not admin.configured():
            return redirect("init")
        values = await form(request)
        address = await client_address(request, proxy_host)
        async with admin_lock:
            now = time.monotonic()
            failures, expires = login_failures.get(address, (0, now))
            if now >= expires:
                failures, expires = 0, now + 60
            if failures >= 5:
                return render(
                    request, "login", 429, error="Too many attempts. Try again in one minute."
                )
            verified = await asyncio.to_thread(admin.verify, values.get("password", ""))
            if not verified:
                if len(login_failures) >= 4096:
                    stale = [
                        key for key, (_, deadline) in login_failures.items() if deadline <= now
                    ]
                    for key in stale:
                        del login_failures[key]
                    if len(login_failures) >= 4096 and address not in login_failures:
                        del login_failures[next(iter(login_failures))]
                login_failures[address] = (failures + 1, expires)
                return render(request, "login", 401, error="Incorrect admin password.")
            login_failures.pop(address, None)
        sign_in(request)
        return redirect(landing())

    @app.post("/setup/logout")
    async def logout(request: Request):
        await form(request)
        request.session.clear()
        return redirect("login")

    def license_page(request, status=200, error=""):
        return render(
            request,
            "license",
            status,
            license=licenses.active(),
            error=error,
            max_key_length=MAX_KEY_LENGTH,
        )

    @app.get("/setup/license")
    async def license_settings(request: Request):
        if not signed_in(request):
            return redirect("login")
        return license_page(request)

    @app.post("/setup/license")
    async def update_license(request: Request):
        if not signed_in(request):
            return redirect("login")
        values = await form(request)
        action = values.get("action")
        if action == "deactivate":
            async with settings_lock:
                licenses.deactivate()
        elif action == "activate":
            try:
                record = await licenses.validate(
                    values.get("key", "").strip(), request.app.state.http
                )
            except ValueError as exc:
                return license_page(request, 422, str(exc))
            except LicenseUnavailable as exc:
                return license_page(request, 503, str(exc))
            async with settings_lock:
                licenses.save(record)
        else:
            return license_page(request, 422, "Choose a license action.")
        return redirect("license")

    def trading_page(request, current, status=200, **context):
        values = current.model_dump(
            exclude={"api_key", "api_secret", "passphrase", "telegram_token"}
        )
        values["mode"] = "dry" if current.dry_run else "live"
        values.update(context.pop("values", {}))
        return render(
            request,
            "trading",
            status,
            values=values,
            exchanges=EXCHANGES,
            strategies=STRATEGIES,
            active_risk=current.protections() if current.revision else [],
            active_daily_cap=current.daily_loss_cap if current.revision else 0,
            secret_previews={
                field: mask_secret(getattr(current, field))
                for field in ("api_key", "api_secret", "passphrase")
            },
            pro_strategies=PRO_STRATEGIES,
            pro=licenses.active() is not None,
            profile_id=profiles.load().active,
            **context,
        )

    @app.get("/setup/trading")
    async def trading(request: Request):
        if not signed_in(request):
            return redirect("login")
        return trading_page(request, get_settings())

    @app.post("/setup/trading")
    async def save_trading(request: Request):
        if not signed_in(request):
            return redirect("login")
        values = await form(request)
        profile_id = values.get("profile_id", profiles.load().active)
        check_profile(profile_id)
        current = get_settings()
        try:
            updated = update_trading(current, values, pro=licenses.active() is not None)
            markets_checked = await asyncio.to_thread(check_exchange_pairs, updated)
            async with settings_lock:
                check_profile(profile_id)
                current = get_settings()
                save_active_settings(
                    update_trading(current, values, pro=licenses.active() is not None)
                )
        except ValueError as exc:
            safe = {
                key: values[key]
                for key in (
                    "exchange",
                    "pairs",
                    "strategy",
                    "stake",
                    "max_open_trades",
                    "max_drawdown",
                    "cooldown_minutes",
                    "stoploss_guard_limit",
                    "daily_loss_cap",
                    "mode",
                )
                if key in values
            }
            return trading_page(
                request,
                current,
                422,
                error=validation_error(exc),
                values=safe,
                pro_required=isinstance(exc, ProStrategyRequired),
            )
        return redirect("telegram?saved=1" if markets_checked else "telegram?saved=unverified")

    @app.get("/setup/telegram")
    async def telegram(request: Request):
        if not signed_in(request):
            return redirect("login")
        current = get_settings()
        return render(
            request,
            "telegram",
            configured=bool(current.revision),
            profile_id=profiles.load().active,
            enabled=bool(current.telegram_token),
            token_preview=mask_secret(current.telegram_token),
            chat_id=current.telegram_chat_id,
            saved=request.query_params.get("saved") in {"1", "unverified"},
            pairs_unverified=request.query_params.get("saved") == "unverified",
        )

    @app.post("/setup/telegram")
    async def save_telegram(request: Request):
        if not signed_in(request):
            return redirect("login")
        values = await form(request)
        profile_id = values.get("profile_id", profiles.load().active)
        check_profile(profile_id)
        current = get_settings()
        if not current.revision:
            return redirect("trading")
        enable = values.get("action") != "disable"
        token = values.get("telegram_token", "").strip() or current.telegram_token
        chat_id = values.get("telegram_chat_id", "").strip()
        changes = {
            "telegram_token": token if enable else "",
            "telegram_chat_id": chat_id if enable else "",
            "revision": uuid.uuid4().hex,
        }
        try:
            if enable and not (token and chat_id):
                raise ValueError("Enter a bot token and a chat ID, or skip this step.")
            Settings.model_validate(current.model_dump() | changes)
            if enable:
                client = request.app.state.http
                await telegram_call(client, token, "getMe", {})
                await send_message(client, token, chat_id, TELEGRAM_TEST)
            async with settings_lock:
                check_profile(profile_id)
                current = get_settings()
                save_active_settings(Settings.model_validate(current.model_dump() | changes))
        except (ValueError, TelegramError) as exc:
            return render(
                request,
                "telegram",
                422,
                configured=True,
                profile_id=profile_id,
                enabled=bool(current.telegram_token),
                token_preview=mask_secret(current.telegram_token),
                chat_id=chat_id,
                error=str(exc) if isinstance(exc, TelegramError) else validation_error(exc),
            )
        return redirect("dashboard")

    @app.post("/setup/telegram/{action}")
    async def telegram_action(request: Request, action: str):
        if not signed_in(request):
            raise HTTPException(401)
        if action not in {"detect", "test"}:
            raise HTTPException(404)
        values = await form(request)
        check_profile(values.get("profile_id", profiles.load().active))
        token = values.get("telegram_token", "").strip() or get_settings().telegram_token
        try:
            if action == "detect":
                return render(
                    request,
                    "telegram_feedback",
                    chats=await detect_chats(request.app.state.http, token),
                )
            await send_message(
                request.app.state.http,
                token,
                values.get("telegram_chat_id", "").strip(),
                TELEGRAM_TEST,
            )
            return render(request, "telegram_feedback", message="Test message sent.")
        except TelegramError as exc:
            return render(request, "telegram_feedback", error=str(exc))

    def bot_api(request, url=TRADE_API):
        return BotAPI(request.app.state.http, api_password, url)

    async def dashboard_page(request, *, error="", status=200, bot_message=""):
        current = get_settings()
        configured = bool(current.revision)
        book = profiles.load()
        pro = licenses.active() is not None
        return render(
            request,
            "dashboard",
            status,
            error=error,
            configured=configured,
            current=current,
            exchange=EXCHANGES[current.exchange],
            strategy=STRATEGIES[current.strategy][0],
            bot_status=await bot_api(request).status() if configured else "Not configured",
            bot_message=bot_message,
            domain=get_domain(),
            dynamic_proxy=dynamic_proxy,
            profile_names={
                profile_id: profile.name
                for profile_id, profile in book.entries.items()
                if pro or profile_id == book.active
            },
            active_profile=book.active,
            profile_limit=PROFILE_LIMIT,
            profile_name_limit=PROFILE_NAME_LIMIT,
            pro=pro,
        )

    @app.get("/setup/ready", include_in_schema=False)
    @app.get("/setup/dashboard")
    async def dashboard(request: Request):
        if not signed_in(request):
            return redirect("login")
        if request.url.path == "/setup/ready" and not get_settings().revision:
            return redirect("trading")
        return await dashboard_page(request)

    @app.post("/setup/profiles/{action}")
    async def manage_profile(request: Request, action: Literal["create", "switch", "delete"]):
        if not signed_in(request):
            return redirect("login")
        values = await form(request)
        try:
            async with settings_lock:
                if licenses.active() is None:
                    raise ValueError("Additional bot profiles require FreqDeck Pro.")
                book = profiles.load()
                active = book.entries[book.active]
                current = get_settings()
                runtime_synced = current.profile_id == book.active and (
                    bool(current.revision) or not active.settings.revision
                )
                if runtime_synced:
                    active.settings = current
                profile_id = values.get("profile_id", "")
                settings = None
                if action == "create":
                    book.create(values.get("name", ""))
                elif action == "switch":
                    settings = book.select(profile_id)
                    if settings is None and not runtime_synced:
                        settings = active.settings
                    if settings is not None:
                        settings = settings.model_copy(update={"profile_id": profile_id})
                        book.entries[profile_id].settings = settings
                else:
                    book.delete(profile_id)
                profiles.save(book)
                if settings is not None:
                    save_settings(settings)
        except ValueError as exc:
            return await dashboard_page(request, error=validation_error(exc), status=422)
        return redirect("dashboard")

    async def bot_controls(request, error="", *, command_submitted=False, bot_message=""):
        configured = bool(get_settings().revision)
        bot_status = await bot_api(request).status() if configured else "Not configured"
        return render(
            request,
            "bot_controls",
            configured=configured,
            bot_status=bot_status,
            bot_error=error,
            command_submitted=command_submitted,
            bot_message=bot_message,
        )

    @app.get("/setup/bot/status")
    async def bot_status(request: Request):
        if not signed_in(request):
            return Response(headers={"HX-Redirect": "/setup/login"})
        return await bot_controls(request)

    @app.post("/setup/bot/{command}")
    async def change_bot(request: Request, command: Literal["start", "stop", "kill"]):
        partial = request.headers.get("HX-Request") == "true"
        if not signed_in(request):
            return (
                Response(headers={"HX-Redirect": "/setup/login"}) if partial else redirect("login")
            )
        values = await form(request)
        error = ""
        message = ""
        async with settings_lock:
            current = get_settings()
            if not current.revision:
                error = "Save trading settings first."
            elif command == "kill":
                close_open = values.get("close_open") == "on"
                failures = await bot_api(request).emergency_stop(close_open=close_open)
                if failures:
                    error = f"Emergency stop incomplete. Could not {', '.join(failures)}."
                else:
                    message = "Emergency stop sent."
                if close_open and "request exits for open trades" not in failures:
                    message += " Exit orders requested. Confirm fills on your exchange."
                if current.telegram_token:
                    try:
                        await send_message(
                            request.app.state.http,
                            current.telegram_token,
                            current.telegram_chat_id,
                            f"FreqDeck: {error or message.strip()}",
                        )
                    except TelegramError:
                        message += " Telegram notification could not be sent."
            else:
                try:
                    await bot_api(request).command(command)
                except httpx.HTTPError:
                    error = f"Could not {command} the bot. Check the bot status and try again."
        if partial:
            return await bot_controls(
                request,
                error,
                command_submitted=not error and command != "kill",
                bot_message=message.strip(),
            )
        if command == "kill" and (error or message):
            return await dashboard_page(
                request, error=error, status=503 if error else 200, bot_message=message.strip()
            )
        if error:
            return await dashboard_page(request, error=error, status=503)
        return redirect("dashboard")

    @app.post("/setup/domain")
    async def set_domain(request: Request):
        if not signed_in(request):
            return redirect("login")
        if not dynamic_proxy:
            raise HTTPException(404)
        values = await form(request)
        try:
            domain = domain_name(values.get("domain", ""))
        except ValueError as exc:
            return await dashboard_page(request, error=str(exc), status=422)
        async with domain_lock:
            previous = get_domain()
            try:
                await load_proxy(request.app.state.http, domain)
            except httpx.HTTPError:
                return await dashboard_page(
                    request, error="Could not reload Caddy. Try again.", status=503
                )
            write_json(domain_file, {"domain": domain})
        if previous and previous != domain and request.scope["freqdeck.tls"]:
            return RedirectResponse(
                f"http://{domain_name(previous)}:{deck_port}/setup/dashboard", 303
            )
        return redirect("dashboard")

    @app.get("/setup/frequi")
    @app.get("/setup/frequi/backtest")
    async def frequi(request: Request):
        backtest = request.url.path.endswith("/backtest")
        if not signed_in(request):
            if backtest:
                return render(
                    request, "frequi", 401, error="Sign in from the FreqDeck dashboard first."
                )
            return redirect("login")
        return render(request, "frequi", backtest=backtest)

    def backtest_page(request, *, run=None, error="", partial=False):
        current = get_settings()
        return render(
            request,
            "backtest_result" if partial else "backtest",
            configured=bool(current.revision),
            strategy=STRATEGIES[current.strategy][0],
            pairs=current.pairs,
            lookbacks=LOOKBACKS,
            revision=current.revision,
            profile_id=current.profile_id,
            run=run,
            error=error,
        )

    @app.get("/setup/backtest")
    @app.get("/setup/backtest/status")
    async def backtest_status(request: Request):
        partial = request.headers.get("HX-Request") == "true"
        if not signed_in(request):
            return (
                Response(headers={"HX-Redirect": "/setup/login"}) if partial else redirect("login")
            )
        async with backtest_lock:
            current = get_settings()
            run = backtest_run if backtest_run and backtest_run.matches(current) else None
            if run and run.running and request.url.path.endswith("/status"):
                await BacktestAPI(request.app.state.http, api_password).poll(run)
            return backtest_page(request, run=run, partial=partial)

    @app.post("/setup/backtest/run")
    @app.post("/setup/backtest/download")
    async def start_backtest(request: Request):
        nonlocal backtest_run
        partial = request.headers.get("HX-Request") == "true"
        if not signed_in(request):
            return (
                Response(headers={"HX-Redirect": "/setup/login"}) if partial else redirect("login")
            )
        values = await form(request)
        windows = {str(day): day for day in LOOKBACKS}
        days = windows.get(values.get("days", ""))
        async with backtest_lock:
            current = get_settings()
            if not current.revision:
                return backtest_page(request, error="Save trading settings first.", partial=partial)
            if days is None:
                return backtest_page(
                    request, error="Choose a 7, 30, or 90 day window.", partial=partial
                )
            if (
                values.get("revision") != current.revision
                or values.get("profile_id") != current.profile_id
            ):
                return backtest_page(
                    request,
                    error="Your profile changed. Reload before starting a backtest.",
                    partial=partial,
                )
            if backtest_run and backtest_run.running and backtest_run.matches(current):
                await BacktestAPI(request.app.state.http, api_password).poll(backtest_run)
                return backtest_page(request, run=backtest_run, partial=partial)
            run = BacktestRun.create(current, days)
            await BacktestAPI(request.app.state.http, api_password).start(
                run, download=request.url.path.endswith("/download")
            )
            backtest_run = run
            return backtest_page(request, run=run, partial=partial)

    @app.get("/setup/frequi/session")
    @app.get("/setup/frequi/backtest/session")
    async def frequi_session(request: Request):
        if not signed_in(request):
            raise HTTPException(401)
        backtest = request.url.path.endswith("/backtest/session")
        try:
            tokens = await bot_api(request, BACKTEST_API if backtest else TRADE_API).frequi_tokens()
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise HTTPException(503, "FreqUI is not ready. Try again in a moment.")
        return tokens | {
            "botName": "FreqDeck Backtest" if backtest else "FreqDeck",
            "username": "freqdeck",
            "autoRefresh": True,
        }

    @app.get("/setup/performance")
    async def performance(
        request: Request,
        page: int = Query(1, ge=1, le=100_000),
        pair: str = Query("", max_length=64),
        outcome: Literal["", "win", "loss"] = "",
    ):
        partial = (
            request.headers.get("HX-Request") == "true"
            and request.headers.get("HX-History-Restore-Request") != "true"
        )
        if not signed_in(request):
            if partial:
                return Response(headers={"HX-Redirect": "/setup/login"})
            return redirect("login")
        try:
            api = PerformanceAPI(request.app.state.http, TRADE_API, api_password)
            report = await api.report(page, pair, outcome)
        except (httpx.HTTPError, TimeoutError, ValueError):
            report = None
        response = render(
            request,
            "performance_report" if partial else "performance",
            report=report,
            history_page=report["page"] if report else page,
            pair=pair,
            outcome=outcome,
            number=format_number,
        )
        response.headers["Vary"] = "HX-Request, HX-History-Restore-Request"
        return response

    return app


def build_app():
    data_dir = Path("/var/lib/freqdeck")
    backtest_dir = Path("/var/lib/freqdeck-backtest")
    credentials = initialize_secrets(data_dir, backtest_dir, os.environ)
    return create_app(
        data_dir=data_dir,
        encryption_key=credentials["DECK_ENCRYPTION_KEY"],
        backtest_dir=backtest_dir,
        backtest_key=credentials["BT_ENCRYPTION_KEY"],
        session_key=credentials["DECK_SESSION_KEY"],
        admin_password=os.getenv("DECK_ADMIN_PASSWORD"),
        api_password=credentials["FT_API_PASSWORD"],
        backtest_url=os.getenv("BACKTEST_URL", ""),
        tls=os.getenv("DECK_TLS") == "true",
        proxy_host="proxy",
        dynamic_proxy=os.getenv("DECK_DYNAMIC_PROXY", "true") == "true",
        deck_port=int(os.getenv("DECK_PORT") or "8080"),
        backtest_port=int(os.getenv("BACKTEST_PORT") or "8082"),
        license_public_key=os.getenv("DECK_LICENSE_PUBLIC_KEY") or DEFAULT_PUBLIC_KEY,
        polar_organization_id=os.getenv("POLAR_ORGANIZATION_ID", ""),
        polar_benefit_id=os.getenv("POLAR_BENEFIT_ID", ""),
    )
