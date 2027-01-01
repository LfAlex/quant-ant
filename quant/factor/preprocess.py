"""因子预处理流水线：去极值 → 标准化 → 中性化。

支持的预处理步骤：winsorize, zscore, negate, neutralize_industry, neutralize_size, fill_nan_median。
NaN 策略：截面排名置中位（fill_nan_median）；登记在元数据。
规格：详细设计 §6.3。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from quant.factor.engine import FactorData


def winsorize(df: pd.DataFrame, n_std: float = 3.0) -> pd.DataFrame:
    """MAD 去极值（截面）：每行（同一交易日）内截断 median ± n_std·1.4826·MAD。

    边界情形：
    - 有效值不足 2 个的行：直通
    - MAD=0（该截面所有值相同）：直通
    """
    result = df.copy()
    if result.empty:
        return result

    median = result.median(axis=1)
    mad = cast(pd.Series, result.sub(median, axis=0).abs().median(axis=1))
    scale = n_std * 1.4826 * mad
    valid = (scale > 0) & scale.notna()
    if not valid.any():
        return result

    clipped = result.clip(lower=median - scale, upper=median + scale, axis=0)
    result.loc[valid] = clipped.loc[valid]
    return result


def zscore(df: pd.DataFrame) -> pd.DataFrame:
    """Z-score 标准化（截面）：每行内均值 0、标准差 1。

    边界情形：
    - 有效值不足 2 个的行：直通
    - 标准差=0（该截面所有值相同）：非 NaN 位置填 0
    """
    result = df.copy()
    if result.empty:
        return result

    counts = result.notna().sum(axis=1)
    mean = result.mean(axis=1)
    std = cast(pd.Series, result.std(axis=1))

    skip = counts < 2
    normalized = result.sub(mean, axis=0).div(std, axis=0)
    zero_std = ((std == 0) | std.isna()) & ~skip
    if zero_std.any():
        rows = result.loc[zero_std]
        normalized.loc[zero_std] = rows.where(rows.isna(), 0.0)
    if skip.any():
        normalized.loc[skip] = result.loc[skip]
    return normalized


def negate(df: pd.DataFrame) -> pd.DataFrame:
    """取反：用于反转类因子（如 RSI 低值高分）。"""
    return -df


def fill_nan_median(df: pd.DataFrame) -> pd.DataFrame:
    """NaN 填充（截面）：每行内按该截面中位数填充。

    用于预处理后仍有 NaN 的情况（如中性化残差）。
    """
    if df.empty:
        return df.copy()
    median = df.median(axis=1)
    return df.T.fillna(median).T


def neutralize_industry(
    df: pd.DataFrame,
    data: FactorData,
) -> pd.DataFrame:
    """行业中性化：对每个截面日，按行业哑变量回归取残差。

    边界情形：
    - 截面不足 3 只股票：跳过该日
    - 单票行业（只有一个行业分类）：跳过该日
    - 全 NaN 截面：跳过该日
    - 回归失败（LinAlgError）：跳过该日
    """
    if data.industry.empty:
        return df

    result = df.copy()
    for dt in result.index:
        if dt not in data.industry.index:
            continue

        ind_row = data.industry.loc[dt]
        y = result.loc[dt].dropna()
        if y.empty or len(y) < 3:
            continue

        common = y.index.intersection(ind_row.dropna().index)
        if len(common) < 3:
            continue

        y_vals = y[common].values.astype(float)
        dummies = pd.get_dummies(ind_row[common], dtype=float)
        if dummies.empty or dummies.shape[1] < 2:
            continue

        x = dummies.values
        try:
            beta, _, _, _ = np.linalg.lstsq(x, y_vals, rcond=None)
            predicted = x @ beta
            residuals = y_vals - predicted
            result.loc[dt, common] = residuals
        except np.linalg.LinAlgError:
            continue

    return result


def neutralize_size(
    df: pd.DataFrame,
    data: FactorData,
) -> pd.DataFrame:
    """市值中性化：对每个截面日，对 ln(circ_mv) 回归取残差。

    边界情形：
    - 截面不足 3 只股票：跳过该日
    - 全 NaN 截面：跳过该日
    - 回归失败：跳过该日
    """
    if data.circ_mv.empty:
        return df

    result = df.copy()
    for dt in result.index:
        if dt not in data.circ_mv.index:
            continue

        mv_row = data.circ_mv.loc[dt]
        y = result.loc[dt].dropna()
        if y.empty or len(y) < 3:
            continue

        common = y.index.intersection(mv_row.dropna().index)
        if len(common) < 3:
            continue

        y_vals = y[common].values.astype(float)
        ln_mv = np.log(mv_row[common].values.astype(float))

        x = np.column_stack([ln_mv, np.ones(len(ln_mv))])
        try:
            beta, _, _, _ = np.linalg.lstsq(x, y_vals, rcond=None)
            predicted = x @ beta
            residuals = y_vals - predicted
            result.loc[dt, common] = residuals
        except np.linalg.LinAlgError:
            continue

    return result


_PREPROCESS_MAP = {
    "winsorize": winsorize,
    "zscore": zscore,
    "negate": negate,
    "fill_nan_median": fill_nan_median,
    "neutralize_industry": neutralize_industry,
    "neutralize_size": neutralize_size,
}

KNOWN_PREPROCESS_STEPS = tuple(_PREPROCESS_MAP)


def apply_preprocess(
    df: pd.DataFrame,
    pipeline: list[str],
    data: FactorData | None = None,
) -> pd.DataFrame:
    """按顺序执行预处理流水线。

    空 pipeline 直通返回原 DataFrame。
    """
    if not pipeline:
        return df.copy()

    result = df.copy()
    for step_name in pipeline:
        fn = _PREPROCESS_MAP.get(step_name)
        if fn is None:
            raise ValueError(f"未知预处理步骤: {step_name!r}")

        if step_name in ("neutralize_industry", "neutralize_size"):
            if data is None:
                raise ValueError(f"{step_name} 需要 FactorData 输入")
            result = fn(result, data)
        else:
            result = fn(result)

    return result
