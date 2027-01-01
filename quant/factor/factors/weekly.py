"""周线重采样与三重滤网因子（手册 §2、S30）。

周线规则：每股按自然周分组（周一至周五），取该周最后一个实际交易日为周结束日；
短周按实际交易日，停牌周并入下一周。周线值在周结束日收盘后才知道，
映射到日线时整体后移一根日线，确保周五收盘前看不到当周周线。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.core.numeric import normalized_dates
from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.indicators import seeded_ema, wilder_rsi


def _ema(series: pd.Series, span: int) -> pd.Series:
    return seeded_ema(series, span)


def weekly_bars(close: pd.DataFrame) -> pd.DataFrame:
    """日线收盘 → 周线收盘，索引为每周最后一个实际交易日。"""
    if close.empty:
        return pd.DataFrame()
    frame = close.copy()
    frame.index = normalized_dates(pd.to_datetime(frame.index))
    periods = pd.DatetimeIndex(frame.index).to_period("W-FRI")
    weekly = frame.groupby(periods).last()
    week_end = pd.Series(frame.index, index=frame.index).groupby(periods).max()
    weekly.index = pd.DatetimeIndex(week_end.to_numpy())
    return weekly


def _to_daily(weekly: pd.DataFrame | pd.Series, daily_index: pd.Index) -> pd.DataFrame | pd.Series:
    """周线值后移一根日线再映射，周五收盘前不可见当周值。"""
    target = normalized_dates(pd.to_datetime(daily_index))
    aligned = weekly.reindex(target, method="ffill")
    aligned.index = daily_index
    return aligned.shift(1)


@register_factor_decorator(
    name="weekly_hist_pos",
    display_name="周线MACD红柱",
    description=(
        "定义：周线MACD的HIST是否大于0，用于三重滤网第一层定势。"
        "计算：周线收盘按12/26/9计算MACD，EMA初值取前N个有效观测的简单均值，"
        "HIST=2×(DIF-DEA)；周线值在周结束后后移一根日线才可用，>0输出1、否则0。"
        "数据：FactorData.hfq_close后复权日线面板（重采样为周线）。"
        "判断意义：1代表周线动能为正，只在该状态下做日线回踩买入。"
    ),
    category="tech",
    params={"fast": 12, "slow": 26, "signal": 9},
    preprocess=[],
    metadata={"definition": "周线 HIST>0", "family": "trend", "history_days": 250},
)
def weekly_hist_pos(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    fast = int(params.get("fast", 12))
    slow = int(params.get("slow", 26))
    signal = int(params.get("signal", 9))
    close = data.hfq_close
    weekly = weekly_bars(close)
    if weekly.empty:
        return pd.DataFrame()
    diff = weekly.apply(lambda col: _ema(col, fast) - _ema(col, slow))
    dea = diff.apply(lambda col: _ema(col, signal))
    hist = cast(pd.DataFrame, diff).sub(cast(pd.DataFrame, dea)).mul(2)
    daily = _to_daily(hist, close.index)
    positive = (daily > 0).astype(float).where(daily.notna())
    positive.index = close.index
    return positive  # type: ignore[return-value]


@register_factor_decorator(
    name="weekly_ma30_above",
    display_name="周线站上MA30",
    description=(
        "定义：周线收盘价是否高于30周均线，用于三重滤网的趋势过滤。"
        "计算：周线收盘的30周简单均值，收盘>MA30周输出1、否则0；不足30周输出NaN。"
        "周线值在周结束后后移一根日线才可用。"
        "数据：FactorData.hfq_close后复权日线面板（重采样为周线）。"
        "判断意义：1代表中期周线趋势向上，避免在周线均线下方做多。"
    ),
    category="tech",
    params={"window": 30},
    preprocess=[],
    metadata={"definition": "周线 C>MA30", "family": "trend", "history_days": 250},
)
def weekly_ma30_above(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 30))
    close = data.hfq_close
    weekly = weekly_bars(close)
    if weekly.empty:
        return pd.DataFrame()
    ma = cast(pd.DataFrame, weekly.rolling(window, min_periods=window).mean())
    signal = (weekly > ma).astype(float).where(ma.notna())
    values = _to_daily(signal, close.index)
    values.index = close.index
    return values  # type: ignore[return-value]


@register_factor_decorator(
    name="ema13_dev_pct",
    display_name="EMA13偏离率",
    description=(
        "定义：日线收盘相对EMA13的偏离百分比，用于三重滤网的回踩深度判断。"
        "计算：EMA13初值取前13个有效收盘的简单均值，输出(C/EMA13-1)×100；不足13日输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：接近0代表回踩到短期均线附近，负值代表跌破EMA13。"
    ),
    category="tech",
    params={"span": 13},
    preprocess=[],
    metadata={"definition": "EMA13 偏离率", "family": "trend", "history_days": 40},
)
def ema13_dev_pct(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    span = int(params.get("span", 13))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ema = close.apply(lambda col: _ema(col, span))
    return (close / ema.replace(0, float("nan")) - 1) * 100  # type: ignore[return-value]


@register_factor_decorator(
    name="day_rsi_below_50",
    display_name="日线RSI低于50",
    description=(
        "定义：日线Wilder RSI14是否低于50，用于三重滤网第三层的回调确认。"
        "计算：Wilder平滑α=1/14，RSI<50输出1、否则0；不足14个观测输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：1代表短期动能偏弱、价格处于回调阶段，配合周线向上形成买点。"
    ),
    category="tech",
    params={"window": 14, "threshold": 50},
    preprocess=[],
    metadata={"definition": "RSI14<50", "family": "momentum", "history_days": 40},
)
def day_rsi_below_50(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 14))
    threshold = float(params.get("threshold", 50))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    rsi = close.apply(wilder_rsi, window=window)
    return (rsi < threshold).astype(float).where(rsi.notna())  # type: ignore[return-value]
