"""票 74：结构因子（摆动点/箱体/缺口/N 字）黄金值测试。"""

from __future__ import annotations

import pandas as pd

from quant.factor.engine import FactorData
from quant.factor.factors.structure import (
    box_state,
    gap_up,
    n_pattern,
    swing_high,
    swing_low,
)


def _frame(rows: list[list[float]], symbols: list[str] | None = None) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=len(rows), freq="B")
    columns = symbols or [f"S{i}" for i in range(len(rows[0]))]
    return pd.DataFrame([list(row) for row in rows], index=dates, columns=pd.Index(columns))


def _ohlc(
    closes: list[float],
    *,
    high: list[float] | None = None,
    low: list[float] | None = None,
    volume: list[float] | None = None,
    raw_close: list[float] | None = None,
) -> FactorData:
    closes_2d = [[value] for value in closes]
    highs = [[value] for value in (high or [value + 0.2 for value in closes])]
    lows = [[value] for value in (low or [value - 0.2 for value in closes])]
    return FactorData(
        qfq_close=_frame(closes_2d),
        qfq_high=_frame(highs),
        qfq_low=_frame(lows),
        volume=_frame([[value] for value in volume]) if volume else pd.DataFrame(),
        raw_close=(
            _frame([[value] for value in (raw_close or closes)]) if raw_close else pd.DataFrame()
        ),
    )


def test_swing_markers_are_confirmed_two_bars_later():
    rows = 40
    highs = [10.0] * rows
    lows = [9.0] * rows
    highs[5], lows[5] = 20.0, 19.0
    highs[15], lows[15] = 2.0, 1.0
    data = _ohlc([10.0] * rows, high=highs, low=lows)

    top = swing_high(data, {"k": 2})
    bottom = swing_low(data, {"k": 2})

    assert top.iloc[5, 0] == 0.0
    assert top.iloc[7, 0] == 1.0
    assert top.iloc[3].isna().all()
    assert bottom.iloc[15, 0] == 0.0
    assert bottom.iloc[17, 0] == 1.0


def test_box_state_oscillation_is_valid():
    rows = 160
    highs, lows, closes = [], [], []
    for i in range(rows):
        if i % 20 == 0:
            highs.append(10.5)
            lows.append(9.5)
            closes.append(10.0)
        else:
            highs.append(10.005)
            lows.append(9.995)
            closes.append(10.0)
    data = _ohlc(closes, high=highs, low=lows)

    result = box_state(data, {})

    assert result.iloc[59].isna().all()
    assert result.iloc[140, 0] == 1.0


def test_box_state_rejects_trending_series():
    closes = [100.0 + i * 5 for i in range(100)]
    data = _ohlc(closes)
    result = box_state(data, {})
    assert result.iloc[80, 0] == 0.0


def test_gap_up_requires_half_atr():
    rows = 24
    closes = [10.0] * rows
    highs = [10.2] * rows
    lows = [9.8] * rows
    highs[20], lows[20], closes[20] = 11.5, 11.0, 11.2
    data = _ohlc(closes, high=highs, low=lows)

    result = gap_up(data, {})

    assert result.iloc[13].isna().all()
    assert result.iloc[19, 0] == 0.0
    assert result.iloc[20, 0] == 1.0


def test_n_pattern_golden_path():
    rows = 12
    closes = [10.0] * rows
    highs = [10.2] * rows
    lows = [9.8] * rows
    volumes = [100.0] * rows

    highs[7], lows[7], closes[7] = 11.0, 10.9, 11.0
    volumes[7] = 300.0
    closes[8], highs[8], lows[8] = 10.95, 11.0, 10.95
    volumes[8] = 100.0
    closes[9], highs[9], lows[9] = 11.2, 11.3, 11.0
    volumes[9] = 150.0
    closes[10], highs[10], lows[10] = 11.1, 11.15, 11.05

    data = _ohlc(closes, high=highs, low=lows, volume=volumes, raw_close=closes)

    result = n_pattern(data, {"max_pullback_days": 5})

    assert result.iloc[8, 0] == 0.0
    assert result.iloc[9, 0] == 1.0


def test_n_pattern_breaks_when_pullback_undercuts_board_low():
    rows = 12
    closes = [10.0] * rows
    highs = [10.2] * rows
    lows = [9.8] * rows
    volumes = [100.0] * rows

    highs[7], lows[7], closes[7] = 11.0, 10.9, 11.0
    volumes[7] = 300.0
    closes[8], highs[8], lows[8] = 10.85, 10.95, 10.8
    closes[9], highs[9], lows[9] = 11.2, 11.3, 11.0

    data = _ohlc(closes, high=highs, low=lows, volume=volumes, raw_close=closes)

    result = n_pattern(data, {"max_pullback_days": 5})

    assert result.iloc[9, 0] == 0.0
