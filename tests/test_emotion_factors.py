"""票 77：情绪分、涨停溢价与首板成功率测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.factor.engine import FactorData
from quant.factor.factors.emotion import (
    _first_board_success,
    _rolling_pct,
    emotion_score,
    first_board_success,
    limit_premium_y1,
    limit_premium_y2,
)


def _panel(mapping: dict[str, list[float]]) -> pd.DataFrame:
    length = len(next(iter(mapping.values())))
    dates = pd.date_range("2026-11-02", periods=length, freq="B")
    return pd.DataFrame(mapping, index=dates, dtype=float)


def test_rolling_pct_requires_min_observations():
    short = _rolling_pct(pd.Series([1.0] * 10), 60, 20)
    assert short.isna().all()

    values = _rolling_pct(pd.Series(np.arange(25, dtype=float)), 60, 20)
    assert values.iloc[:19].isna().all()
    assert values.iloc[-1] == pytest.approx((24 + 0.5) / 25)


def test_limit_premium_y1_close_basis():
    close = _panel(
        {
            "600000.SH": [10.0, 11.0, 11.22, 11.22],
            "600001.SH": [10.0, 11.0, 10.89, 10.89],
            "600002.SH": [10.0, 10.5, 10.92, 10.92],
        }
    )
    data = FactorData(hfq_close=close, raw_close=close)

    result = limit_premium_y1(data, {})

    assert result.shape == close.shape
    assert result.iloc[0].isna().all()
    assert result.iloc[2, 0] == pytest.approx(0.005)
    assert result.iloc[2].dropna().nunique() == 1
    assert result.iloc[3].isna().all()


def test_limit_premium_y2_uses_consecutive_boards_only():
    close = _panel(
        {
            "600000.SH": [10.0, 11.0, 12.10, 12.221],
            "600001.SH": [20.0, 22.0, 23.00, 22.540],
        }
    )
    data = FactorData(hfq_close=close, raw_close=close)

    result = limit_premium_y2(data, {})

    expected = 12.221 / 12.10 - 1
    assert result.iloc[3, 0] == pytest.approx(expected)
    assert result.iloc[2].isna().all()  # 当时还没有昨日连板


def test_first_board_success_counts_only_realized_events():
    dates = pd.date_range("2026-11-02", periods=4, freq="B")
    heights = pd.DataFrame({"A": [1.0, 0.0, 0.0, 0.0], "B": [1.0, 0.0, 0.0, 0.0]}, index=dates)
    ret = pd.DataFrame(
        {"A": [np.nan, 0.01, np.nan, np.nan], "B": [np.nan, -0.01, np.nan, np.nan]},
        index=dates,
    )

    ratio = _first_board_success(heights, ret, window=20)

    assert np.isnan(ratio.iloc[0])
    assert ratio.iloc[1] == pytest.approx(0.5)
    assert ratio.iloc[2] == pytest.approx(0.5)
    assert ratio.iloc[3] == pytest.approx(0.5)


def test_first_board_success_factor_broadcasts():
    close = _panel(
        {
            "600000.SH": [10.0, 11.0, 11.11, 11.11],
            "600001.SH": [10.0, 11.0, 10.89, 10.89],
        }
    )
    data = FactorData(hfq_close=close, raw_close=close)

    result = first_board_success(data, {})

    assert result.shape == close.shape
    assert result.iloc[2, 0] == pytest.approx(0.5)
    assert result.iloc[2].dropna().nunique() == 1


def test_emotion_score_nan_until_twenty_observations():
    close = _panel({"600000.SH": [10.0] * 10})
    data = FactorData(hfq_close=close, raw_close=close)

    result = emotion_score(data, {})

    assert result.isna().all().all()


def test_emotion_score_pool_series_in_range():
    days = 90
    dates = pd.date_range("2026-07-01", periods=days, freq="B")
    close = pd.DataFrame({"600000.SH": [10.0] * days}, index=dates)
    rows: list[dict[str, object]] = []
    for offset, day in enumerate(dates):
        rows.append(
            {
                "trade_date": day,
                "symbol": "600000.SH",
                "pool_type": "zt",
                "consec_boards": offset % 4 + 1,
            }
        )
        if offset % 5 == 0:
            rows.append(
                {
                    "trade_date": day,
                    "symbol": "600001.SH",
                    "pool_type": "zb",
                    "consec_boards": 1,
                }
            )
    pool = pd.DataFrame(rows)
    data = FactorData(hfq_close=close, raw_close=close, limit_pool=pool)

    result = emotion_score(data, {})

    series = result.iloc[:, 0]
    assert series.iloc[:19].isna().all()
    assert series.iloc[25:].notna().any()
    valid = series.dropna()
    assert valid.between(0.0, 100.0).all()
