"""票 12 测试：5 量价技术因子黄金值 + 因子值存储。"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.factor.engine import FactorData
from quant.factor.factors.ma_cross import ma_cross
from quant.factor.factors.momentum import momentum_20
from quant.factor.factors.rsi import rsi_14
from quant.factor.factors.turnover import turnover_5d
from quant.factor.factors.volume_ratio import volume_ratio_5
from quant.factor.indicators import wilder_rsi
from quant.factor.storage import (
    get_stored_dates,
    incremental_compute,
    load_factor_values,
    store_factor_values,
)


def _make_close_data(prices: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(prices), freq="B")
    symbols = [f"S{i}" for i in range(len(prices[0]))]
    close = pd.DataFrame([list(row) for row in prices], index=dates, columns=pd.Index(symbols))
    return FactorData(qfq_close=close)


def _make_volume_data(volumes: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(volumes), freq="B")
    symbols = [f"S{i}" for i in range(len(volumes[0]))]
    volume = pd.DataFrame([list(row) for row in volumes], index=dates, columns=pd.Index(symbols))
    return FactorData(volume=volume)


def _make_turnover_data(turnovers: list[list[float]]) -> FactorData:
    dates = pd.date_range("2024-01-01", periods=len(turnovers), freq="B")
    symbols = [f"S{i}" for i in range(len(turnovers[0]))]
    turnover = pd.DataFrame(
        [list(row) for row in turnovers], index=dates, columns=pd.Index(symbols)
    )
    return FactorData(turnover_rate=turnover)


# ---- momentum_20 黄金值 ----


def test_momentum_20_golden_values():
    """momentum_20 黄金值：close.pct_change(20)。"""
    prices = [[100.0 + i * 0.5] for i in range(25)]

    data = _make_close_data(prices)
    result = momentum_20(data, {"window": 20})

    assert result.iloc[19].isna().all()
    expected_20 = (100.0 + 20 * 0.5) / 100.0 - 1
    assert abs(result.iloc[20, 0] - expected_20) < 1e-10
    expected_24 = (100.0 + 24 * 0.5) / (100.0 + 4 * 0.5) - 1
    assert abs(result.iloc[24, 0] - expected_24) < 1e-10


def test_momentum_20_flat_prices():
    """平坦价格 → 动量 = 0。"""
    prices = [[100.0]] * 25
    data = _make_close_data(prices)
    result = momentum_20(data, {"window": 20})
    assert (result.iloc[20:] == 0.0).all().all()


def test_momentum_20_negative():
    """下跌 → 负动量。"""
    prices = [[100.0 - i * 0.5] for i in range(25)]
    data = _make_close_data(prices)
    result = momentum_20(data, {"window": 20})
    assert (result.iloc[20:] < 0).all().all()


# ---- ma_cross 黄金值 ----


def test_ma_cross_golden_values():
    """ma_cross 黄金值：MA5/MA20 - 1。"""
    prices = [[float(100 + i)] for i in range(25)]
    data = _make_close_data(prices)
    result = ma_cross(data, {"short_window": 5, "long_window": 20})

    assert result.iloc[18].isna().all()

    ma5_20 = sum(100 + i for i in range(16, 21)) / 5
    ma20_20 = sum(100 + i for i in range(1, 21)) / 20
    expected = ma5_20 / ma20_20 - 1
    assert abs(result.iloc[20, 0] - expected) < 1e-10


def test_ma_cross_uptrend():
    """上升趋势 → 正值。"""
    prices = [[float(100 + i)] for i in range(30)]
    data = _make_close_data(prices)
    result = ma_cross(data, {"short_window": 5, "long_window": 20})
    assert (result.iloc[20:] > 0).all().all()


def test_ma_cross_downtrend():
    """下降趋势 → 负值。"""
    prices = [[float(100 - i)] for i in range(30)]
    data = _make_close_data(prices)
    result = ma_cross(data, {"short_window": 5, "long_window": 20})
    assert (result.iloc[20:] < 0).all().all()


# ---- rsi_14 黄金值 ----


def test_rsi_14_golden_values():
    """rsi_14 黄金值：Wilder RSI → (RSI-50)/50。"""
    prices = [[100.0 + i] for i in range(30)]

    data = _make_close_data(prices)
    result = rsi_14(data, {"window": 14})

    assert result.iloc[13].isna().all()

    last_val = result.iloc[29, 0]
    assert -1.0 <= last_val <= 1.0
    assert last_val > 0.5


def test_rsi_14_all_up():
    """全部上涨 → RSI 接近 100 → 输出接近 1。"""
    prices = [[float(100 + i)] for i in range(30)]
    data = _make_close_data(prices)
    result = rsi_14(data, {"window": 14})
    assert result.iloc[29, 0] > 0.8


def test_rsi_14_all_down():
    """全部下跌 → RSI 接近 0 → 输出接近 -1。"""
    prices = [[float(100 - i)] for i in range(30)]
    data = _make_close_data(prices)
    result = rsi_14(data, {"window": 14})
    assert result.iloc[29, 0] < -0.8


def test_rsi_factor_matches_shared_chart_indicator():
    data = _make_close_data([[100.0 + i * 0.3 - (i % 4)] for i in range(40)])
    factor = rsi_14(data, {"window": 14})
    chart = wilder_rsi(data.qfq_close["S0"], window=14)

    pd.testing.assert_series_equal(factor["S0"], (chart - 50) / 50, check_names=False)


# ---- volume_ratio_5 黄金值 ----


def test_volume_ratio_5_golden_values():
    """volume_ratio_5 黄金值：V5 / mean(V20)。"""
    volumes = [[1000.0] for _ in range(20)] + [[2000.0] for _ in range(5)]

    data = _make_volume_data(volumes)
    result = volume_ratio_5(data, {"short_window": 5, "long_window": 20})

    assert result.iloc[18].isna().all()

    v5 = sum(2000.0 for _ in range(5)) / 5
    v20 = (sum(1000.0 for _ in range(15)) + sum(2000.0 for _ in range(5))) / 20
    expected = v5 / v20
    assert abs(result.iloc[24, 0] - expected) < 1e-10


def test_volume_ratio_5_stable():
    """稳定成交量 → 量比 = 1。"""
    volumes = [[1000.0]] * 30
    data = _make_volume_data(volumes)
    result = volume_ratio_5(data, {"short_window": 5, "long_window": 20})
    assert abs(result.iloc[29, 0] - 1.0) < 1e-10


def test_volume_ratio_5_spike():
    """放量 → 量比 > 1。"""
    volumes = [[1000.0] for _ in range(20)] + [[5000.0] for _ in range(5)]
    data = _make_volume_data(volumes)
    result = volume_ratio_5(data, {"short_window": 5, "long_window": 20})
    assert result.iloc[24, 0] > 1.5


# ---- turnover_5d 黄金值 ----


def test_turnover_5d_golden_values():
    """turnover_5d 黄金值：5 日均换手率。"""
    turnovers = [[float(i)] for i in range(10)]
    data = _make_turnover_data(turnovers)
    result = turnover_5d(data, {"window": 5})

    assert result.iloc[3].isna().all()

    expected = sum(range(5)) / 5
    assert abs(result.iloc[4, 0] - expected) < 1e-10

    expected_9 = sum(range(5, 10)) / 5
    assert abs(result.iloc[9, 0] - expected_9) < 1e-10


def test_turnover_5d_constant():
    """恒定换手率 → 均值不变。"""
    turnovers = [[5.0]] * 10
    data = _make_turnover_data(turnovers)
    result = turnover_5d(data, {"window": 5})
    assert abs(result.iloc[9, 0] - 5.0) < 1e-10


def test_turnover_5d_increasing():
    """递增换手率 → 均值递增。"""
    turnovers = [[float(i)] for i in range(10)]
    data = _make_turnover_data(turnovers)
    result = turnover_5d(data, {"window": 5})
    assert result.iloc[5, 0] < result.iloc[9, 0]


# ---- 增量重算一致性 ----


def test_recompute_deterministic():
    """同一输入重算结果一致。"""
    prices = [[100.0 + i * 0.5] for i in range(25)]
    data = _make_close_data(prices)
    r1 = momentum_20(data, {"window": 20})
    r2 = momentum_20(data, {"window": 20})
    pd.testing.assert_frame_equal(r1, r2)


# ---- 因子值存储 ----


def test_store_and_load_factor_values(tmp_path):
    """因子值存储 + 加载。"""
    dates = pd.date_range("2024-01-01", periods=3, freq="B")
    symbols = ["S1", "S2"]
    values = pd.DataFrame(
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
        index=dates,
        columns=pd.Index(symbols),
    )

    n = store_factor_values(tmp_path, "test_factor", values)
    assert n == 6

    loaded = load_factor_values(tmp_path, "test_factor")
    assert loaded.shape == (3, 2)
    assert abs(loaded.iloc[0, 0] - 0.1) < 1e-10


def test_incremental_compute(tmp_path):
    """增量重算：只写入新日期。"""
    dates1 = pd.date_range("2024-01-01", periods=3, freq="B")
    values1 = pd.DataFrame(
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
        index=dates1,
        columns=pd.Index(["S1", "S2"]),
    )
    store_factor_values(tmp_path, "test_factor", values1)

    dates2 = pd.date_range("2024-01-01", periods=5, freq="B")
    values2 = pd.DataFrame(
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6], [0.7, 0.8], [0.9, 1.0]],
        index=dates2,
        columns=pd.Index(["S1", "S2"]),
    )

    written = incremental_compute(tmp_path, "test_factor", values2)
    assert len(written) == 2

    stored_dates = get_stored_dates(tmp_path, "test_factor")
    assert len(stored_dates) == 5


def test_historical_values_unchanged(tmp_path):
    """历史值不变：增量重算不覆盖已有数据。"""
    dates1 = pd.date_range("2024-01-01", periods=3, freq="B")
    values1 = pd.DataFrame(
        [[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]],
        index=dates1,
        columns=pd.Index(["S1", "S2"]),
    )
    store_factor_values(tmp_path, "test_factor", values1)

    dates2 = pd.date_range("2024-01-01", periods=5, freq="B")
    values2 = pd.DataFrame(
        [[99.0, 99.0], [99.0, 99.0], [99.0, 99.0], [7.0, 8.0], [9.0, 10.0]],
        index=dates2,
        columns=pd.Index(["S1", "S2"]),
    )
    incremental_compute(tmp_path, "test_factor", values2)

    loaded = load_factor_values(tmp_path, "test_factor")
    assert abs(loaded.iloc[0, 0] - 1.0) < 1e-10
    assert abs(loaded.iloc[1, 0] - 3.0) < 1e-10
    assert abs(loaded.iloc[4, 0] - 9.0) < 1e-10


def test_duckdb_query(tmp_path):
    """DuckDB 查询可用。"""
    pytest.importorskip("duckdb")

    dates = pd.date_range("2024-01-01", periods=3, freq="B")
    values = pd.DataFrame(
        [[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]],
        index=dates,
        columns=pd.Index(["S1", "S2"]),
    )
    store_factor_values(tmp_path, "test_factor", values)

    from quant.factor.storage import query_factor_duckdb

    result = query_factor_duckdb(tmp_path, "test_factor", symbols=["S1"])
    assert len(result) == 3
    assert all(result["symbol"] == "S1")
