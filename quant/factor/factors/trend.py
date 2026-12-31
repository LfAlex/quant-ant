"""趋势类指标因子（手册 §2）：均线张开度、多头排列、乖离率、年线状态。

全部使用后复权收盘价，窗口不满足时输出 NaN，不用 None/0 填充。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


def _ma(close: pd.DataFrame, window: int) -> pd.DataFrame:
    return close.rolling(window, min_periods=window).mean()  # type: ignore[return-value]


@register_factor_decorator(
    name="ma_spread_5_10_20",
    display_name="均线张开度(5/10/20)",
    description=(
        "定义：手册 ADX_MA（均线张开度，不是 Wilder ADX），衡量 MA5/MA10/MA20 的离散程度。"
        "计算：(max(MA5,MA10,MA20)-min(MA5,MA10,MA20))/MA20×100，单位%；"
        "三条均线均需满足各自窗口，否则输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：<3%为均线粘合、>8%为已发散；单日不可能从<3%跳到>8%，判断启动须留3—5日过渡窗口。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={"definition": "ADX_MA 均线张开度", "family": "trend", "history_days": 80},
)
def ma_spread_5_10_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """ADX_MA = (max(MA5,MA10,MA20)-min)/MA20×100。"""
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma5 = _ma(close, 5)
    ma10 = _ma(close, 10)
    ma20 = _ma(close, 20)
    stacked = np.stack([ma5.to_numpy(), ma10.to_numpy(), ma20.to_numpy()], axis=0)
    highest = np.max(stacked, axis=0)
    lowest = np.min(stacked, axis=0)
    spread = pd.DataFrame(highest - lowest, index=close.index, columns=close.columns)
    return spread.div(ma20.replace(0, float("nan"))) * 100  # type: ignore[return-value]


@register_factor_decorator(
    name="ma_bull_alignment",
    display_name="均线多头排列",
    description=(
        "定义：判断 MA5>MA10>MA20>MA60 的完整多头排列是否成立。"
        "计算：四条均线严格递减时输出1，否则输出0；任一均线窗口不足输出NaN，不把缺失当0。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：1代表短中期趋势同向向上，是趋势类战法的准入条件之一。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={"definition": "MA5>MA10>MA20>MA60", "family": "trend", "history_days": 80},
)
def ma_bull_alignment(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """完整多头排列 → 1/0。"""
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma5, ma10, ma20, ma60 = (_ma(close, n) for n in (5, 10, 20, 60))
    aligned = (ma5 > ma10) & (ma10 > ma20) & (ma20 > ma60)
    valid = ma5.notna() & ma10.notna() & ma20.notna() & ma60.notna()
    return aligned.astype(float).where(valid).astype(float)  # type: ignore[return-value]


@register_factor_decorator(
    name="bias_20",
    display_name="20日乖离率",
    description=(
        "定义：收盘价偏离 MA20 的百分比，衡量短期是否离均线过远。"
        "计算：(C-MA20)/MA20×100，MA20 使用20日简单均值；MA20 不足或为0时输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：正值越大越高于均线，负值越大越低于均线，用于止盈与不追高判断。"
    ),
    category="tech",
    params={"window": 20},
    preprocess=[],
    metadata={"definition": "BIAS20", "family": "trend", "history_days": 40},
)
def bias_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """BIAS20 = (C-MA20)/MA20×100。"""
    window = int(params.get("window", 20))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma = _ma(close, window)
    return (close - ma) / ma.replace(0, float("nan")) * 100  # type: ignore[return-value]


@register_factor_decorator(
    name="above_ma250",
    display_name="站上年线",
    description=(
        "定义：收盘价是否高于250日年线。"
        "计算：C>MA250 输出1，否则0；MA250 窗口不足输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：1代表长期趋势处于年线上方，是年线突破类战法的准入条件。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={"definition": "C>MA250", "family": "trend", "history_days": 300},
)
def above_ma250(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma = _ma(close, 250)
    valid = close.notna() & ma.notna()
    return (close > ma).astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="ma250_rising",
    display_name="年线向上",
    description=(
        "定义：250日年线相对20个交易日前是否抬高。"
        "计算：MA250(t)>MA250(t-20) 输出1，否则0；任一比较项缺失输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：1代表长期均线方向向上，避免在走平或下弯的年线上做突破。"
    ),
    category="tech",
    params={"window": 250, "lookback": 20},
    preprocess=[],
    metadata={"definition": "MA250(t)>MA250(t-20)", "family": "trend", "history_days": 300},
)
def ma250_rising(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 250))
    lookback = int(params.get("lookback", 20))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma = _ma(close, window)
    prior = ma.shift(lookback)
    valid = ma.notna() & prior.notna()
    return (ma > prior).astype(float).where(valid)  # type: ignore[return-value]
