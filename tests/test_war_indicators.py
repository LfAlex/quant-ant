"""票 73：战法手册指标底表因子的黄金值测试。"""

from __future__ import annotations

import math

import pandas as pd

from quant.factor.bootstrap import discover_factor_specs
from quant.factor.engine import FactorData
from quant.factor.factors.rps import rps_20
from quant.factor.factors.trend import (
    above_ma250,
    bias_20,
    ma250_rising,
    ma_bull_alignment,
    ma_spread_5_10_20,
)
from quant.factor.factors.volatility import (
    atr_pct_14,
    boll_bw_20,
    donchian_breakdown_10,
    donchian_breakout_20,
    smma,
)
from quant.factor.factors.volume import kv_prev5, vwap_dev_pct


def _frame(rows: list[list[float]], symbols: list[str] | None = None) -> pd.DataFrame:
    dates = pd.date_range("2024-01-01", periods=len(rows), freq="B")
    columns = symbols or [f"S{i}" for i in range(len(rows[0]))]
    return pd.DataFrame([list(row) for row in rows], index=dates, columns=pd.Index(columns))


def _close_data(rows: list[list[float]]) -> FactorData:
    return FactorData(qfq_close=_frame(rows))


def test_war_indicators_registered():
    specs = {spec.name: spec for spec in discover_factor_specs()}
    expected = {
        "ma_spread_5_10_20",
        "ma_bull_alignment",
        "bias_20",
        "above_ma250",
        "ma250_rising",
        "atr_pct_14",
        "boll_bw_20",
        "donchian_breakout_20",
        "donchian_breakdown_10",
        "kv_prev5",
        "vwap_dev_pct",
        "rps_20",
    }
    assert expected <= specs.keys()
    for name in expected - {"rps_20"}:
        assert specs[name].preprocess == []
    assert specs["rps_20"].preprocess == ["zscore"]


def test_ma_spread_golden_values():
    prices = [[float(100 + i)] for i in range(25)]
    result = ma_spread_5_10_20(_close_data(prices), {})

    assert result.iloc[18].isna().all()
    expected_19 = (117 - 109.5) / 109.5 * 100
    assert abs(result.iloc[19, 0] - expected_19) < 1e-9
    expected_24 = (122 - 114.5) / 114.5 * 100
    assert abs(result.iloc[24, 0] - expected_24) < 1e-9


def test_ma_spread_flat_is_zero():
    prices = [[100.0] for _ in range(30)]
    result = ma_spread_5_10_20(_close_data(prices), {})
    assert abs(result.iloc[29, 0]) < 1e-12


def test_ma_spread_is_per_symbol():
    prices = [[10.0, 1000.0] for _ in range(30)]
    result = ma_spread_5_10_20(_close_data(prices), {})
    assert abs(result.iloc[29, 0]) < 1e-12
    assert abs(result.iloc[29, 1]) < 1e-12


def test_ma_bull_alignment_up_and_down():
    up = ma_bull_alignment(_close_data([[float(100 + i)] for i in range(70)]), {})
    down = ma_bull_alignment(_close_data([[float(300 - i)] for i in range(70)]), {})
    assert up.iloc[58].isna().all()
    assert up.iloc[69, 0] == 1.0
    assert down.iloc[69, 0] == 0.0


def test_bias_20_golden_values():
    prices = [[float(100 + i)] for i in range(25)]
    result = bias_20(_close_data(prices), {"window": 20})
    assert result.iloc[18].isna().all()
    expected = (124 - 114.5) / 114.5 * 100
    assert abs(result.iloc[24, 0] - expected) < 1e-9


def test_yearline_state():
    up = _close_data([[float(100 + i)] for i in range(280)])
    above_up = above_ma250(up, {})
    rising_up = ma250_rising(up, {})

    assert above_up.iloc[248].isna().all()
    assert above_up.iloc[249, 0] == 1.0
    assert rising_up.iloc[249].isna().all()
    assert rising_up.iloc[269, 0] == 1.0

    down = _close_data([[float(1000 - i)] for i in range(280)])
    assert above_ma250(down, {}).iloc[269, 0] == 0.0
    assert ma250_rising(down, {}).iloc[269, 0] == 0.0


