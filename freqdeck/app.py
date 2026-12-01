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

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.sessions import SessionMiddleware

from .monitor import monitor
from .performance import PerformanceAPI, format_number
from .settings import EXCHANGES, STRATEGIES, Settings, check_exchange_pairs, update_trading
from .storage import read_config, write_config
from .telegram import TelegramError, detect_chats, send_message, telegram_call


PACKAGE = Path(__file__).parent
templates = Jinja2Templates(directory=PACKAGE / "templates")
TELEGRAM_TEST = "FreqDeck is connected. This is a test notification."
TRADE_API = "http://trade:8080/api/v1"


def same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


async def client_address(request: Request, proxy_host: str | None) -> str:
    peer = request.client.host if request.client else "unknown"
    forwarded = request.headers.getlist("x-forwarded-for")
    if not proxy_host or len(forwarded) != 1:
        return peer
    try:
        forwarded_ip = ip_address(forwarded[0])
        proxy_addresses = await asyncio.get_running_loop().getaddrinfo(proxy_host, None)
        if ip_address(peer) in {ip_address(address[4][0]) for address in proxy_addresses}:
            return str(forwarded_ip)
    except (ValueError, socket.gaierror):
        pass
    return peer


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
    admin_password: str,
    api_password: str,
    backtest_url: str,
    tls: bool,
    monitor_enabled: bool = True,
    proxy_host: str | None = None,
) -> FastAPI:
    config_file = data_dir / "settings.enc"
    login_failures: dict[str, tuple[int, float]] = {}
    settings_lock = asyncio.Lock()

    def get_settings():
        return Settings.model_validate(read_config(config_file, encryption_key) or {})

    def save_settings(settings: Settings):
        backtest_file = backtest_dir / "settings.enc"
        backtest = settings.backtest_settings()
        previous = read_config(backtest_file, backtest_key)
        if previous is None or previous.get("revision") != backtest["revision"]:
            write_config(backtest_file, backtest_key, backtest)
        write_config(config_file, encryption_key, settings.model_dump(mode="json"))

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=6, trust_env=False) as client:
            app.state.http = client
            task = (
                asyncio.create_task(
                    monitor(
                        client,
                        get_settings,
                        TRADE_API,
                        api_password,
                        data_dir / "monitor.json",
                    )
                )
                if monitor_enabled
                else None
            )
            try:
                yield
            finally:
                if task is not None:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware, secret_key=session_key, https_only=tls, path="/setup", max_age=28800
    )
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
            {"csrf": request.session["csrf"], "backtest_url": backtest_url, "tls": tls, **context},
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

    @app.get("/setup/")
    async def index(request: Request):
        return redirect("trading" if signed_in(request) else "login")

    @app.get("/setup/login")
    async def login(request: Request):
        return redirect("trading") if signed_in(request) else render(request, "login")

    @app.post("/setup/login")
    async def authenticate(request: Request):
        values = await form(request)
        address = await client_address(request, proxy_host)
        now = time.monotonic()
        failures, expires = login_failures.get(address, (0, now))
        if now >= expires:
            failures, expires = 0, now + 60
        if failures >= 5:
            return render(
                request, "login", 429, error="Too many attempts. Try again in one minute."
            )
        if not same(values.get("password", ""), admin_password):
            if len(login_failures) >= 4096:
                stale = [key for key, (_, deadline) in login_failures.items() if deadline <= now]
                for key in stale:
                    del login_failures[key]
                if len(login_failures) >= 4096 and address not in login_failures:
                    del login_failures[next(iter(login_failures))]
            login_failures[address] = (failures + 1, expires)
            return render(request, "login", 401, error="Incorrect admin password.")
        login_failures.pop(address, None)
        request.session.clear()
        request.session.update(authenticated=True, csrf=secrets.token_urlsafe(32))
        return redirect("trading")

    @app.post("/setup/logout")
    async def logout(request: Request):
        await form(request)
        request.session.clear()
        return redirect("login")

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
        current = get_settings()
        try:
            updated = update_trading(current, values)
            markets_checked = await asyncio.to_thread(check_exchange_pairs, updated)
            async with settings_lock:
                current = get_settings()
                save_settings(update_trading(current, values))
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
                    "mode",
                )
                if key in values
            }
            return trading_page(request, current, 422, error=validation_error(exc), values=safe)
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
            enabled=bool(current.telegram_token),
            chat_id=current.telegram_chat_id,
            saved=request.query_params.get("saved") in {"1", "unverified"},
            pairs_unverified=request.query_params.get("saved") == "unverified",
        )

    @app.post("/setup/telegram")
    async def save_telegram(request: Request):
        if not signed_in(request):
            return redirect("login")
        values = await form(request)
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
                current = get_settings()
                save_settings(Settings.model_validate(current.model_dump() | changes))
        except (ValueError, TelegramError) as exc:
            return render(
                request,
                "telegram",
                422,
                configured=True,
                enabled=bool(current.telegram_token),
                chat_id=chat_id,
                error=str(exc) if isinstance(exc, TelegramError) else validation_error(exc),
            )
        return redirect("ready")

    @app.post("/setup/telegram/{action}")
    async def telegram_action(request: Request, action: str):
        if not signed_in(request):
            raise HTTPException(401)
        if action not in {"detect", "test"}:
            raise HTTPException(404)
        values = await form(request)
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

    @app.get("/setup/ready")
    async def ready(request: Request):
        if not signed_in(request):
            return redirect("login")
        current = get_settings()
        if not current.revision:
            return redirect("trading")
        return render(
            request,
            "ready",
            dry_run=current.dry_run,
            exchange=EXCHANGES[current.exchange],
            strategy=STRATEGIES[current.strategy][0],
            pairs=current.pairs,
            telegram=bool(current.telegram_token),
        )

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
    return create_app(
        data_dir=Path("/var/lib/freqdeck"),
        encryption_key=os.environ["DECK_ENCRYPTION_KEY"],
        backtest_dir=Path("/var/lib/freqdeck-backtest"),
        backtest_key=os.environ["BT_ENCRYPTION_KEY"],
        session_key=os.environ["DECK_SESSION_KEY"],
        admin_password=os.environ["DECK_ADMIN_PASSWORD"],
        api_password=os.environ["FT_API_PASSWORD"],
        backtest_url=os.environ["BACKTEST_URL"],
        tls=os.environ["DECK_TLS"] == "true",
        proxy_host="proxy",
    )
