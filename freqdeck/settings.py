import hashlib
import json
import re
import uuid
from decimal import Decimal

import ccxt
from pydantic import BaseModel, Field, field_validator, model_validator


EXCHANGES = {"binance": "Binance", "okx": "OKX", "bybit": "Bybit"}
PRO_STRATEGIES = {
    "MacdTrend": ("MACD Trend", "Follows a MACD crossover above the 200-period EMA."),
    "BollingerMeanReversion": (
        "Bollinger Mean Reversion",
        "Looks for a rebound after an oversold close below the lower Bollinger Band.",
    ),
    "AtrBreakout": (
        "ATR Breakout",
        "Trades a Donchian channel breakout when ATR confirms enough volatility.",
    ),
}
STRATEGIES = {
    "SampleStrategy": ("Freqtrade sample", "The example strategy shipped by upstream Freqtrade."),
    "EmaCross": (
        "EMA crossover",
        "Follows trends when the 12-period EMA crosses the 26-period EMA.",
    ),
    "RsiRecovery": (
        "RSI recovery",
        "Looks for a rebound after the 14-period RSI leaves oversold territory.",
    ),
} | PRO_STRATEGIES
TIMEFRAME = "15m"


class ProStrategyRequired(ValueError):
    pass


class Settings(BaseModel):
    """Store the wizard's trading and notification configuration."""

    exchange: str = "binance"
    api_key: str = Field(default="", max_length=512)
    api_secret: str = Field(default="", max_length=512)
    passphrase: str = Field(default="", max_length=512)
    pairs: str = "BTC/USDT, ETH/USDT"
    strategy: str = "EmaCross"
    stake: Decimal = Field(default=Decimal(50), gt=0, le=100_000, decimal_places=2)
    max_open_trades: int = Field(default=3, ge=1, le=10)
    max_drawdown: Decimal = Field(default=Decimal(10), ge=1, le=50, decimal_places=2)
    cooldown_minutes: int = Field(default=30, ge=0, le=1440)
    stoploss_guard_limit: int = Field(default=3, ge=0, le=20)
    daily_loss_cap: Decimal = Field(default=Decimal(5), ge=0, le=50, decimal_places=2)
    dry_run: bool = True
    telegram_token: str = Field(default="", max_length=128)
    telegram_chat_id: str = Field(default="", max_length=20)
    revision: str = ""
    profile_id: str = Field(default="default", pattern=r"^(default|[0-9a-f]{32})$")

    @field_validator("pairs")
    @classmethod
    def validate_pairs(cls, value: str) -> str:
        """Normalize and validate the shape of the spot pair list."""
        pairs = list(dict.fromkeys(p.strip().upper() for p in value.split(",")))
        if not 1 <= len(pairs) <= 10 or not all(
            re.fullmatch(r"[A-Z0-9]{1,20}/USDT", p) for p in pairs
        ):
            raise ValueError("Enter 1 to 10 comma-separated spot pairs ending in /USDT.")
        return ", ".join(pairs)

    @model_validator(mode="after")
    def validate_settings(self):
        """Check exchange support, live credentials, and Telegram settings."""
        if self.exchange not in EXCHANGES or self.strategy not in STRATEGIES:
            raise ValueError("Select a supported exchange and bundled strategy.")
        if not self.dry_run and not (
            self.api_key and self.api_secret and (self.exchange != "okx" or self.passphrase)
        ):
            raise ValueError("Live mode requires an API key and secret, plus a passphrase on OKX.")
        if bool(self.telegram_token) != bool(self.telegram_chat_id):
            raise ValueError("Telegram requires both a token and a chat ID.")
        if self.telegram_token and not re.fullmatch(
            r"\d+:[A-Za-z0-9_-]{20,100}", self.telegram_token
        ):
            raise ValueError("Enter a valid BotFather token.")
        if self.telegram_chat_id and not re.fullmatch(r"-?[1-9]\d{0,18}", self.telegram_chat_id):
            raise ValueError("Enter a valid numeric Telegram chat ID.")
        return self

    @property
    def bot_name(self) -> str:
        """Return the bot name shown in FreqUI and checked by the monitor."""
        mode = "dry-run" if self.dry_run else "LIVE"
        suffix = f" | {self.revision[:12]}" if self.revision else ""
        return f"FreqDeck | {EXCHANGES[self.exchange]} | {mode}{suffix}"

    def backtest_settings(self) -> dict:
        """Return sanitized settings with a revision derived from the backtest config."""
        data = self.model_dump(
            mode="json", exclude={"profile_id", "revision", "daily_loss_cap"}
        ) | {
            "dry_run": True,
            "api_key": "",
            "api_secret": "",
            "passphrase": "",
            "telegram_token": "",
            "telegram_chat_id": "",
        }
        relevant = self.config(api_password="", api_jwt="", ws_token="", backtest=True)
        relevant.pop("bot_name")
        revision = hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()
        return data | {"revision": revision}

    @property
    def backtest_name(self) -> str:
        return f"FreqDeck Backtest | {self.backtest_settings()['revision'][:16]}"

    def protections(self) -> list[dict]:
        protections = [
            {
                "method": "MaxDrawdown",
                "calculation_mode": "equity",
                "lookback_period": 7 * 24 * 60,
                "trade_limit": 1,
                "stop_duration": 24 * 60,
                "max_allowed_drawdown": float(self.max_drawdown) / 100,
            }
        ]
        if self.cooldown_minutes:
            protections.append({"method": "CooldownPeriod", "stop_duration": self.cooldown_minutes})
        if self.stoploss_guard_limit:
            protections.append(
                {
                    "method": "StoplossGuard",
                    "lookback_period": 24 * 60,
                    "trade_limit": self.stoploss_guard_limit,
                    "stop_duration": 60,
                    "only_per_pair": False,
                }
            )
        return protections

    def config(
        self, *, api_password: str, api_jwt: str, ws_token: str, backtest: bool = False
    ) -> dict:
        """Generate the native Freqtrade config for trading or backtesting."""
        dry_run = self.dry_run or backtest
        config = {
            "dry_run": dry_run,
            "dry_run_wallet": max(1000, float(self.stake) * self.max_open_trades * 2),
            "trading_mode": "spot",
            "stake_currency": "USDT",
            "stake_amount": float(self.stake),
            "tradable_balance_ratio": 0.99,
            "max_open_trades": self.max_open_trades,
            "strategy": self.strategy,
            "strategy_path": "/opt/deck-strategies",
            "timeframe": TIMEFRAME,
            "exchange": {
                "name": self.exchange,
                "key": "" if dry_run else self.api_key,
                "secret": "" if dry_run else self.api_secret,
                "password": "" if dry_run else self.passphrase,
                "enable_ws": False,
                "pair_whitelist": self.pairs.split(", "),
                "pair_blacklist": [],
            },
            "pairlists": [{"method": "StaticPairList"}],
            "entry_pricing": {"price_side": "same", "use_order_book": True, "order_book_top": 1},
            "exit_pricing": {"price_side": "same", "use_order_book": True, "order_book_top": 1},
            "freqdeck_max_drawdown": float(self.max_drawdown) / 100,
            "freqdeck_protections": self.protections(),
            "bot_name": f"FreqDeck Backtest | {self.revision[:16]}" if backtest else self.bot_name,
            "api_server": {
                "enabled": True,
                "listen_ip_address": "0.0.0.0",  # noqa: S104
                "listen_port": 8080,
                "username": "freqdeck",
                "password": api_password,
                "jwt_secret_key": api_jwt,
                "ws_token": ws_token,
                "enable_openapi": False,
            },
        }
        if not backtest:
            db_name = f"{self.exchange}.{'dryrun' if dry_run else 'live'}.sqlite"
            if self.profile_id != "default":
                db_name = f"tradesv3-{self.profile_id}.sqlite"
            config.update(
                initial_state="stopped",
                db_url=f"sqlite:////freqtrade/user_data/{db_name}",
                telegram={
                    "enabled": bool(self.telegram_token),
                    "token": self.telegram_token,
                    "chat_id": self.telegram_chat_id,
                    "authorized_users": ([self.telegram_chat_id]),
                },
            )
        return config


