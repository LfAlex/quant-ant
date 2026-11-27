"""票 35 测试：涨停情绪因子 + 技术形态 + 三配置 + 成交可行性标注。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant.backtest.performance import PerformanceMetrics
from quant.backtest.strategy_runner import (
    FILL_FEASIBILITY,
    FILL_FEASIBILITY_NOTE,
    StrategyBacktestResult,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.factor.engine import FactorData
from quant.factor.factors.rps import rps_120
from quant.factor.factors.sentiment import (
    STATE_LABELS,
    break_rate,
    emotion_cycle,
    emotion_series,
    limit_flags,
    limit_up_state,
    seal_quality,
)
from quant.factor.factors.technical_patterns import (
    limit_down_reversal,
    limit_shakeout,
    rps_breakout,
)
from quant.strategy.config import validate_strategy_config
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config

NEW_CONFIGS = ("涨停洗盘", "趋势跌停反包", "RPS 动量突破")


# ---- 涨停状态机 ----


def _limit_data() -> tuple[FactorData, pd.DatetimeIndex]:
    dates = pd.bdate_range("2024-01-01", periods=8)
    symbols = ["000001.SZ", "000002.SZ", "300001.SZ", "688001.SH", "830001.BJ"]
    close = pd.DataFrame(10.0, index=dates, columns=symbols)
    close.loc[dates[4], "000001.SZ"] = 11.00  # 主板 10%
    close.loc[dates[4], "000002.SZ"] = 10.50  # ST 主板 5%
    close.loc[dates[4], "300001.SZ"] = 12.00  # 创业板 20%
    close.loc[dates[4], "688001.SH"] = 12.00  # 科创板 20%
    close.loc[dates[4], "830001.BJ"] = 13.00  # 北交所 30%
    close.loc[dates[5], "000001.SZ"] = 12.10  # 连续第二板
    is_st = pd.DataFrame(False, index=dates, columns=symbols)
    is_st["000002.SZ"] = True
    return FactorData(raw_close=close, is_st=is_st), dates


def test_limit_flags_reproduce_board_and_st_ratios() -> None:
    data, dates = _limit_data()
    up, _, heights = limit_flags(data)

    for symbol in data.raw_close.columns:
        assert bool(up.at[dates[4], symbol]) is True
    assert heights.at[dates[4], "000001.SZ"] == 1.0
    assert heights.at[dates[5], "000001.SZ"] == 2.0
    assert not bool(up.at[dates[5], "300001.SZ"])


def test_limit_up_state_buckets_and_pool_override() -> None:
    data, dates = _limit_data()
    state = limit_up_state(data, limit_up_state._factor_spec.params)

    assert state.at[dates[4], "000001.SZ"] == 1.0
    assert state.at[dates[5], "000001.SZ"] == 2.0
    assert pd.isna(state.at[dates[3], "000001.SZ"])

    data.limit_pool = pd.DataFrame(
        [
            {
                "trade_date": dates[5].date(),
                "symbol": "300001.SZ",
                "pool_type": "zt",
                "consec_boards": 3,
            },
            {
                "trade_date": dates[5].date(),
                "symbol": "000001.SZ",
                "pool_type": "zb",
                "consec_boards": 2,
            },
        ]
    )
    state = limit_up_state(data, limit_up_state._factor_spec.params)

    # 池内记录权威：zt 取连板高度，zb 不算涨停，未入池当日清零
    assert state.at[dates[5], "300001.SZ"] == 3.0
    assert pd.isna(state.at[dates[5], "000001.SZ"])
    assert pd.isna(state.at[dates[5], "688001.SH"])


# ---- 情绪五段 ----


def _emotion_data() -> FactorData:
    dates = pd.bdate_range("2023-01-02", periods=320)
    symbols = [f"60{index:04d}.SH" for index in range(60)]
    close = pd.DataFrame(10.0, index=dates, columns=symbols)
    for index, day in enumerate(dates):
        count = int(round(18 + 15 * np.sin(index / 9.0) + 6 * np.sin(index / 31.0)))
        count = max(0, min(count, 55))
        for offset in range(count):
            symbol = symbols[(index * 7 + offset) % len(symbols)]
            close.at[day, symbol] = 11.00
    return FactorData(raw_close=close)


def test_emotion_series_has_five_states_without_gaps() -> None:
    data = _emotion_data()
    series = emotion_series(data)

    assert not series.empty
    assert list(series.columns) == [
        "zt_count",
        "zb_count",
        "max_height",
        "break_rate",
        "heat",
        "state",
        "state_label",
    ]
    assert series["state"].notna().all()
    assert set(series["state"].unique()) == {0, 1, 2, 3, 4}
    assert series["heat"].between(0.0, 1.0).all()
    assert (series["zt_count"] >= 0).all()
    assert series["break_rate"].isna().all()
    assert set(series["state_label"]) == set(STATE_LABELS.values())
    for state_value, label in STATE_LABELS.items():
        expected = series.loc[series["state"] == state_value, "state_label"].unique()
        assert list(expected) == [label]

    no_limit = series[(series["zt_count"] == 0) & (series["max_height"] == 0)]
    assert set(no_limit["state"]) <= {0, 4}

    cycle = emotion_cycle(data, emotion_cycle._factor_spec.params)
    assert cycle.shape == (len(series), data.raw_close.shape[1])
    assert (cycle.iloc[-1] == series["state"].iloc[-1]).all()


def _state_data(counts: list[int]) -> tuple[FactorData, pd.DatetimeIndex]:
    dates = pd.bdate_range("2024-01-01", periods=len(counts))
    symbols = [f"60{index:04d}.SH" for index in range(20)]
    close = pd.DataFrame(10.0, index=dates, columns=symbols)
    for index, day in enumerate(dates):
        close.loc[day] = 10.0
        for offset in range(counts[index]):
            close.at[day, symbols[(index * 10 + offset) % len(symbols)]] = 11.00
    return FactorData(raw_close=close), dates


def test_emotion_marks_collapse_from_active_phase_as_ebb() -> None:
    data, dates = _state_data([10, 10, 10, 10, 10, 0])
    series = emotion_series(data)

    assert series.at[dates[5], "zt_count"] == 0.0
    assert series.at[dates[5], "state"] == 4


def test_emotion_quiet_drift_is_not_ebb() -> None:
    data, dates = _state_data([2, 2, 2, 2, 2, 0, 0, 0, 0, 0])
    series = emotion_series(data)

    quiet = series.loc[dates[5:]]
    assert (quiet["zt_count"] == 0).all()
    assert set(quiet["state"]) == {0}


# ---- 炸板率 / 封板质量 ----


def _pool_data(missing_seal: bool = False) -> tuple[FactorData, pd.DatetimeIndex]:
    dates = pd.bdate_range("2024-01-01", periods=3)
    symbols = ["600000.SH", "600001.SH", "600002.SH", "600003.SH"]
    close = pd.DataFrame(10.0, index=dates, columns=symbols)
    for symbol in symbols[:3]:
        close.loc[dates[1], symbol] = 11.00
    if missing_seal:
        rows = [
            {
                "trade_date": dates[1].date(),
                "symbol": symbol,
                "pool_type": "zt",
                "consec_boards": 1,
                "seal_rate": None,
                "seal_amount": None,
                "circ_mv": 1000.0,
            }
            for symbol in symbols[:3]
        ]
    else:
        rows = [
            {
                "trade_date": dates[1].date(),
                "symbol": "600000.SH",
                "pool_type": "zt",
                "consec_boards": 1,
                "seal_rate": 0.25,
                "seal_amount": None,
                "circ_mv": 1000.0,
            },
            {
                "trade_date": dates[1].date(),
                "symbol": "600001.SH",
                "pool_type": "zt",
                "consec_boards": 1,
                "seal_rate": None,
                "seal_amount": 200.0,
                "circ_mv": 1000.0,
            },
            {
                "trade_date": dates[1].date(),
                "symbol": "600002.SH",
                "pool_type": "zt",
                "consec_boards": 1,
                "seal_rate": None,
                "seal_amount": None,
                "circ_mv": 1000.0,
            },
            {
                "trade_date": dates[1].date(),
                "symbol": "600003.SH",
                "pool_type": "zb",
                "consec_boards": 1,
                "seal_rate": None,
                "seal_amount": None,
                "circ_mv": 1000.0,
            },
        ]
    return FactorData(raw_close=close, limit_pool=pd.DataFrame(rows)), dates


def test_break_rate_broadcasts_pool_ratio() -> None:
    data, dates = _pool_data()
    rate = break_rate(data, break_rate._factor_spec.params)

    assert rate.at[dates[1], "600000.SH"] == pytest.approx(0.25)
    assert rate.at[dates[1], "600003.SH"] == pytest.approx(0.25)
    assert rate.loc[dates[0]].isna().all()


def test_seal_quality_uses_rate_then_amount_fallback() -> None:
    data, dates = _pool_data()
    quality = seal_quality(data, seal_quality._factor_spec.params)

    assert quality.at[dates[1], "600000.SH"] == pytest.approx(0.25)
    assert quality.at[dates[1], "600001.SH"] == pytest.approx(0.2)
    assert pd.isna(quality.at[dates[1], "600002.SH"])
    assert data.extra["seal_quality_degraded"] is False


def test_seal_quality_reports_degraded_without_guessing() -> None:
    data, dates = _pool_data(missing_seal=True)
    quality = seal_quality(data, seal_quality._factor_spec.params)

    assert data.extra["seal_quality_degraded"] is True
    assert quality.isna().all().all()

    # 上游未提供封单字段（列缺失）时同样降级，不抛 KeyError
    data.limit_pool = data.limit_pool.drop(columns=["seal_rate", "seal_amount", "circ_mv"])
    quality = seal_quality(data, seal_quality._factor_spec.params)
    assert data.extra["seal_quality_degraded"] is True
    assert quality.isna().all().all()


# ---- RPS 与形态因子 ----


def test_rps_120_is_cross_sectional_percentile() -> None:
    dates = pd.bdate_range("2024-01-01", periods=130)
    symbols = ["A", "B", "C", "D"]
    growth = [0.001, 0.002, 0.003, 0.004]
    close = pd.DataFrame(
        {
            symbol: 10 * np.exp(rate * np.arange(len(dates)))
            for symbol, rate in zip(symbols, growth, strict=True)
        },
        index=dates,
    )
    result = rps_120(FactorData(qfq_close=close), rps_120._factor_spec.params)

    assert result.iloc[:120].isna().all().all()
    last = result.iloc[-1]
    assert last["D"] == pytest.approx(1.0)
    assert last["A"] == pytest.approx(0.25)


def test_limit_shakeout_requires_prev_limit_volume_and_bearish_bar() -> None:
    dates = pd.bdate_range("2024-01-01", periods=9)
    symbols = ["600000.SH", "600001.SH"]
    close = pd.DataFrame(10.0, index=dates, columns=symbols)
    open_ = pd.DataFrame(10.0, index=dates, columns=symbols)
    close.loc[dates[4], "600000.SH"] = 11.00
    open_.loc[dates[4], "600000.SH"] = 10.0
    open_.loc[dates[5], "600000.SH"] = 11.50
    close.loc[dates[5], "600000.SH"] = 11.10
    volume = pd.DataFrame(1000.0, index=dates, columns=symbols)
    volume.loc[dates[5], "600000.SH"] = 3000.0
    data = FactorData(
        raw_close=close,
        raw_open=open_,
        volume=volume,
    )

    result = limit_shakeout(data, limit_shakeout._factor_spec.params)

    assert result.at[dates[5], "600000.SH"] == 1.0
    assert result.drop(index=dates[5]).fillna(0.0).to_numpy().sum() == 0.0
    assert result.at[dates[5], "600001.SH"] == 0.0


def test_limit_down_reversal_detects_uptrend_reclaim() -> None:
    dates = pd.bdate_range("2023-10-02", periods=80)
    symbols = ["600000.SH"]
    close = pd.DataFrame(10 * np.exp(0.001 * np.arange(len(dates))), index=dates, columns=symbols)
    down_close = round(float(close.iloc[69, 0]) * 0.9, 2)
    close.iloc[70, 0] = down_close
    open_ = close.copy()
    open_.iloc[71, 0] = round(down_close * 0.99, 2)
    close.iloc[71, 0] = round(down_close * 1.05, 2)
    data = FactorData(qfq_close=close, raw_close=close, raw_open=open_)

    result = limit_down_reversal(data, limit_down_reversal._factor_spec.params)

    assert result.at[dates[71], "600000.SH"] == 1.0
    assert result.drop(index=dates[71]).fillna(0.0).to_numpy().sum() == 0.0


def test_rps_breakout_selects_top_decile_near_high() -> None:
    dates = pd.bdate_range("2024-01-01", periods=130)
    symbols = [f"6000{index:02d}.SH" for index in range(20)]
    close = pd.DataFrame(
        {
            symbol: 10 * np.exp((0.0005 + 0.0001 * index) * np.arange(len(dates)))
            for index, symbol in enumerate(symbols)
        },
        index=dates,
    )
    data = FactorData(qfq_close=close)

    result = rps_breakout(data, rps_breakout._factor_spec.params)

    last = result.iloc[-1]
    assert last.sum() == 3
    assert last[["600017.SH", "600018.SH", "600019.SH"]].eq(1.0).all()
    assert last[["600015.SH", "600016.SH"]].eq(0.0).all()


# ---- 三配置与成交可行性 ----


def test_pattern_factory_configs_validate() -> None:
    for name in NEW_CONFIGS:
        assert name in FACTORY_CONFIGS
        assert validate_strategy_config(FACTORY_CONFIGS[name]) == []
        config = get_factory_config(name)
        assert sum(item.weight for item in config.factors) == pytest.approx(1.0)

    assert get_factory_config("涨停洗盘").filters.factor_min == {"limit_shakeout": 1.0}
    reversal = get_factory_config("趋势跌停反包")
    assert set(reversal.filters.factor_min) == {"limit_down_reversal"}
    breakout = get_factory_config("RPS 动量突破")
    assert breakout.filters.factor_min == {
        "rps_breakout": 1.0,
        "rps_120": 0.90,
    }


def _meta(dates: pd.DatetimeIndex, symbols: list[str], industry: str = "电子") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": industry,
            "roe": 0.20,
            "debt_ratio": 0.4,
        },
        index=pd.MultiIndex.from_product([dates, symbols], names=["trade_date", "symbol"]),
    )


def test_pattern_constraint_keeps_only_event_symbols() -> None:
    day = date(2025, 1, 2)
    symbols = ["A", "B", "C"]
    config = get_factory_config("涨停洗盘")
    panels = {
        "limit_shakeout": pd.DataFrame([[1.0, 0.0, 1.0]], index=[day], columns=symbols),
        "rps_120": pd.DataFrame([[0.90, 0.80, 0.95]], index=[day], columns=symbols),
    }
    meta = _meta(pd.DatetimeIndex([day]), symbols)
    strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)

    result = strategy.filter_universe(day)

    assert result.eligible == ["A", "C"]
    assert result.excluded["B"] == "factor:limit_shakeout"
    signals = strategy.generate_signals(day)
    assert [signal.symbol for signal in signals] == ["C", "A"]


def test_backtest_result_marks_fill_feasibility_unverified() -> None:
    index = pd.DatetimeIndex(["2024-01-02"])
    settings = StrategyRunSettings(start=date(2024, 1, 2), end=date(2024, 1, 2))
    result = StrategyBacktestResult(
        config_name="涨停洗盘",
        config_hash="hash",
        settings=settings,
        rebalance="daily",
        nav=pd.Series([1_000_000.0], index=index),
        daily_returns=pd.Series([0.0], index=index),
        benchmark_returns=pd.Series([0.0], index=index),
        metrics=PerformanceMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        trades=[],
        fills=0,
        blocked={},
        n_signals=0,
        n_signal_days=0,
        n_rebalances=0,
        final_nav=1_000_000.0,
    )

    payload = result.to_dict()

    assert FILL_FEASIBILITY == "unverified"
    assert payload["fill_feasibility"] == "unverified"
    assert payload["fill_feasibility_note"] == FILL_FEASIBILITY_NOTE


def test_three_pattern_configs_run_backtest() -> None:
    dates = pd.bdate_range("2024-01-02", periods=30)
    symbols = ["600000.SH", "600001.SH", "600002.SH"]
    meta = _meta(dates, symbols)
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbol,
                "open": 10.0,
                "close": 10.0 + 0.01 * index,
                "volume": 1_000_000.0,
            }
            for day in dates
            for index, symbol in enumerate(symbols)
        ]
    )
    benchmark = pd.Series(3000.0, index=dates)
    settings = StrategyRunSettings(start=dates[0].date(), end=dates[-1].date())

    for name in NEW_CONFIGS:
        config = get_factory_config(name)
        required = {
            *config.factor_names,
            *config.filters.factor_min,
            *config.filters.factor_max,
        }
        panels = {factor: pd.DataFrame(1.0, index=dates, columns=symbols) for factor in required}
        strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)

        result = run_strategy_backtest(strategy, bars, benchmark, settings, rebalance="daily")

        payload = result.to_dict()
        assert payload["fill_feasibility"] == "unverified"
        assert payload["fill_feasibility_note"] == FILL_FEASIBILITY_NOTE
        assert payload["metrics"]["final_nav"] > 0
