"""票 78：A 层趋势回踩族信号因子与出厂配置测试。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.factor.engine import FactorData
from quant.factor.factors.war_trend import (
    s19_pullback_signal,
    s21_retest_confirm,
    s24_yearline_break,
    s25_shrink_pullback,
    s28_ma_expansion,
)
from quant.strategy.config import load_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config

_WAR_NAMES = ["S19均线趋势低吸", "S21回踩确认", "S24年线突破", "S25缩量回踩", "S28多头排列初期"]


def _frame(values: list[float], name: str = "600000.SH") -> pd.DataFrame:
    dates = pd.date_range("2025-01-02", periods=len(values), freq="B")
    return pd.DataFrame({name: values}, index=dates, dtype=float)


def _trend_panel(
    closes: list[float], *, low_offset: float = 0.1, open_offset: float = 0.02
) -> FactorData:
    close = _frame(closes)
    length = len(closes)
    return FactorData(
        qfq_close=close,
        qfq_open=close - open_offset,
        qfq_high=close + 0.05,
        qfq_low=close - low_offset,
        volume=_frame([1000.0] * (length - 1) + [500.0]),
    )


def test_s19_scores_pullback_with_rps():
    days = 140
    up = [10.0 + 0.02 * i for i in range(days)]
    down = [10.0 - 0.02 * i for i in range(days)]
    close = _frame(up, "600000.SH").join(_frame(down, "600001.SH"))
    data = FactorData(
        qfq_close=close,
        qfq_open=close - 0.02,
        volume=_frame([1000.0] * (days - 1) + [500.0], "600000.SH").join(
            _frame([1000.0] * (days - 1) + [500.0], "600001.SH")
        ),
    )

    score = s19_pullback_signal(data, {})

    assert score.iloc[-1, 0] == pytest.approx(1.0)
    assert score.iloc[-1, 1] < 0.75
    assert score.iloc[130, 0] == pytest.approx(0.8)  # 未缩量，扣 0.2
    assert np.isnan(score.iloc[100, 0])  # RPS120 历史不足


def test_s19_returns_nan_when_history_short():
    data = _trend_panel([10.0 + 0.02 * i for i in range(30)])

    result = s19_pullback_signal(data, {})

    assert result.isna().all().all()


def test_s21_retest_after_breakout():
    closes = [10.0] * 60 + [12.0, 11.0]
    lows = [10.0] * 60 + [11.8, 10.25]
    highs = [10.2] * 60 + [12.5, 11.5]
    volumes = [1000.0] * 61 + [500.0]
    data = FactorData(
        qfq_close=_frame(closes),
        qfq_high=_frame(highs),
        qfq_low=_frame(lows),
        volume=_frame(volumes),
    )

    result = s21_retest_confirm(data, {})

    assert result.iloc[61, 0] == 1.0
    assert result.iloc[60, 0] == 0.0
    assert np.isnan(result.iloc[10, 0])


def test_s21_requires_reclaim():
    closes = [10.0] * 60 + [12.0, 10.1]
    lows = [10.0] * 60 + [11.8, 10.05]
    highs = [10.2] * 60 + [12.5, 10.2]
    volumes = [1000.0] * 61 + [500.0]
    data = FactorData(
        qfq_close=_frame(closes),
        qfq_high=_frame(highs),
        qfq_low=_frame(lows),
        volume=_frame(volumes),
    )

    result = s21_retest_confirm(data, {})

    assert result.iloc[61, 0] == 0.0


def test_s24_yearline_break_with_volume():
    days = 300
    closes = [10.0] * 221 + [10.0 + 0.005 * (i - 220) for i in range(221, days)]
    data = _trend_panel(closes, low_offset=0.2)
    data.volume.iloc[-1, 0] = 2000.0

    result = s24_yearline_break(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[-2, 0] == 0.0
    assert np.isnan(result.iloc[240, 0])


def test_s25_shrink_pullback_holds_prior_low():
    days = 100
    closes = [10.0 + 0.02 * i for i in range(days)]
    data = _trend_panel(closes)

    result = s25_shrink_pullback(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[-2, 0] == 0.0
    assert np.isnan(result.iloc[30, 0])


def test_s25_requires_shrink():
    days = 100
    closes = [10.0 + 0.02 * i for i in range(days)]
    data = _trend_panel(closes)
    data.volume.iloc[-1, 0] = 1000.0

    result = s25_shrink_pullback(data, {})

    assert result.iloc[-1, 0] == 0.0


def test_s28_ma_expansion_spike():
    days = 66
    closes = [10.0] * (days - 1) + [18.0]
    data = _trend_panel(closes, low_offset=0.5)
    data.qfq_open.iloc[-1, 0] = 10.5

    result = s28_ma_expansion(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[-2, 0] == 0.0
    assert np.isnan(result.iloc[30, 0])


def test_s28_rejects_small_expansion():
    days = 66
    closes = [10.0] * (days - 1) + [11.0]
    data = _trend_panel(closes, low_offset=0.5)

    result = s28_ma_expansion(data, {})

    assert result.iloc[-1, 0] == 0.0


@pytest.mark.parametrize("name", _WAR_NAMES)
def test_factory_config_validates(name: str):
    config = load_strategy_config(FACTORY_CONFIGS[name])

    assert config.name == name
    assert config.exit_rules is not None
    assert config.filters.factor_min


@pytest.mark.parametrize("name", _WAR_NAMES)
def test_factory_config_backtest_report_metadata(name: str):
    dates = pd.bdate_range("2024-01-02", periods=40)
    symbols = ["600000.SH", "600001.SH", "600002.SH"]
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "测试",
            "roe": 0.2,
            "debt_ratio": 0.4,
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
    assert payload["fill_feasibility"] == "unverified"
    assert payload["metrics"]["final_nav"] > 0


def test_backtest_flags_all_nan_factor():
    dates = pd.bdate_range("2024-01-02", periods=10)
    symbols = ["600000.SH"]
    meta = pd.DataFrame(
        {"board": "主板", "is_st": False, "tradestatus": 1},
        index=pd.MultiIndex.from_product([dates, symbols], names=["trade_date", "symbol"]),
    )
    panels = {"s21_retest_confirm": pd.DataFrame(np.nan, index=dates, columns=symbols)}
    strategy = ConfigurableStrategy(
        get_factory_config("S21回踩确认"), factor_panels=panels, meta=meta
    )

    assert strategy.missing_factor_flags(date(2024, 1, 2), date(2024, 1, 15)) == [
        "s21_retest_confirm"
    ]
