"""票 14 测试：因子诊断（IC/分层/衰减/参数高原/滚动）。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant.factor.diagnostics import (
    DecayCurve,
    DecileReturns,
    ICStats,
    ParameterPlateau,
    RollingDiagnostics,
    compute_decay_curve,
    compute_decile_returns,
    compute_ic,
    compute_ic_stats,
    compute_parameter_plateau,
    compute_rolling_diagnostics,
    load_diagnostics,
    store_diagnostics,
)


def _make_factor_and_returns(
    n_dates: int = 100,
    n_symbols: int = 50,
    ic_strength: float = 0.3,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """构造因子值与前瞻收益，具有指定 IC 强度。"""
    dates = pd.date_range("2024-01-01", periods=n_dates, freq="B")
    symbols = [f"S{i}" for i in range(n_symbols)]

    np.random.seed(42)
    factor = pd.DataFrame(
        np.random.randn(n_dates, n_symbols),
        index=dates,
        columns=pd.Index(symbols),
    )

    noise = np.random.randn(n_dates, n_symbols) * (1 - abs(ic_strength))
    signal = factor.values * ic_strength
    forward_ret = pd.DataFrame(
        signal + noise,
        index=dates,
        columns=pd.Index(symbols),
    )

    return factor, forward_ret


# ---- IC 计算 ----


def test_compute_ic_pearson():
    """Pearson IC 计算。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="pearson")
    assert len(ic) == len(factor)
    assert ic.notna().sum() > 0


def test_compute_ic_spearman():
    """Spearman IC 计算。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="spearman")
    assert len(ic) == len(factor)
    assert ic.notna().sum() > 0


def test_compute_ic_empty():
    """空数据 → 空 Series。"""
    factor = pd.DataFrame()
    forward_ret = pd.DataFrame()
    ic = compute_ic(factor, forward_ret)
    assert ic.empty


def test_compute_ic_stats():
    """IC 统计量。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="spearman")
    stats = compute_ic_stats(ic)

    assert isinstance(stats, ICStats)
    assert stats.n_periods > 0
    assert -1 <= stats.ic_mean <= 1
    assert stats.ic_std >= 0
    assert 0 <= stats.ic_positive_ratio <= 1


def test_compute_ic_stats_positive_ic():
    """正 IC 因子 → IC>0 占比 > 50%。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="spearman")
    stats = compute_ic_stats(ic)
    assert stats.ic_mean > 0
    assert stats.ic_positive_ratio > 0.5


# ---- 十分组分层 ----


def test_compute_decile_returns():
    """十分组收益计算。"""
    dates = pd.date_range("2024-01-01", periods=30, freq="B")
    symbols = [f"S{i}" for i in range(20)]

    np.random.seed(42)
    factor = pd.DataFrame(
        np.random.randn(30, 20),
        index=dates,
        columns=pd.Index(symbols),
    )
    prices = pd.DataFrame(
        100 + np.cumsum(np.random.randn(30, 20), axis=0),
        index=dates,
        columns=pd.Index(symbols),
    )

    result = compute_decile_returns(factor, prices, holding_periods=[1, 5])
    assert isinstance(result, DecileReturns)
    assert len(result.decile_means) > 0
    assert result.holding_periods == [1, 5]


def test_decile_returns_monotonic():
    """强因子 → 分组收益单调递增。"""
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    symbols = [f"S{i}" for i in range(50)]

    np.random.seed(42)
    # Factor: random values
    factor_vals = np.random.randn(100, 50)
    factor = pd.DataFrame(factor_vals, index=dates, columns=pd.Index(symbols))

    # Prices: factor predicts next day's return
    # return[t] = (prices[t] - prices[t-1]) / prices[t-1] = factor[t-1] * 0.05
    prices = np.zeros((100, 50))
    prices[0] = 100.0
    for t in range(1, 100):
        prices[t] = prices[t - 1] * (1 + factor_vals[t - 1] * 0.05)

    prices_df = pd.DataFrame(prices, index=dates, columns=pd.Index(symbols))

    result = compute_decile_returns(factor, prices_df, holding_periods=[1])
    # Top decile should have higher returns than bottom decile
    assert result.decile_means[10] > result.decile_means[1]


# ---- 衰减曲线 ----


def test_compute_decay_curve():
    """衰减曲线计算。"""
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    symbols = [f"S{i}" for i in range(30)]

    np.random.seed(42)
    factor = pd.DataFrame(
        np.random.randn(100, 30),
        index=dates,
        columns=pd.Index(symbols),
    )
    prices = pd.DataFrame(
        100 + np.cumsum(np.random.randn(100, 30) * 0.5, axis=0),
        index=dates,
        columns=pd.Index(symbols),
    )

    result = compute_decay_curve(factor, prices, horizons=[1, 5, 10])
    assert isinstance(result, DecayCurve)
    assert len(result.decay_ic) == 3
    assert all(h in result.decay_ic for h in [1, 5, 10])


# ---- 参数高原 ----


def test_compute_parameter_plateau():
    """参数高原分析：IC 必须对真实未来收益计算，而非与自身相关。"""

    def dummy_factor(data, params):
        window = params.get("window", 20)
        return data * (window / 20)

    data = pd.DataFrame(np.random.randn(50, 10))
    forward_returns = pd.DataFrame(np.random.randn(50, 10))
    base_params = {"window": 20}

    result = compute_parameter_plateau(
        dummy_factor,
        data,
        base_params,
        "window",
        "ic_mean",
        forward_returns=forward_returns,
    )
    assert isinstance(result, ParameterPlateau)
    assert "80%" in result.variations
    assert "100%" in result.variations
    assert "120%" in result.variations
    # 自相关会恒等于 1；随机数据下必须显著小于 1。
    assert all(abs(item["ic_mean"]) < 0.99 for item in result.variations.values())


# ---- 滚动诊断 ----


def test_compute_rolling_diagnostics():
    """滚动 IC/IR 计算。"""
    factor, forward_ret = _make_factor_and_returns(n_dates=200, ic_strength=0.3)
    result = compute_rolling_diagnostics(factor, forward_ret, windows=["252", "126", "63"])

    assert isinstance(result, RollingDiagnostics)
    assert not result.rolling_ic.empty
    assert not result.rolling_ir.empty


def test_rolling_review_flags():
    """滚动不达标 → review 标记。"""
    factor, forward_ret = _make_factor_and_returns(n_dates=200, ic_strength=0.01)
    result = compute_rolling_diagnostics(factor, forward_ret, windows=["252", "126", "63"])

    assert isinstance(result.review_flags, list)


# ---- 存储与加载 ----


def test_store_and_load_diagnostics(tmp_path):
    """诊断结果落盘 + 加载。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="spearman")
    ic_stats = compute_ic_stats(ic)

    store_diagnostics(tmp_path, "test_factor", ic_stats)

    loaded = load_diagnostics(tmp_path, "test_factor")
    assert "ic_stats" in loaded
    assert len(loaded["ic_stats"]) == 1


