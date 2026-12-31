"""票 80：A 层反转/背离/滤网族（S26/S27/S30/S33）因子与配置测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.factor.engine import FactorData
from quant.factor.factors.war_reversal import (
    _triple_screen,
    s26_oversold_rebound,
    s27_gap_reclaim,
    s30_triple_screen,
    s33_divergence,
)
from quant.strategy.config import load_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config

_REVERSAL_NAMES = ["S26超跌反弹", "S27缺口回踩", "S30三重滤网", "S33背离反转"]


def _frame(
    values: list[float], name: str = "600000.SH", periods: int | None = None
) -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-01", periods=periods or len(values))
    return pd.DataFrame({name: values}, index=dates, dtype=float)


def _s26_data(
    last_open: float = 14.2, last_close: float = 14.6, last_volume: float = 100.0
) -> FactorData:
    columns = [f"S{index}" for index in range(21)]
    dates = pd.bdate_range("2024-01-01", periods=300)
    closes = pd.DataFrame(10.0, index=dates, columns=columns)
    path = [20.0] * 280 + [20.0 - 0.3 * k for k in range(1, 20)] + [last_close]
    closes["S0"] = path
    opens = closes.shift(1).bfill()
    opens.iloc[-1, 0] = last_open
    volume = pd.DataFrame(1000.0, index=dates, columns=columns)
    volume.iloc[-1, 0] = last_volume
    return FactorData(hfq_close=closes, hfq_open=opens, volume=volume)


def test_s26_signal_on_oversold_bullish_shrink_bar():
    result = s26_oversold_rebound(_s26_data(), {})

    assert result.iloc[-1, 0] == 1.0
    assert not result.iloc[-1, 1:].eq(1.0).any()
    assert np.isnan(result.iloc[240, 0])  # 不足 250 个有效观测


def test_s26_requires_bullish_candle():
    result = s26_oversold_rebound(_s26_data(last_open=14.8), {})

    assert result.iloc[-1, 0] == 0.0


def test_s26_requires_volume_shrink():
    result = s26_oversold_rebound(_s26_data(last_volume=1000.0), {})

    assert result.iloc[-1, 0] == 0.0


def _s27_data(
    lows: list[float] | None = None,
    closes: list[float] | None = None,
    opens: list[float] | None = None,
) -> FactorData:
    rows = 30
    base_close = [10.0] * rows
    base_high = [10.2] * rows
    base_low = [9.8] * rows
    base_open = [10.0] * rows
    base_open[20], base_high[20], base_low[20], base_close[20] = 10.2, 11.0, 10.6, 10.9
    base_open[21], base_low[21], base_close[21] = 10.3, 10.3, 10.5
    return FactorData(
        hfq_close=_frame(closes or base_close),
        hfq_high=_frame(base_high),
        hfq_low=_frame(lows or base_low),
        hfq_open=_frame(opens or base_open),
    )


def test_s27_gap_reclaim_after_no_fill_pullback():
    result = s27_gap_reclaim(_s27_data(), {})

    assert result.iloc[21, 0] == 1.0
    assert result.iloc[20, 0] == 0.0
    assert np.isnan(result.iloc[5, 0])


def test_s27_rejects_filled_gap():
    lows = [9.8] * 30
    lows[20], lows[21] = 10.6, 10.0
    result = s27_gap_reclaim(_s27_data(lows=lows), {})

    assert result.iloc[21, 0] == 0.0


def test_s27_rejects_close_below_edge_before_reclaim():
    closes = [10.0] * 30
    closes[20], closes[21], closes[22] = 10.9, 10.1, 10.6
    lows = [9.8] * 30
    lows[20], lows[21], lows[22] = 10.6, 10.05, 10.25
    opens = [10.0] * 30
    opens[20], opens[21], opens[22] = 10.2, 10.5, 10.45
    result = s27_gap_reclaim(_s27_data(lows=lows, closes=closes, opens=opens), {})

    assert result.iloc[22, 0] == 0.0


def _s30_prices() -> list[float]:
    closes: list[float] = []
    for week in range(40):
        base = 10 + 0.02 * week * week
        closes.extend(base + 0.01 * day for day in range(5))
    peak = closes[-1]
    for _ in range(5):
        peak *= 0.985
        closes.append(peak)
    closes.extend([peak] * 10)
    return closes


def test_s30_triple_screen_on_pullback_in_weekly_uptrend():
    closes = _s30_prices()
    data = FactorData(hfq_close=_frame(closes, "S0"))

    result = s30_triple_screen(data, {})

    assert (result.eq(1.0)).any().any()
    assert np.isnan(result.iloc[50, 0])  # 周线 MACD 未完成 warmup


def test_triple_screen_composes_weekly_visibility_rows():
    hist = _frame([0.0, 1.0], "S0", periods=2)
    ones = _frame([1.0, 1.0], "S0", periods=2)
    dev = _frame([0.0, 0.0], "S0", periods=2)

    result = _triple_screen(hist, ones, dev, ones)

    # 周线值只在周五收盘后的下一行可见：前一行周线层为 0，信号必须为 0
    assert result.iloc[0, 0] == 0.0
    assert result.iloc[1, 0] == 1.0


def _s33_data(crash: bool) -> FactorData:
    dates = pd.bdate_range("2024-01-01", periods=80)
    close_b = [300.0 - 2 * i for i in range(80)]
    close_c = [300.0 - 3 * i for i in range(80)]
    if crash:
        close_a = [300.0 - i for i in range(74)] + [150.0, 145.0, 140.0, 135.0, 130.0, 125.0]
    else:
        close_a = [300.0 - i for i in range(80)]
    volume = [1000.0] * 70 + [100.0] * 10
    closes = pd.DataFrame({"A": close_a, "B": close_b, "C": close_c}, index=dates)
    volumes = pd.DataFrame({name: volume for name in ("A", "B", "C")}, index=dates)
    return FactorData(
        hfq_close=closes,
        hfq_high=closes + 0.01,
        hfq_low=closes - 0.01,
        volume=volumes,
    )


def test_s33_divergence_passes_when_rps_not_new_low():
    result = s33_divergence(_s33_data(crash=False), {})

    assert result.iloc[73, 0] == 1.0
    assert result.iloc[79, 0] == 1.0
    assert np.isnan(result.iloc[10, 0])


def test_s33_divergence_blocks_rps_new_low():
    result = s33_divergence(_s33_data(crash=True), {})

    assert result.iloc[73, 0] == 1.0
    assert result.iloc[74, 0] == 0.0  # 当日 RPS20 创近 20 日新低


@pytest.mark.parametrize("name", _REVERSAL_NAMES)
def test_factory_config_validates(name: str):
    config = load_strategy_config(FACTORY_CONFIGS[name])

    assert config.name == name
    assert config.exit_rules is not None
    assert config.filters.factor_min


@pytest.mark.parametrize("name", _REVERSAL_NAMES)
def test_factory_config_backtest_report_metadata(name: str):
    dates = pd.bdate_range("2024-01-02", periods=40)
    symbols = ["600000.SH", "600001.SH"]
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
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbol,
                "open": 10.0,
                "close": 10.0 + 0.01 * offset,
                "volume": 1_000_000.0,
            }
            for day in dates
            for offset, symbol in enumerate(symbols)
        ]
    )
    benchmark = pd.Series(3000.0, index=dates)
    config = get_factory_config(name)
    required = {
        *config.factor_names,
        *config.filters.factor_min,
        *config.filters.factor_max,
    }
    panels = {factor: pd.DataFrame(1.0, index=dates, columns=symbols) for factor in required}
    strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)

    result = run_strategy_backtest(
        strategy,
        bars,
        benchmark,
        StrategyRunSettings(start=dates[0].date(), end=dates[-1].date()),
        rebalance="daily",
    )
    payload = result.to_dict()

    assert payload["rule_version"] == config.config_hash
    assert payload["sizing_model"] == "fixed_weight"
    assert payload["data_missing_flags"] == []
    assert payload["metrics"]["final_nav"] > 0
