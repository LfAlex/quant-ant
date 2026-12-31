from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pandas.testing as pdt
import pytest

from quant.factor.engine import FactorData, mask_missing_bar
from quant.factor.factors.sequoia import (
    circ_mv,
    sequoia_high_tight_flag,
    sequoia_limit_up_shakeout,
    sequoia_ma_volume,
    sequoia_rps_breakout,
    sequoia_turtle_breakout,
    sequoia_uptrend_limit_down,
)
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import get_factory_config

SEQUOIA_CONFIGS = {
    "Sequoia-Turtle": ("sequoia_turtle_breakout", "circ_mv"),
    "Sequoia-MaVolume": ("sequoia_ma_volume", "sequoia_ma_volume"),
    "Sequoia-HighTightFlag": ("sequoia_high_tight_flag", "sequoia_high_tight_flag"),
    "Sequoia-LimitUpShakeout": ("sequoia_limit_up_shakeout", "sequoia_limit_up_shakeout"),
    "Sequoia-UptrendLimitDown": ("sequoia_uptrend_limit_down", "sequoia_uptrend_limit_down"),
    "Sequoia-RpsBreakout": ("sequoia_rps_breakout", "sequoia_rps_breakout"),
}


def frame(values: list[float], columns: list[str] | None = None) -> pd.DataFrame:
    index = pd.bdate_range("2024-01-01", periods=len(values))
    return pd.DataFrame(values, index=index, columns=columns or ["000001.SZ"])


def data_for(
    close: pd.DataFrame,
    *,
    open_: pd.DataFrame | None = None,
    high: pd.DataFrame | None = None,
    low: pd.DataFrame | None = None,
    volume: pd.DataFrame | None = None,
    amount: pd.DataFrame | None = None,
    market_cap: pd.DataFrame | None = None,
) -> FactorData:
    return FactorData(
        hfq_close=close,
        hfq_open=close.copy() if open_ is None else open_,
        hfq_high=close.copy() if high is None else high,
        hfq_low=close.copy() if low is None else low,
        volume=close.copy() if volume is None else volume,
        amount=close.copy() if amount is None else amount,
        circ_mv=close.copy() if market_cap is None else market_cap,
    )


def test_circ_mv_returns_raw_ranking_values() -> None:
    values = frame([100.0, 200.0])
    pdt.assert_frame_equal(circ_mv(data_for(frame([1.0, 2.0]), market_cap=values), {}), values)


def test_turtle_uses_previous_20_days_and_strict_amount_boundary() -> None:
    close = frame([9.0] * 20 + [11.0])
    data = data_for(
        close,
        high=frame([10.0] * 20 + [11.5]),
        open_=frame([9.0] * 20 + [10.0]),
        amount=frame([100_000_001.0] * 21),
    )
    result = sequoia_turtle_breakout(data, {})
    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[:20].isna().all().all()

    data.amount.iloc[-1, 0] = 100_000_000.0
    assert sequoia_turtle_breakout(data, {}).iloc[-1, 0] == 0.0


def test_ma_volume_requires_golden_cross_and_current_day_volume_surge() -> None:
    close = frame([float(value) for value in range(21, 1, -1)] + [100.0])
    volume = frame([100.0] * 20 + [2000.0])
    result = sequoia_ma_volume(data_for(close, volume=volume), {})
    assert result.iloc[-1, 0] == 1.0

    volume.iloc[-1, 0] = 100.0
    assert sequoia_ma_volume(data_for(close, volume=volume), {}).iloc[-1, 0] == 0.0


def test_high_tight_flag_preserves_four_conditions_and_excludes_today_from_volume_mean() -> None:
    close = frame([75.0] * 30 + [85.0] * 10)
    data = data_for(
        close,
        high=frame([100.0] * 30 + [90.0] * 10),
        low=frame([50.0] * 30 + [80.0] * 10),
        volume=frame([1000.0] * 39 + [100.0]),
    )
    result = sequoia_high_tight_flag(data, {})
    assert result.iloc[-1, 0] == 1.0

    data.volume.iloc[-1, 0] = 600.0
    assert sequoia_high_tight_flag(data, {}).iloc[-1, 0] == 0.0


def test_limit_up_shakeout_matches_fixed_ratio_volume_and_low_support() -> None:
    close = frame([10.0, 11.0, 10.9])
    data = data_for(
        close,
        open_=frame([10.0, 10.8, 11.2]),
        low=frame([9.9, 10.8, 11.0]),
        volume=frame([100.0, 100.0, 201.0]),
    )
    assert sequoia_limit_up_shakeout(data, {}).iloc[-1, 0] == 1.0

    data.volume.iloc[-1, 0] = 200.0
    assert sequoia_limit_up_shakeout(data, {}).iloc[-1, 0] == 0.0


