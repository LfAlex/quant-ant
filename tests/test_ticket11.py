"""票 11 测试：预处理流水线完整性、边界情形、中性化验证。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData
from quant.factor.preprocess import (
    apply_preprocess,
    fill_nan_median,
    neutralize_industry,
    neutralize_size,
    winsorize,
    zscore,
)


def test_winsorize_removes_extremes():
    """去极值：截面内超限值被截断。"""
    df = pd.DataFrame([[1.0, 2.0, 3.0, 100.0, 2.5, 3.5, 2.8]], columns=list("ABCDEFG"))
    result = winsorize(df, n_std=3.0)
    assert result.iloc[0].max() < 100.0
    assert result.iloc[0].min() > 0.5


def test_winsorize_all_nan_passthrough():
    """全 NaN 截面直通。"""
    df = pd.DataFrame([[np.nan, np.nan, np.nan]])
    result = winsorize(df)
    pd.testing.assert_frame_equal(result, df)


def test_winsorize_single_value_passthrough():
    """单值截面（MAD=0）直通。"""
    df = pd.DataFrame([[5.0, 5.0, 5.0]])
    result = winsorize(df)
    pd.testing.assert_frame_equal(result, df)


def test_zscore_normalizes():
    """标准化后截面均值≈0、标准差≈1。"""
    df = pd.DataFrame([list(range(1, 11))], columns=list("ABCDEFGHIJ"))
    result = zscore(df)
    assert abs(result.iloc[0].mean()) < 1e-10
    assert abs(result.iloc[0].std() - 1.0) < 1e-10


def test_zscore_zero_std():
    """标准差=0 时填 0。"""
    df = pd.DataFrame([[5.0, 5.0, 5.0]])
    result = zscore(df)
    assert (result.iloc[0] == 0.0).all()


def test_zscore_all_nan_passthrough():
    """全 NaN 截面直通。"""
    df = pd.DataFrame([[np.nan, np.nan, np.nan]])
    result = zscore(df)
    assert result.isna().all().all()


def test_zscore_cross_sectional_per_date():
    """每个交易日独立做截面标准化（列方向不跨日统计）。"""
    df = pd.DataFrame(
        [[1.0, 2.0, 3.0], [10.0, 20.0, 30.0]],
        index=[date(2024, 1, 2), date(2024, 1, 3)],
        columns=list("ABC"),
    )
    result = zscore(df)
    assert abs(result.loc[date(2024, 1, 2)].mean()) < 1e-10
    assert abs(result.loc[date(2024, 1, 3)].mean()) < 1e-10
    pd.testing.assert_series_equal(
        result.loc[date(2024, 1, 2)],
        result.loc[date(2024, 1, 3)],
        check_names=False,
    )


def test_fill_nan_median():
    """NaN 填充为截面中位数。"""
    df = pd.DataFrame([[1.0, np.nan, 3.0, np.nan, 5.0]])
    result = fill_nan_median(df)
    assert result.iloc[0, 1] == 3.0
    assert result.iloc[0, 3] == 3.0
    assert not result.isna().any().any()


def test_neutralize_industry_coefficients_near_zero():
    """中性化后因子值对行业哑变量回归系数≈0。"""
    dates = pd.date_range("2024-01-01", periods=3, freq="B")
    symbols = [f"S{i}" for i in range(20)]

    np.random.seed(42)
    factor_values = pd.DataFrame(
        np.random.randn(3, 20),
        index=dates,
        columns=pd.Index(symbols),
    )

    industry_df = pd.DataFrame(index=dates, columns=pd.Index(symbols))
    for dt in dates:
        for i, s in enumerate(symbols):
            industry_df.loc[dt, s] = "Tech" if i < 10 else "Finance"

    data = FactorData(industry=industry_df)
    result = neutralize_industry(factor_values, data)

    for dt in dates:
        y = result.loc[dt].dropna()
        ind = industry_df.loc[dt]
        common = y.index.intersection(ind.dropna().index)
        if len(common) < 3:
            continue
        dummies = pd.get_dummies(ind[common], dtype=float)
        if dummies.shape[1] < 2:
            continue
        x = dummies.values
        beta, _, _, _ = np.linalg.lstsq(x, y[common].values, rcond=None)
        for b in beta:
            assert abs(b) < 0.5, f"回归系数 {b} 不接近 0"


def test_neutralize_industry_single_stock():
    """单票行业（只有一个分类）跳过该日。"""
    dates = pd.date_range("2024-01-01", periods=1, freq="B")
    symbols = ["S1"]
    factor_values = pd.DataFrame([[1.0]], index=dates, columns=pd.Index(symbols))
    industry_df = pd.DataFrame({"S1": ["Tech"]}, index=dates)
    data = FactorData(industry=industry_df)

    result = neutralize_industry(factor_values, data)
    pd.testing.assert_frame_equal(result, factor_values)


def test_neutralize_industry_few_stocks():
    """截面不足 3 只股票跳过该日。"""
    dates = pd.date_range("2024-01-01", periods=1, freq="B")
    symbols = ["S1", "S2"]
    factor_values = pd.DataFrame([[1.0, 2.0]], index=dates, columns=pd.Index(symbols))
    industry_df = pd.DataFrame({"S1": ["Tech"], "S2": ["Finance"]}, index=dates)
    data = FactorData(industry=industry_df)

    result = neutralize_industry(factor_values, data)
    pd.testing.assert_frame_equal(result, factor_values)


def test_neutralize_size_coefficients_near_zero():
    """市值中性化后因子值对 ln(mv) 回归系数≈0。"""
    dates = pd.date_range("2024-01-01", periods=3, freq="B")
    symbols = [f"S{i}" for i in range(20)]

    np.random.seed(42)
    circ_mv = pd.DataFrame(
        np.random.exponential(1e10, (3, 20)),
        index=dates,
        columns=pd.Index(symbols),
    )

    ln_mv = np.log(circ_mv)
    factor_values = 0.8 * ln_mv + np.random.randn(3, 20) * 0.1

    data = FactorData(circ_mv=circ_mv)
    result = neutralize_size(factor_values, data)

    for dt in dates:
        y = result.loc[dt].dropna()
        mv = circ_mv.loc[dt]
        common = y.index.intersection(mv.dropna().index)
        if len(common) < 3:
            continue
        ln_mv_vals = np.log(mv[common].values.astype(float))
        x = np.column_stack([ln_mv_vals, np.ones(len(ln_mv_vals))])
        beta, _, _, _ = np.linalg.lstsq(x, y[common].values, rcond=None)
        assert abs(beta[0]) < 0.1, f"市值回归系数 {beta[0]} 不接近 0"


def test_apply_preprocess_empty_pipeline():
    """空 pipeline 直通返回原 DataFrame。"""
    df = pd.DataFrame({"A": [1.0, 2.0, 3.0]})
    result = apply_preprocess(df, [])
    pd.testing.assert_frame_equal(result, df)


def test_apply_preprocess_configurable_steps():
    """步骤可配置组合。"""
    df = pd.DataFrame([[1.0, 2.0, 3.0, 100.0, 5.0]])

    result1 = apply_preprocess(df, ["winsorize"])
    assert result1.iloc[0].max() < 100.0

    result2 = apply_preprocess(df, ["zscore"])
    assert abs(result2.iloc[0].mean()) < 1e-10

    result3 = apply_preprocess(df, ["winsorize", "zscore"])
    assert result3.iloc[0].max() < 100.0
    assert abs(result3.iloc[0].mean()) < 1e-10


def test_apply_preprocess_unknown_step():
    """未知步骤抛出 ValueError。"""
    df = pd.DataFrame({"A": [1.0, 2.0, 3.0]})
    try:
        apply_preprocess(df, ["unknown_step"])
        raise AssertionError("应抛出 ValueError")
    except ValueError as e:
        assert "unknown_step" in str(e)


def test_apply_preprocess_neutralize_requires_data():
    """中性化步骤需要 FactorData。"""
    df = pd.DataFrame({"A": [1.0, 2.0, 3.0]})
    try:
        apply_preprocess(df, ["neutralize_industry"], data=None)
        raise AssertionError("应抛出 ValueError")
    except ValueError as e:
        assert "FactorData" in str(e)


def test_preprocess_full_pipeline():
    """完整流水线：去极值 → 标准化 → 中性化。"""
    dates = pd.date_range("2024-01-01", periods=5, freq="B")
    symbols = [f"S{i}" for i in range(20)]

    np.random.seed(42)
    factor_values = pd.DataFrame(
        np.random.randn(5, 20) * 10,
        index=dates,
        columns=pd.Index(symbols),
    )
    factor_values.iloc[0, 0] = 1000.0

    industry_df = pd.DataFrame(index=dates, columns=pd.Index(symbols))
    for dt in dates:
        for i, s in enumerate(symbols):
            industry_df.loc[dt, s] = "Tech" if i < 10 else "Finance"

    data = FactorData(industry=industry_df)
    result = apply_preprocess(
        factor_values,
        ["winsorize", "zscore", "neutralize_industry"],
        data=data,
    )

    assert result.shape == factor_values.shape
    assert not result.isna().all().all()


def test_preprocess_params_in_metadata():
    """参数（阈值/分位/是否中性化）写入因子元数据。"""
    from quant.factor.registry import FactorSpec

    spec = FactorSpec(
        name="test_factor",
        category="tech",
        func_name="test.func",
        display_name="测试因子",
        description="定义、计算、数据和判断意义完整的测试说明。",
        params={"window": 20, "winsorize_n_std": 3.0},
        preprocess=["winsorize", "zscore", "neutralize_industry"],
    )

    assert spec.params["winsorize_n_std"] == 3.0
    assert "neutralize_industry" in spec.preprocess
