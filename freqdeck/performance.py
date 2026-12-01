import asyncio
import math
from datetime import date
from itertools import accumulate, pairwise

import httpx
from pydantic import BaseModel, FiniteFloat, TypeAdapter


PAGE_SIZE = 10
SCAN_SIZE = 200
DAYS = 30


class Profit(BaseModel):
    profit_all_coin: float | None
    profit_all_percent: float | None
    closed_trade_count: int
    winrate: float
    max_drawdown: float
    profit_factor: float | None = None


class PairPerformance(BaseModel):
    pair: str
    count: int
    profit_abs: float
    profit_pct: float


class Day(BaseModel):
    date: date
    abs_profit: FiniteFloat
    trade_count: int


class Daily(BaseModel):
    data: list[Day]
    stake_currency: str


class Trade(BaseModel):
    trade_id: int
    pair: str
    open_date: str
    close_date: str | None = None
    close_profit_abs: float | None = None
    close_profit_pct: float | None = None
    profit_ratio: float | None = None
    total_profit_abs: float | None = None
    total_profit_ratio: float | None = None


class TradePage(BaseModel):
    trades: list[Trade]
    total_trades: int


class BotConfig(BaseModel):
    dry_run: bool


class TradeCount(BaseModel):
    current: int


PAIR_ROWS = TypeAdapter(list[PairPerformance])
OPEN_TRADES = TypeAdapter(list[Trade])


def format_number(value: float | None, unit: str = "", *, signed: bool = False) -> str:
    if value is None or not math.isfinite(value):
        return "—"
    value = round(value, 2)
    number = f"{value:+,.2f}" if signed and value else f"{value:,.2f}"
    return f"{number}{unit}"


def format_time(value: str | None) -> str:
    return value[:16].replace("T", " ") if value else "—"


def _ratio_percent(value: float | None) -> float | None:
    return None if value is None else value * 100


def _trade_row(trade: Trade, *, is_open: bool) -> dict:
    amount = trade.total_profit_abs if is_open else trade.close_profit_abs
    percent = _ratio_percent(trade.total_profit_ratio) if is_open else trade.close_profit_pct
    if not is_open and percent is None:
        percent = _ratio_percent(trade.profit_ratio)
    return {
        "id": trade.trade_id,
        "pair": trade.pair,
        "opened": format_time(trade.open_date),
        "closed": format_time(trade.close_date),
        "state": "Open" if is_open else "Closed",
        "amount": amount,
        "percent": percent,
    }


def _matches(trade: Trade, pair: str, outcome: str) -> bool:
    if pair and trade.pair != pair:
        return False
    if not outcome:
        return True
    amount = trade.close_profit_abs
    return amount is not None and (amount > 0 if outcome == "win" else amount < 0)


def _monotone_path(points: list[tuple[float, float]]) -> str:
    pairs = list(pairwise(points))
    widths = [right[0] - left[0] for left, right in pairs]
    slopes = [
        (right[1] - left[1]) / width for (left, right), width in zip(pairs, widths, strict=True)
    ]
    tangents = [slopes[0]]
    # Steffen's monotone tangents flatten extrema and limit each segment to its data range.
    for (h0, h1), (s0, s1) in zip(pairwise(widths), pairwise(slopes), strict=True):
        weighted = (s0 * h1 + s1 * h0) / (h0 + h1)
        tangent = 0.0
        if s0 * s1 > 0:
            tangent = math.copysign(min(2 * abs(s0), 2 * abs(s1), abs(weighted)), s0)
        tangents.append(tangent)
    tangents.append(slopes[-1])
    if len(slopes) > 1:
        tangents[0] = (3 * slopes[0] - tangents[1]) / 2
        tangents[-1] = (3 * slopes[-1] - tangents[-2]) / 2

    start_x, start_y = points[0]
    commands = [f"M {start_x},{start_y}"]
    for ((x0, y0), (x1, y1)), (t0, t1), width in zip(
        pairs, pairwise(tangents), widths, strict=True
    ):
        dx = width / 3
        commands.append(
            f"C {x0 + dx:.6f},{y0 + t0 * dx:.6f} {x1 - dx:.6f},{y1 - t1 * dx:.6f} {x1},{y1}"
        )
    return " ".join(commands)


