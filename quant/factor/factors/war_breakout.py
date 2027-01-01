"""票 79：A 层突破与区间战法因子（S20/S34/S38）。

S20 箱体突破、S34 箱体低吸回归、S38 海龟 20/10 入场。
所有"前 N 日"窗口不含当日；S38 的 10 日离场走 exit_rules，不在入场因子中使用未来 K 线。
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import volume as volume_factors
from quant.factor.factors.sentiment import emotion_series
from quant.factor.factors.structure import box_levels
from quant.factor.factors.volatility import atr_panel


def _bollinger_width(close: pd.DataFrame, window: int = 20) -> pd.DataFrame:
    mid = cast(pd.DataFrame, close.rolling(window, min_periods=window).mean())
    std = cast(pd.DataFrame, close.rolling(window, min_periods=window).std(ddof=0))
    return 4 * std / mid.replace(0, np.nan)


def _not_ebb(data: FactorData, index: pd.Index) -> pd.Series:
    """市场情绪非极端退潮的代理：五段状态≠4；情绪序列缺失时返回NaN。"""
    series = emotion_series(data)
    if series.empty:
        return pd.Series(np.nan, index=index)
    return (series["state"] != 4).reindex(index).astype(float)


@register_factor_decorator(
    name="s20_box_breakout",
    display_name="S20箱体突破",
    description=(
        "定义：横盘箱体成立后，放量收盘突破上轨的入场信号。"
        "计算：box_state=1 且 close_t > 上轨_t + 0.5×ATR_{t-1}、kv>1.5、"
        "布林带宽 BW_{t-1}<12%、市场情绪五段状态≠4（板块退潮代理）；条件全满足输出1，否则0，"
        "箱体或情绪数据不足输出NaN。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close/volume与raw_close（情绪序列）。"
        "判断意义：1代表箱体向上选择方向且量能确认，用于突破战法入场。"
    ),
    category="tech",
    params={"bt_mult": 0.5, "kv_min": 1.5, "max_bw": 0.12},
    preprocess=[],
    metadata={"definition": "箱体+放量突破上轨", "family": "breakout", "history_days": 120},
)
def s20_box_breakout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    bt_mult = float(params.get("bt_mult", 0.5))
    kv_min = float(params.get("kv_min", 1.5))
    max_bw = float(params.get("max_bw", 0.12))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    if high.empty or low.empty or close.empty:
        return pd.DataFrame()
    upper, _, boxed = box_levels(data)
    atr = atr_panel(high, low, close)
    kv = volume_factors.kv_prev5(data, {})
    if upper.empty or atr.empty or kv.empty:
        return pd.DataFrame()
    bw_prev = _bollinger_width(close).shift(1)
    state_ok = pd.DataFrame(
        np.repeat(_not_ebb(data, close.index).to_numpy()[:, None], close.shape[1], axis=1),
        index=close.index,
        columns=close.columns,
    )

    breakout = close > upper + bt_mult * atr.shift(1)
    signal = (
        boxed.eq(1.0)
        & breakout.fillna(False)
        & (kv > kv_min)
        & (bw_prev < max_bw)
        & state_ok.eq(1.0)
    )
    valid = (
        close.notna()
        & boxed.notna()
        & atr.notna()
        & kv.notna()
        & bw_prev.notna()
        & state_ok.notna()
    )
    return signal.astype(float).where(valid)


@register_factor_decorator(
    name="s34_box_reversion",
    display_name="S34箱体低吸",
    description=(
        "定义：箱体成立期间回踩下轨缩量的低吸信号（只保留做多侧）。"
        "计算：box_state=1 且 low_t ≤ 下轨_t + 0.3×ATR_t、close_t ≥ 下轨_t、kv<0.8；"
        "条件全满足输出1，否则0，箱体数据不足输出NaN。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close/volume后复权日线面板。"
        "判断意义：1代表缩量回踩箱底且未破位，用于箱体高抛低吸的低吸端入场。"
    ),
    category="tech",
    params={"touch_atr": 0.3, "kv_max": 0.8},
    preprocess=[],
    metadata={"definition": "箱体下轨缩量回踩", "family": "breakout", "history_days": 100},
)
def s34_box_reversion(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    touch_atr = float(params.get("touch_atr", 0.3))
    kv_max = float(params.get("kv_max", 0.8))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    if high.empty or low.empty or close.empty:
        return pd.DataFrame()
    _, lower, boxed = box_levels(data)
    atr = atr_panel(high, low, close)
    kv = volume_factors.kv_prev5(data, {})
    if lower.empty or atr.empty or kv.empty:
        return pd.DataFrame()

    touch = low <= lower + touch_atr * atr
    holds = close >= lower
    signal = boxed.eq(1.0) & touch.fillna(False) & holds.fillna(False) & (kv < kv_max)
    valid = close.notna() & boxed.notna() & atr.notna() & kv.notna()
    return signal.astype(float).where(valid)


@register_factor_decorator(
    name="s38_turtle_20_10",
    display_name="S38海龟20_10入场",
    description=(
        "定义：收盘突破前20日最高价的趋势入场信号（海龟 20/10）。"
        "计算：close_t > max(high_{t-20..t-1}) 输出1，否则0；前20日数据不足输出NaN。"
        "10日新低离场由 exit_rules 的 donchian_10 模式表达，本因子不提前使用未来K线。"
        "数据：FactorData.hfq_high/hfq_close后复权日线面板。"
        "判断意义：1代表趋势通道向上突破，用于海龟式顺势入场。"
    ),
    category="tech",
    params={"entry_window": 20, "exit_window": 10},
    preprocess=[],
    metadata={"definition": "收盘破前20日高", "family": "breakout", "history_days": 40},
)
def s38_turtle_20_10(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("entry_window", 20))
    high, close = data.hfq_high, data.hfq_close
    if high.empty or close.empty:
        return pd.DataFrame()
    channel_high = high.shift(1).rolling(window, min_periods=window).max()
    signal = close > channel_high
    valid = channel_high.notna() & close.notna()
    return signal.astype(float).where(valid)