def test_smma_uses_simple_mean_seed():
    values = pd.Series([math.nan] + [2.0] * 14 + [5.0])
    result = smma(values, 14)
    assert result.iloc[13] != result.iloc[13]  # NaN
    assert abs(result.iloc[14] - 2.0) < 1e-12
    assert abs(result.iloc[15] - (13 * 2.0 + 5.0) / 14) < 1e-12


def test_atr_pct_14_golden_values():
    rows = 16
    high = [[101.0] for _ in range(rows)]
    low = [[99.0] for _ in range(rows)]
    close = [[100.0] for _ in range(rows)]
    high[15] = [104.0]
    data = FactorData(qfq_high=_frame(high), qfq_low=_frame(low), qfq_close=_frame(close))

    result = atr_pct_14(data, {"window": 14})
    assert result.iloc[13].isna().all()
    assert abs(result.iloc[14, 0] - 2.0) < 1e-12
    assert abs(result.iloc[15, 0] - (31.0 / 14)) < 1e-12


def test_boll_bw_20_uses_population_std():
    prices = [[100.0] for _ in range(19)] + [[120.0]]
    result = boll_bw_20(_close_data(prices), {"window": 20})
    expected = 4 * math.sqrt(19.0) / 101.0
    assert result.iloc[18].isna().all()
    assert abs(result.iloc[19, 0] - expected) < 1e-12

    flat = boll_bw_20(_close_data([[100.0] for _ in range(25)]), {"window": 20})
    assert abs(flat.iloc[24, 0]) < 1e-12


def test_donchian_excludes_current_bar():
    rows = 25
    high = [[10.0] for _ in range(rows)]
    low = [[9.0] for _ in range(rows)]
    close = [[9.0] for _ in range(rows)]
    high[21] = [11.0]
    close[21] = [10.5]
    close[23] = [8.5]
    data = FactorData(qfq_high=_frame(high), qfq_low=_frame(low), qfq_close=_frame(close))

    breakout = donchian_breakout_20(data, {"window": 20})
    assert breakout.iloc[19].isna().all()
    assert breakout.iloc[20, 0] == 0.0
    assert breakout.iloc[21, 0] == 1.0
    assert breakout.iloc[22, 0] == 0.0

    breakdown = donchian_breakdown_10(data, {"window": 10})
    assert breakdown.iloc[8].isna().all()
    assert breakdown.iloc[21, 0] == 0.0
    assert breakdown.iloc[23, 0] == 1.0


def test_kv_prev5_excludes_current_bar():
    volumes = [[100.0] for _ in range(5)] + [[200.0]] + [[100.0] for _ in range(19)]
    result = kv_prev5(FactorData(volume=_frame(volumes)), {"window": 5})
    assert result.iloc[4].isna().all()
    assert abs(result.iloc[5, 0] - 2.0) < 1e-12
    assert abs(result.iloc[6, 0] - 100.0 / 120.0) < 1e-12


def test_vwap_dev_pct_uses_raw_amount_over_shares():
    data = FactorData(
        raw_close=_frame([[105.0], [100.0]]),
        volume=_frame([[10.0], [10.0]]),
        amount=_frame([[100000.0], [100000.0]]),
    )
    result = vwap_dev_pct(data, {})
    assert abs(result.iloc[0, 0] - 5.0) < 1e-12
    assert abs(result.iloc[1, 0]) < 1e-12


def test_rps_20_cross_sectional_rank():
    rows = [[float(100 + i), float(200 - i)] for i in range(25)]
    result = rps_20(_close_data(rows), {"window": 20})
    assert result.iloc[19].isna().all()
    assert abs(result.iloc[20, 0] - 1.0) < 1e-12
    assert abs(result.iloc[20, 1] - 0.5) < 1e-12