def _chart(values: list[float]) -> dict:
    width, height = 520, 150
    high, low = max(0, *values), min(0, *values)
    padding = ((high - low) or 1) * 0.08
    high, low = high + padding, low - padding
    slot = width / len(values)

    def y(value):
        return round((high - value) / (high - low) * height, 2)

    zero = y(0)
    points = [(round((i + 0.5) * slot, 2), y(value)) for i, value in enumerate(values)]
    return {
        "latest": points[-1],
        "line": _monotone_path([(0, points[0][1]), *points]),
        "bars": [
            (round(x - slot * 0.33, 2), min(py, zero), abs(py - zero), value)
            for (x, py), value in zip(points, values, strict=True)
        ],
        "bar_width": round(slot * 0.66, 2),
    }


class PerformanceAPI:
    def __init__(self, client: httpx.AsyncClient, base_url: str, password: str):
        """Use the manager's HTTP client to access the trading bot."""
        self.client = client
        self.base_url = base_url
        self.auth = ("freqdeck", password)

    async def get(self, path: str, **params):
        """Fetch JSON from a trading bot endpoint with manager credentials."""
        response = await self.client.get(f"{self.base_url}/{path}", params=params, auth=self.auth)
        response.raise_for_status()
        return response.json()

    async def open_count(self) -> int | None:
        """Return the open trade count when the bot reports it."""
        try:
            return TradeCount.model_validate(await self.get("count")).current
        except (httpx.HTTPError, ValueError):
            # Freqtrade rejects /count while the bot is stopped.
            return None

    async def trades(self, offset: int, limit: int) -> TradePage:
        """Fetch one page of closed trades, newest close first."""
        return TradePage.model_validate(
            await self.get("trades", offset=offset, limit=limit, order_by_id="false")
        )

    async def history(self, page: int, pair: str, outcome: str) -> tuple[list[Trade], bool, int]:
        """Return a page of matching closed trades, its next-page flag, and its page number."""
        skip = (page - 1) * PAGE_SIZE
        if not pair and not outcome:
            result = await self.trades(skip, PAGE_SIZE)
            last = max(1, math.ceil(result.total_trades / PAGE_SIZE))
            if page > last:
                page = last
                skip = (page - 1) * PAGE_SIZE
                result = await self.trades(skip, PAGE_SIZE)
            return result.trades, skip + len(result.trades) < result.total_trades, page

        # The upstream /trades endpoint only filters by open/closed.
        offset, matched = 0, 0
        rows: list[Trade] = []
        while True:
            result = await self.trades(offset, SCAN_SIZE)
            for trade in result.trades:
                if _matches(trade, pair, outcome):
                    matched += 1
                    if matched > skip:
                        rows.append(trade)
                        if len(rows) > PAGE_SIZE:
                            return rows[:PAGE_SIZE], True, page
            offset += len(result.trades)
            if not result.trades or offset >= result.total_trades:
                return rows, False, page

    async def report(self, page: int, pair: str, outcome: str) -> dict:
        """Fetch and assemble the performance report for the requested history page."""
        async with asyncio.timeout(15):
            (
                profit_data,
                daily_data,
                pairs_data,
                open_data,
                config_data,
                count,
                history,
            ) = await asyncio.gather(
                self.get("profit"),
                self.get("daily", timescale=DAYS),
                self.get("performance"),
                self.get("status"),
                self.get("show_config"),
                self.open_count(),
                self.history(page, pair, outcome),
            )
        profit = Profit.model_validate(profit_data)
        daily = Daily.model_validate(daily_data)
        pairs = PAIR_ROWS.validate_python(pairs_data)
        open_trades = OPEN_TRADES.validate_python(open_data)
        config = BotConfig.model_validate(config_data)
        closed, has_next, page = history
        options = {row.pair for row in [*pairs, *open_trades]}
        if pair:
            options.add(pair)
        days = sorted(daily.data, key=lambda day: day.date)
        charts = {}
        if any(day.trade_count for day in days):
            values = [day.abs_profit for day in days]
            cumulative = list(accumulate(values, initial=0))
            charts = {
                "cumulative": _chart(cumulative),
                "daily": _chart(values),
                "sum": cumulative[-1],
                "dates": [day.date.isoformat() for day in days],
                "start": days[0].date.isoformat(),
                "end": days[-1].date.isoformat(),
            }
        rows = (
            [
                _trade_row(trade, is_open=True)
                for trade in open_trades
                if not pair or trade.pair == pair
            ]
            if page == 1 and not outcome
            else []
        )
        rows.extend(_trade_row(trade, is_open=False) for trade in closed)
        return {
            "profit": profit,
            "pairs": pairs,
            "open_count": len(open_trades) if count is None else count,
            "dry_run": config.dry_run,
            "currency": daily.stake_currency,
            "charts": charts,
            "rows": rows,
            "pair_options": sorted(options),
            "page": page,
            "has_next": has_next,
        }