def update_trading(current: Settings, values: dict, *, pro: bool = False) -> Settings:
    """Validate submitted trading options while preserving applicable saved credentials."""
    exchange = values.get("exchange", "")
    if values.get("strategy") in PRO_STRATEGIES and not pro:
        raise ProStrategyRequired("This strategy requires FreqDeck Pro.")
    if values.get("mode") not in ("dry", "live"):
        raise ValueError("Select dry-run or live mode.")
    dry_run = values.get("mode") != "live"
    if not dry_run and values.get("confirmation") != "LIVE":
        raise ValueError("Type LIVE to confirm real-money trading.")

    fields = {
        key: values.get(key, "")
        for key in ("pairs", "strategy", "stake", "max_open_trades", "max_drawdown")
    }
    fields.update(
        {
            key: values.get(key, getattr(current, key))
            for key in ("cooldown_minutes", "stoploss_guard_limit", "daily_loss_cap")
        }
    )
    for key in ("api_key", "api_secret", "passphrase"):
        fields[key] = values.get(key, "").strip() or (
            getattr(current, key) if current.exchange == exchange else ""
        )
    return Settings.model_validate(
        current.model_dump()
        | fields
        | {"exchange": exchange, "dry_run": dry_run, "revision": uuid.uuid4().hex}
    )


def check_exchange_pairs(settings: Settings) -> bool:
    """Reject unavailable spot pairs, or return False if markets cannot be loaded."""
    exchange = getattr(ccxt, settings.exchange)(
        {"timeout": 4000, "options": {"defaultType": "spot"}}
    )
    try:
        markets = exchange.load_markets()
    except ccxt.BaseError:
        return False
    unavailable = [
        pair
        for pair in settings.pairs.split(", ")
        if not markets.get(pair, {}).get("spot") or markets[pair].get("active") is False
    ]
    if unavailable:
        raise ValueError(
            f"Unavailable spot pairs on {EXCHANGES[settings.exchange]}: {', '.join(unavailable)}."
        )
    return True
