"""票 76：MACD 背离与价跌量缩因子测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData
from quant.factor.factors.divergence import (
    _segment_divergence,
    macd_bottom_divergence,
    macd_top_divergence,
    price_low_volume_shrink,
)


def _panel(values: list[float], name: str = "600519.SH") -> pd.DataFrame:
    dates = pd.date_range("2026-01-05", periods=len(values), freq="B")
    return pd.DataFrame({name: values}, index=dates, dtype=float)


def _run_bottom(
    dif_values: list[float],
    hist_values: list[float],
    price_values: list[float],
    area_ratio: float = 0.7,
) -> pd.Series:
    flags = _segment_divergence(
        _panel(dif_values),
        _panel(hist_values),
        _panel(price_values),
        bottom=True,
        area_ratio=area_ratio,
    )
    return flags.iloc[:, 0]


_BOTTOM_DIF = [np.nan, np.nan, -1.0, -2.0, -1.0, 0.5, 0.6, -0.5, -1.0, -0.5, 0.5, 0.6]
_BOTTOM_HIST = [np.nan, np.nan, -1.0, -2.0, -1.0, 0.5, 0.5, -0.5, -1.0, -0.5, 0.5, 0.5]
_BOTTOM_LOW = [np.nan, np.nan, 10.0, 9.0, 10.0, 9.5, 9.2, 8.0, 7.5, 8.0, 8.0, 8.0]


def test_bottom_divergence_confirms_on_zero_cross():
    flags = _run_bottom(_BOTTOM_DIF, _BOTTOM_HIST, _BOTTOM_LOW)

    assert np.isnan(flags.iloc[0]) and np.isnan(flags.iloc[1])
    assert flags.iloc[2:10].tolist() == [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    # 第二个下跌段：价更低(7.5<9)、DIF 更高(-1>-2)、面积 2<2.8，收复零轴当日确认
    assert flags.iloc[10] == 1.0
    assert flags.iloc[11] == 0.0


def test_bottom_divergence_requires_higher_dif():
    dif = list(_BOTTOM_DIF)
    dif[8] = -3.0

    flags = _run_bottom(dif, _BOTTOM_HIST, _BOTTOM_LOW)

    assert flags.iloc[10] == 0.0


def test_bottom_divergence_requires_smaller_area():
    hist = list(_BOTTOM_HIST)
    hist[7:10] = [-2.0, -3.0, -2.0]

    flags = _run_bottom(_BOTTOM_DIF, hist, _BOTTOM_LOW)

    assert flags.iloc[10] == 0.0


def test_top_divergence_confirms_on_zero_cross():
    dif = [np.nan, np.nan, 1.0, 2.0, 1.0, -0.5, -0.6, 0.5, 1.0, 0.5, -0.5, -0.6]
    hist = [np.nan, np.nan, 1.0, 2.0, 1.0, -0.5, -0.5, 0.5, 1.0, 0.5, -0.5, -0.5]
    high = [np.nan, np.nan, 10.0, 11.0, 10.0, 9.5, 9.2, 12.0, 13.0, 12.0, 12.0, 12.0]
    flags = _segment_divergence(
        _panel(dif), _panel(hist), _panel(high), bottom=False, area_ratio=0.8
    ).iloc[:, 0]

    assert flags.iloc[10] == 1.0
    assert flags.iloc[5] == 0.0
    assert flags.iloc[11] == 0.0


def test_divergence_factor_masks_missing_bars():
    values = [np.nan] * 30 + [100.0 + i for i in range(50)]
    close = _panel(values)
    low = close * 0.99
    high = close * 1.01
    data = FactorData(qfq_close=close, qfq_low=low, qfq_high=high)

    bottom = macd_bottom_divergence(data, {})
    top = macd_top_divergence(data, {})

    assert bottom.shape == close.shape
    assert bottom.iloc[:30].isna().all().all()
    assert set(bottom.iloc[30:].dropna().iloc[:, 0].unique()) <= {0.0, 1.0}
    assert top.iloc[:30].isna().all().all()


def _volume_panel(close_values: list[float], volume_values: list[float]) -> FactorData:
    return FactorData(qfq_close=_panel(close_values), volume=_panel(volume_values))


def test_price_low_volume_shrink_signal():
    close = [300.0 - i for i in range(80)]
    volume = [1000.0] * 70 + [100.0] * 10

    result = price_low_volume_shrink(_volume_panel(close, volume), {})

    series = result.iloc[:, 0]
    assert np.isnan(series.iloc[58])
    assert series.iloc[65] == 0.0  # 新低但量能未缩
    assert series.iloc[75] == 1.0  # 新低且量缩 90%
    assert series.iloc[79] == 1.0


def test_price_low_volume_shrink_requires_new_low():
    close = [100.0 + i for i in range(80)]
    volume = [1000.0] * 70 + [100.0] * 10

    result = price_low_volume_shrink(_volume_panel(close, volume), {})

    assert (result.iloc[:, 0].dropna() == 0.0).all()
