import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy
from freqtrade.templates.sample_strategy import SampleStrategy as UpstreamSampleStrategy


class DeckProtection:
    """Apply FreqDeck's drawdown limit to a strategy."""

    @property
    def protections(self):
        """Return the native Freqtrade drawdown protection settings."""
        return [
            {
                "method": "MaxDrawdown",
                "calculation_mode": "equity",
                "lookback_period": 7 * 24 * 60,
                "trade_limit": 1,
                "stop_duration": 24 * 60,
                "max_allowed_drawdown": self.config["freqdeck_max_drawdown"],
            }
        ]


class SampleStrategy(DeckProtection, UpstreamSampleStrategy):  # type: ignore[override]
    """Run the upstream sample strategy with FreqDeck's drawdown protection."""


class EmaCross(DeckProtection, IStrategy):  # type: ignore[override]
    """Follow the trend of the fast and slow exponential moving averages."""

    INTERFACE_VERSION = 3
    timeframe = "15m"
    startup_candle_count = 60
    stoploss = -0.04
    minimal_roi = {"0": 0.03, "120": 0.01}

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Calculate the 12- and 26-period exponential moving averages."""
        dataframe["fast"] = ta.EMA(dataframe, timeperiod=12)
        dataframe["slow"] = ta.EMA(dataframe, timeperiod=26)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Enter when the fast EMA crosses above the slow EMA on positive volume."""
        fast, slow = dataframe["fast"], dataframe["slow"]
        dataframe.loc[
            (fast > slow) & (fast.shift() <= slow.shift()) & (dataframe["volume"] > 0), "enter_long"
        ] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Exit when the fast EMA is below the slow EMA on positive volume."""
        dataframe.loc[
            (dataframe["fast"] < dataframe["slow"]) & (dataframe["volume"] > 0), "exit_long"
        ] = 1
        return dataframe


class RsiRecovery(DeckProtection, IStrategy):  # type: ignore[override]
    """Look for a rebound after an oversold RSI reading."""

    INTERFACE_VERSION = 3
    timeframe = "15m"
    startup_candle_count = 60
    stoploss = -0.05
    minimal_roi = {"0": 0.035, "120": 0.015}

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Calculate the 14-period relative strength index."""
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Enter when the RSI crosses above 30 on positive volume."""
        rsi = dataframe["rsi"]
        dataframe.loc[
            (rsi > 30) & (rsi.shift() <= 30) & (dataframe["volume"] > 0), "enter_long"
        ] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """Exit when the RSI rises above 65 on positive volume."""
        dataframe.loc[(dataframe["rsi"] > 65) & (dataframe["volume"] > 0), "exit_long"] = 1
        return dataframe
