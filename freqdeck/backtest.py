from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from uuid import UUID

import httpx

from .bot import BACKTEST_API
from .settings import TIMEFRAME, Settings


LOOKBACKS = (7, 30, 90)
UNAVAILABLE = "Backtest service is starting or unavailable. Try again shortly."


@dataclass(frozen=True)
class Result:
    profit: float
    profit_pct: float
    win_rate: float
    trades: int
    drawdown: float
    verdict: str


@dataclass
class BacktestRun:
    settings: Settings
    days: int
    timerange: str
    download_range: str
    phase: str = "backtest"
    job_id: str = ""
    error: str = ""
    missing_data: bool = False
    result: Result | None = None

    @classmethod
    def create(cls, settings: Settings, days: int):
        end = datetime.now(UTC).date()
        start = end - timedelta(days=days)
        warmup = start - timedelta(days=7)
        return cls(settings, days, f"{start:%Y%m%d}-{end:%Y%m%d}", f"{warmup:%Y%m%d}-")

    def matches(self, settings: Settings) -> bool:
        return (self.settings.profile_id, self.settings.revision) == (
            settings.profile_id,
            settings.revision,
        )

    @property
    def running(self) -> bool:
        return not (self.error or self.result)

    def fail(self, message: str, *, missing_data: bool = False) -> None:
        self.error = message
        self.missing_data = missing_data


class BacktestAPI:
    def __init__(self, client: httpx.AsyncClient, api_password: str):
        self.client = client
        self.auth = ("freqdeck", api_password)

    async def request(self, path: str, payload: dict | None = None) -> dict:
        url = f"{BACKTEST_API}/{path}"
        response = (
            await self.client.get(url, auth=self.auth)
            if payload is None
            else await self.client.post(url, auth=self.auth, json=payload)
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid backtest response")
        return data

    async def ensure_current(self, settings: Settings) -> bool:
        config = await self.request("show_config")
        return config.get("bot_name") == settings.backtest_name

    async def start(self, run: BacktestRun, *, download: bool = False) -> None:
        try:
            if not await self.ensure_current(run.settings):
                run.fail("Backtest is loading this profile's settings. Try again shortly.")
                return
            if download:
                await self.start_download(run, prepend=True)
            else:
                await self.start_simulation(run)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {400, 409, 422}:
                run.fail(
                    "Could not start this job. Check for a running job in FreqUI and try again."
                )
            else:
                run.fail(UNAVAILABLE)
        except (httpx.HTTPError, ValueError, KeyError):
            run.fail(UNAVAILABLE)

    async def start_download(self, run: BacktestRun, *, prepend: bool) -> None:
        data = await self.request(
            "download_data",
            {
                "exchange": run.settings.exchange,
                "pairs": run.settings.pairs.split(", "),
                "timeframes": [TIMEFRAME],
                "timerange": run.download_range,
                "prepend_data": prepend,
            },
        )
        run.job_id = str(UUID(str(data["job_id"])))
        run.phase = "prepend" if prepend else "download"

    async def start_simulation(self, run: BacktestRun) -> None:
        await self.request(
            "backtest",
            {
                "strategy": run.settings.strategy,
                "timeframe": TIMEFRAME,
                "timerange": run.timerange,
                "stake_amount": str(run.settings.stake),
                "max_open_trades": run.settings.max_open_trades,
                "enable_protections": True,
                "backtest_cache": "none",
            },
        )
        run.phase = "backtest"

    async def poll(self, run: BacktestRun) -> None:
        try:
            if not await self.ensure_current(run.settings):
                run.fail("The backtest service changed settings. Run a new backtest.")
                return
            if run.phase != "backtest":
                await self.poll_download(run)
            else:
                data = await self.request("backtest")
                if not data.get("running"):
                    self.complete(run, data)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, OverflowError):
            run.fail("The backtest job could not be read. Try a new run or check FreqUI.")

    async def poll_download(self, run: BacktestRun) -> None:
        job = await self.request(f"background/{run.job_id}")
        status = job["status"]
        if status in {"pending", "running"} or job.get("running"):
            return
        if status == "success" and run.phase == "prepend":
            await self.start_download(run, prepend=False)
        elif status == "success":
            response = await self.client.delete(f"{BACKTEST_API}/backtest", auth=self.auth)
            response.raise_for_status()
            await self.start_simulation(run)
        else:
            run.fail(
                "Could not download historical candles. Check exchange access and try again.",
                missing_data=True,
            )

    @staticmethod
    def complete(run: BacktestRun, data: dict) -> None:
        if data.get("status") == "error":
            detail = str(data.get("status_msg", "")).lower()
            if any(text in detail for text in ("no data", "no history", "data not loaded")):
                run.fail(
                    "Not enough historical candles. Download market data and retry.",
                    missing_data=True,
                )
            else:
                run.fail("The backtest failed. Check the backtest service logs or open FreqUI.")
            return
        if data.get("status") != "ended":
            run.fail("No backtest result is available. Start a new run.")
            return
        stats = data["backtest_result"]["strategy"][run.settings.strategy]
        if set(stats["pairlist"]) != set(run.settings.pairs.split(", ")):
            run.fail("Candle data is missing for one or more selected pairs.", missing_data=True)
            return
        start, end = (
            datetime.strptime(date, "%Y%m%d").replace(tzinfo=UTC)
            for date in run.timerange.split("-")
        )
        if (
            stats["backtest_start_ts"] != start.timestamp() * 1000
            or stats["backtest_end_ts"] < (end - timedelta(minutes=15)).timestamp() * 1000
            or stats["backtest_end_ts"] > end.timestamp() * 1000
        ):
            run.fail("Historical candles do not cover the selected window.", missing_data=True)
            return
        profit, profit_ratio, win_rate, drawdown = (
            float(stats[key])
            for key in ("profit_total_abs", "profit_total", "winrate", "max_drawdown_account")
        )
        trades = int(stats["total_trades"])
        if not all(map(isfinite, (profit, profit_ratio, win_rate, drawdown))):
            raise ValueError("Invalid backtest metrics")
        warnings = []
        if not trades:
            warnings.append("No trades completed.")
        if profit < 0:
            warnings.append("The strategy lost money in this period.")
        if drawdown * 100 > float(run.settings.max_drawdown):
            warnings.append(f"Drawdown exceeded the {run.settings.max_drawdown}% limit.")
        verdict = (
            " ".join(warnings) or "No warning flags in this run. Test in dry-run before going live."
        )
        run.result = Result(
            profit, profit_ratio * 100, win_rate * 100, trades, drawdown * 100, verdict
        )