def test_uptrend_limit_down_uses_yesterday_trend_and_current_day_volume_mean() -> None:
    close = frame([float(value) for value in range(1, 61)] + [60.0 * 0.905])
    volume = frame([100.0] * 60 + [1000.0])
    result = sequoia_uptrend_limit_down(data_for(close, volume=volume), {})
    assert result.iloc[-1, 0] == 1.0

    close.iloc[-1, 0] = 60.0 * 0.905 + 0.001
    assert sequoia_uptrend_limit_down(data_for(close, volume=volume), {}).iloc[-1, 0] == 0.0


def test_rps_breakout_uses_cross_sectional_rank_and_high_min_periods() -> None:
    index = pd.bdate_range("2024-01-01", periods=121)
    close = pd.DataFrame(
        {"000001.SZ": np.arange(1.0, 122.0), "000002.SZ": np.arange(121.0, 0.0, -1.0)},
        index=index,
    )
    result = sequoia_rps_breakout(data_for(close), {})
    assert result.iloc[-1].to_dict() == {"000001.SZ": 1.0, "000002.SZ": 0.0}
    assert result.iloc[59].isna().all()


def test_missing_current_bar_is_masked_after_event_calculation() -> None:
    close = frame([9.0] * 20 + [11.0])
    data = data_for(
        close,
        high=frame([10.0] * 20 + [11.5]),
        open_=frame([9.0] * 20 + [10.0]),
        amount=frame([100_000_001.0] * 21),
    )
    result = sequoia_turtle_breakout(data, {})
    raw_close = close.copy()
    raw_close.iloc[-1, 0] = np.nan
    assert np.isnan(mask_missing_bar(result, raw_close).iloc[-1, 0])


def strategy_meta(day: date, symbols: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "电子",
            "roe": 0.2,
            "debt_ratio": 0.4,
        },
        index=pd.MultiIndex.from_product(
            [pd.DatetimeIndex([day]), symbols], names=["trade_date", "symbol"]
        ),
    )


@pytest.mark.parametrize(("name", "expected"), SEQUOIA_CONFIGS.items())
def test_sequoia_factory_configs_validate_and_keep_original_filters(
    name: str, expected: tuple[str, str]
) -> None:
    event, ranking = expected
    config = get_factory_config(name)
    assert config.factor_names == [ranking]
    assert config.filters.factor_min == {event: 1.0}
    assert config.filters.st is False
    assert config.filters.limit is True
    assert config.filters.suspend is False
    assert config.filters.mktcap == (30.0, 3000.0)
    assert config.selection.top_n == 30
    assert config.selection.max_weight == 0.10
    assert config.selection.turnover_cap == 0.5


@pytest.mark.parametrize(
    ("name", "expected"),
    [item for item in SEQUOIA_CONFIGS.items() if item[0] != "Sequoia-Turtle"],
)
def test_sequoia_event_configs_reject_non_event_symbols(
    name: str, expected: tuple[str, str]
) -> None:
    day = date(2025, 1, 2)
    symbols = ["A", "B", "C"]
    event, _ = expected
    panel = pd.DataFrame([[1.0, 0.0, 1.0]], index=[day], columns=symbols)
    strategy = ConfigurableStrategy(
        get_factory_config(name),
        factor_panels={event: panel},
        meta=strategy_meta(day, symbols),
    )

    result = strategy.filter_universe(day)

    assert result.eligible == ["A", "C"]
    assert result.excluded["B"] == f"factor:{event}"


def test_sequoia_filters_out_suspended_symbols() -> None:
    day = date(2025, 1, 2)
    symbols = ["A", "B", "C"]
    meta = strategy_meta(day, symbols)
    meta.loc[(pd.Timestamp(day), "B"), "tradestatus"] = 0
    panel = pd.DataFrame([[1.0, 1.0, 1.0]], index=[day], columns=symbols)
    strategy = ConfigurableStrategy(
        get_factory_config("Sequoia-MaVolume"),
        factor_panels={"sequoia_ma_volume": panel},
        meta=meta,
    )

    result = strategy.filter_universe(day)

    assert "B" not in result.eligible
    assert result.excluded["B"] == "suspend"


def test_sequoia_turtle_ranks_events_by_descending_circulating_market_cap() -> None:
    day = date(2025, 1, 2)
    symbols = ["A", "B", "C"]
    panels = {
        "sequoia_turtle_breakout": pd.DataFrame([[1.0, 0.0, 1.0]], index=[day], columns=symbols),
        "circ_mv": pd.DataFrame([[200.0, 900.0, 300.0]], index=[day], columns=symbols),
    }
    strategy = ConfigurableStrategy(
        get_factory_config("Sequoia-Turtle"),
        factor_panels=panels,
        meta=strategy_meta(day, symbols),
    )

    signals = strategy.generate_signals(day)

    assert [signal.symbol for signal in signals] == ["C", "A"]
