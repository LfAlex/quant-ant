"""票 79：A 层突破/区间族（S20/S34/S38）因子、配置与 donchian 离场测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.factor.engine import FactorData
from quant.factor.factors.war_breakout import (
    s20_box_breakout,
    s34_box_reversion,
    s38_turtle_20_10,
)
from quant.strategy.config import load_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config

_BREAKOUT_NAMES = ["S20箱体突破", "S34箱体低吸", "S38海龟20_10"]


def _frame(values: list[float], name: str = "600000.SH") -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=len(values), freq="B")
    return pd.DataFrame({name: values}, index=dates, dtype=float)


def _oscillation(rows: int) -> tuple[list[float], list[float], list[float], list[float]]:
    """每 20 日触一次上下轨的横盘序列（与 box_state 测试同构）。"""
    highs, lows, closes, volumes = [], [], [], []
    for i in range(rows):
        if i % 20 == 0:
            highs.append(10.5)
            lows.append(9.5)
        else:
            highs.append(10.005)
            lows.append(9.995)
        closes.append(10.0)
        volumes.append(1000.0)
    return highs, lows, closes, volumes


def _box_data(
    rows: int = 162,
    *,
    last: tuple[float, float, float, float] | None = None,
) -> FactorData:
    highs, lows, closes, volumes = _oscillation(rows)
    if last is not None:
        highs[-1], lows[-1], closes[-1], volumes[-1] = last
    close = _frame(closes)
    return FactorData(
        hfq_close=close,
        hfq_high=_frame(highs),
        hfq_low=_frame(lows),
        volume=_frame(volumes),
        raw_close=close,
        raw_high=_frame(highs),
        raw_low=_frame(lows),
    )


def test_s20_box_breakout_requires_volume_and_band():
    # 收盘 12.0 放量 3 倍：箱体成立 + 突破上轨 + BW 压缩 + 情绪非退潮
    data = _box_data(last=(12.1, 11.9, 12.0, 3000.0))

    result = s20_box_breakout(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[-2, 0] == 0.0
    assert np.isnan(result.iloc[30, 0])


def test_s20_rejects_weak_breakout_without_volume():
    data = _box_data(last=(12.1, 11.9, 12.0, 1000.0))

    result = s20_box_breakout(data, {})

    assert result.iloc[-1, 0] == 0.0


def test_s20_rejects_false_breakout_inside_band():
    # 收盘仅小幅高于上轨，未达到 0.5×ATR 的突破幅度
    data = _box_data(last=(10.06, 9.98, 10.04, 3000.0))

    result = s20_box_breakout(data, {})

    assert result.iloc[-1, 0] == 0.0


def test_s34_box_reversion_touches_lower_rail_with_shrink():
    data = _box_data(last=(10.0, 9.48, 9.98, 700.0))

    result = s34_box_reversion(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert np.isnan(result.iloc[30, 0])


def test_s34_requires_shrink_volume():
    data = _box_data(last=(10.0, 9.48, 9.98, 1000.0))

    result = s34_box_reversion(data, {})

    assert result.iloc[-1, 0] == 0.0


def test_s34_rejects_broken_lower_rail():
    data = _box_data(last=(10.0, 9.48, 9.30, 700.0))

    result = s34_box_reversion(data, {})

    assert result.iloc[-1, 0] == 0.0


def _turtle_data(closes: list[float], highs: list[float]) -> FactorData:
    return FactorData(hfq_close=_frame(closes), hfq_high=_frame(highs))


def test_s38_breaks_prior_20_day_high():
    closes = [10.0] * 24 + [10.5, 10.6]
    highs = [10.2] * 24 + [10.55, 10.65]
    data = _turtle_data(closes, highs)

    result = s38_turtle_20_10(data, {})

    assert result.iloc[24, 0] == 1.0
    assert result.iloc[23, 0] == 0.0
    assert np.isnan(result.iloc[10, 0])


def test_s38_ignores_inside_channel_close():
    closes = [10.0] * 24 + [10.1, 10.15]
    highs = [10.2] * 26
    data = _turtle_data(closes, highs)

    result = s38_turtle_20_10(data, {})

    assert result.iloc[24, 0] == 0.0


@pytest.mark.parametrize("name", _BREAKOUT_NAMES)
def test_factory_config_validates(name: str):
    config = load_strategy_config(FACTORY_CONFIGS[name])

    assert config.name == name
    assert config.exit_rules is not None
    assert config.filters.factor_min


def test_s38_config_uses_donchian_exit():
    config = load_strategy_config(FACTORY_CONFIGS["S38海龟20_10"])

    assert config.exit_rules is not None
    assert config.exit_rules.stop_loss_mode == "donchian_10"
    assert config.exit_rules.donchian_window == 10


def _run_donchian_backtest():
    dates = pd.bdate_range("2024-01-02", periods=50)
    symbols = ["600000.SH"]
    closes = []
    for index in range(len(dates)):
        if index <= 18:
            closes.append(10.0 + 0.1 * index)
        else:
            closes.append(11.8 - 0.25 * (index - 18))
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbols[0],
                "open": close,
                "high": close + 0.05,
                "low": close - 0.05,
                "close": close,
                "volume": 1_000_000.0,
            }
            for day, close in zip(dates, closes, strict=True)
        ]
    )
    benchmark = pd.Series(3000.0, index=dates)
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
        },
        index=pd.MultiIndex.from_product([dates, symbols], names=["trade_date", "symbol"]),
    )
    signal = pd.DataFrame(0.0, index=dates, columns=symbols)
    signal.iloc[18, 0] = 1.0
    strategy = ConfigurableStrategy(
        get_factory_config("S38海龟20_10"),
        factor_panels={"s38_turtle_20_10": signal},
        meta=meta,
    )
    return run_strategy_backtest(
        strategy,
        bars,
        benchmark,
        StrategyRunSettings(start=dates[0].date(), end=dates[-1].date()),
        rebalance="daily",
    )


def test_donchian_exit_closes_position_on_10_day_low():
    result = _run_donchian_backtest()

    sells = [trade for trade in result.trades if trade["side"] == "sell"]
    assert sells, "趋势反转后应触发 donchian 离场"
    assert sells[0]["exit_reason"] == "donchian_exit"
    assert result.exit_reasons.get("donchian_exit", 0) >= 1
    assert result.to_dict()["metrics"]["final_nav"] > 0


def test_donchian_config_does_not_require_pct_stop():
    rules = load_strategy_config(FACTORY_CONFIGS["S38海龟20_10"]).exit_rules

    assert rules is not None
    assert rules.stop_loss is None
    assert rules.take_profit_r is None
