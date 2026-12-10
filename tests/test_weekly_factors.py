"""票 75：周线重采样与三重滤网因子测试。"""

from __future__ import annotations

import pandas as pd

from quant.factor.engine import FactorData
from quant.factor.factors.weekly import (
    day_rsi_below_50,
    ema13_dev_pct,
    weekly_bars,
    weekly_hist_pos,
    weekly_ma30_above,
)


def _close_frame(values: list[float], dates: pd.Index | None = None) -> pd.DataFrame:
    index = dates if dates is not None else pd.bdate_range("2024-01-01", periods=len(values))
    return pd.DataFrame({"S0": values}, index=pd.DatetimeIndex(index))


def test_weekly_bars_short_week_and_month_boundary():
    dates = pd.DatetimeIndex(
        [
            "2024-01-29",
            "2024-01-30",
            "2024-01-31",
            "2024-02-01",
            "2024-02-02",
            "2024-02-05",
            "2024-02-06",
            "2024-02-07",
            "2024-02-12",
            "2024-02-13",
            "2024-02-14",
            "2024-02-15",
            "2024-02-16",
        ]
    )
    close = _close_frame([float(i) for i in range(len(dates))], dates)

    weekly = weekly_bars(close)

    assert list(weekly.index) == [
        pd.Timestamp("2024-02-02"),
        pd.Timestamp("2024-02-07"),
        pd.Timestamp("2024-02-16"),
    ]
    assert list(weekly["S0"]) == [4.0, 7.0, 12.0]


def test_weekly_ma30_visible_only_after_week_close():
    closes = [100.0] * (35 * 5) + [150.0] * (2 * 5)
    data = FactorData(qfq_close=_close_frame(closes))

    result = weekly_ma30_above(data, {})

    assert result.iloc[149].isna().all()  # 第30周结束前无法计算 MA30
    assert result.iloc[179, 0] == 0.0  # 第35周周五仍只能看到第34周
    assert result.iloc[180, 0] == 1.0  # 下周一才看到第35周突破


def test_weekly_hist_positive_on_accelerating_uptrend():
    closes = [100.0 + week**2 for week in range(40) for _ in range(5)]
    data = FactorData(qfq_close=_close_frame(closes))

    result = weekly_hist_pos(data, {})

    assert result.iloc[-1, 0] == 1.0
    assert result.iloc[100].isna().all()  # MACD 未完成 warmup


def test_ema13_dev_pct_golden_value():
    closes = [100.0] * 20 + [130.0]
    data = FactorData(qfq_close=_close_frame(closes))

    result = ema13_dev_pct(data, {})

    assert result.iloc[11].isna().all()
    assert abs(result.iloc[12, 0]) < 1e-12
    assert abs(result.iloc[19, 0]) < 1e-12
    ema = 100 + (130 - 100) * 2 / 14
    assert abs(result.iloc[20, 0] - (130 / ema - 1) * 100) < 1e-12


def test_day_rsi_below_50_flags_weak_trend():
    down = FactorData(qfq_close=_close_frame([100.0 - i for i in range(30)]))
    up = FactorData(qfq_close=_close_frame([100.0 + i for i in range(30)]))

    down_result = day_rsi_below_50(down, {})
    up_result = day_rsi_below_50(up, {})

    assert down_result.iloc[13].isna().all()
    assert down_result.iloc[29, 0] == 1.0
    assert up_result.iloc[29, 0] == 0.0
