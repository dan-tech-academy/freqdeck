import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy
from freqtrade.templates.sample_strategy import SampleStrategy as UpstreamSampleStrategy


class DeckProtection:
    @property
    def protections(self):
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
    pass


class EmaCross(DeckProtection, IStrategy):  # type: ignore[override]
    INTERFACE_VERSION = 3
    timeframe = "15m"
    startup_candle_count = 60
    stoploss = -0.04
    minimal_roi = {"0": 0.03, "120": 0.01}

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["fast"] = ta.EMA(dataframe, timeperiod=12)
        dataframe["slow"] = ta.EMA(dataframe, timeperiod=26)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        fast, slow = dataframe["fast"], dataframe["slow"]
        dataframe.loc[
            (fast > slow) & (fast.shift() <= slow.shift()) & (dataframe["volume"] > 0), "enter_long"
        ] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (dataframe["fast"] < dataframe["slow"]) & (dataframe["volume"] > 0), "exit_long"
        ] = 1
        return dataframe


class RsiRecovery(DeckProtection, IStrategy):  # type: ignore[override]
    INTERFACE_VERSION = 3
    timeframe = "15m"
    startup_candle_count = 60
    stoploss = -0.05
    minimal_roi = {"0": 0.035, "120": 0.015}

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        rsi = dataframe["rsi"]
        dataframe.loc[
            (rsi > 30) & (rsi.shift() <= 30) & (dataframe["volume"] > 0), "enter_long"
        ] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[(dataframe["rsi"] > 65) & (dataframe["volume"] > 0), "exit_long"] = 1
        return dataframe