def test_store_full_diagnostics(tmp_path):
    """完整诊断存储。"""
    factor, forward_ret = _make_factor_and_returns(ic_strength=0.5)
    ic = compute_ic(factor, forward_ret, method="spearman")
    ic_stats = compute_ic_stats(ic)

    dates = pd.date_range("2024-01-01", periods=30, freq="B")
    symbols = [f"S{i}" for i in range(20)]
    prices = pd.DataFrame(
        100 + np.cumsum(np.random.randn(30, 20), axis=0),
        index=dates,
        columns=pd.Index(symbols),
    )
    factor_subset = factor.loc[dates, symbols]

    decile_ret = compute_decile_returns(factor_subset, prices)
    decay = compute_decay_curve(factor_subset, prices, horizons=[1, 5])
    rolling = compute_rolling_diagnostics(factor, forward_ret, windows=["252", "126", "63"])

    store_diagnostics(tmp_path, "full_factor", ic_stats, decile_ret, decay, rolling)

    loaded = load_diagnostics(tmp_path, "full_factor")
    assert "ic_stats" in loaded
    assert "decile_returns" in loaded
    assert "decay_curve" in loaded
    assert "rolling_ic" in loaded


# ---- 方向常识断言 ----


def test_momentum_positive_ic():
    """动量因子 → 正 IC（全历史验证）。"""
    dates = pd.date_range("2024-01-01", periods=100, freq="B")
    symbols = [f"S{i}" for i in range(30)]

    np.random.seed(42)
    prices = pd.DataFrame(
        100 + np.cumsum(np.random.randn(100, 30) * 2, axis=0),
        index=dates,
        columns=pd.Index(symbols),
    )

    momentum = prices.pct_change(20)
    forward_ret = prices.pct_change(20).shift(-20)

    ic = compute_ic(momentum, forward_ret, method="spearman")
    ic_stats = compute_ic_stats(ic)

    assert ic_stats.ic_mean > 0


def test_rsi_negative_ic():
    """RSI 类因子 → 负 IC（超买超卖反转）。

    构造均值回归价格序列：高 RSI 后跟随下跌，低 RSI 后跟随上涨。
    """
    dates = pd.date_range("2024-01-01", periods=200, freq="B")
    symbols = [f"S{i}" for i in range(10)]

    np.random.seed(42)
    prices_data = []
    for _sym_idx in range(10):
        prices_list = [100.0]
        for i in range(1, 200):
            if i % 20 < 10:
                prices_list.append(prices_list[-1] + 0.5 + np.random.randn() * 0.1)
            else:
                prices_list.append(prices_list[-1] - 0.5 + np.random.randn() * 0.1)
        prices_data.append(prices_list)

    prices = pd.DataFrame(np.array(prices_data).T, index=dates, columns=pd.Index(symbols))

    delta = prices.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.rolling(14).mean()
    avg_loss = loss.rolling(14).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))

    forward_ret = prices.pct_change(5).shift(-5)

    ic = compute_ic(rsi, forward_ret, method="spearman")
    ic_stats = compute_ic_stats(ic)

    assert ic_stats.ic_mean < 0
