"""票 80：A 层反转/背离/三重滤网因子（S26/S27/S30/S33）。

S26 超跌反弹、S27 缺口回踩、S30 三重滤网、S33 背离。
所有"前 N 日"窗口不含当日；周线层复用票 75 的后移一日口径。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import divergence as divergence_factors
from quant.factor.factors import rps as rps_factors
from quant.factor.factors import rsi as rsi_factors
from quant.factor.factors import structure as structure_factors
from quant.factor.factors import trend as trend_factors
from quant.factor.factors import weekly as weekly_factors


def _open_panel(data: FactorData) -> pd.DataFrame:
    return data.hfq_open if not data.hfq_open.empty else data.raw_open


@register_factor_decorator(
    name="s26_oversold_rebound",
    display_name="S26超跌反弹",
    description=(
        "定义：超跌末端出现收阳确认的反弹候选。"
        "计算：BIAS20 当日截面百分位<5%（且该股累计≥250个有效观测）、RSI14<30、收阳、"
        "成交量<前60日均量（不含当日）的50%；全部满足输出1，否则0，数据不足输出NaN。"
        "数据：FactorData.hfq_close/hfq_open/volume与raw_open兜底。"
        "判断意义：1代表跌深、超卖且缩量后首根阳线，是超跌反弹的候选买点（非必然反弹）。"
    ),
    category="tech",
    params={"bias_pct": 0.05, "rsi_threshold": 30.0, "vol_window": 60, "vol_ratio": 0.5},
    preprocess=[],
    metadata={
        "definition": "BIAS截面5%+RSI<30+收阳+缩量",
        "family": "reversal",
        "history_days": 300,
    },
)
def s26_oversold_rebound(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    bias_pct = float(params.get("bias_pct", 0.05))
    rsi_threshold = float(params.get("rsi_threshold", 30.0))
    vol_window = int(params.get("vol_window", 60))
    vol_ratio = float(params.get("vol_ratio", 0.5))
    close, volume = data.hfq_close, data.volume
    open_ = _open_panel(data)
    if close.empty or volume.empty or open_.empty:
        return pd.DataFrame()
    bias = trend_factors.bias_20(data, {})
    rsi = rsi_factors.rsi_14(data, {})
    if bias.empty or rsi.empty:
        return pd.DataFrame()

    cheap = bias.rank(axis=1, pct=True) < bias_pct
    oversold = rsi < (rsi_threshold - 50.0) / 50.0
    bullish = close > open_.reindex_like(close)
    vol_mean = cast(pd.DataFrame, volume.rolling(vol_window, min_periods=vol_window).mean()).shift(
        1
    )
    shrink = volume < vol_ratio * vol_mean
    enough_history = bias.notna().cumsum() >= 250

    signal = cheap & oversold & bullish & shrink & enough_history
    valid = (
        close.notna()
        & bias.notna()
        & rsi.notna()
        & open_.reindex_like(close).notna()
        & shrink.notna()
        & enough_history
    )
    return signal.astype(float).where(valid)


@register_factor_decorator(
    name="s27_gap_reclaim",
    display_name="S27缺口回踩收回",
    description=(
        "定义：有效向上缺口后回踩不补缺口、并收阳收回的入场信号。"
        "计算：最近1—5日内出现 gap_up，且缺口上沿=缺口日前一日最高价；"
        "其间收盘价始终高于缺口上沿、当日最低价高于上沿、收盘高于上沿且收阳，输出1；否则0，数据不足NaN。"
        "上沿按收盘口径判定回补（不含盘中影线），不使用未来K线。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close/hfq_open后复权日线面板。"
        "判断意义：1代表缺口支撑有效且价格重新走强，用于缺口战法的回踩入场。"
    ),
    category="tech",
    params={"max_wait": 5},
    preprocess=[],
    metadata={"definition": "缺口后回踩不补+收阳", "family": "reversal", "history_days": 40},
)
def s27_gap_reclaim(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    max_wait = int(params.get("max_wait", 5))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    open_ = _open_panel(data)
    if high.empty or low.empty or close.empty or open_.empty:
        return pd.DataFrame()
    gap = structure_factors.gap_up(data, {})
    if gap.empty:
        return pd.DataFrame()
    edge = high.shift(1)

    signal = pd.DataFrame(False, index=close.index, columns=close.columns)
    for lag in range(1, max_wait + 1):
        gap_day = gap.shift(lag) == 1.0
        gap_edge = edge.shift(lag)
        if lag == 1:
            closed_above = pd.DataFrame(True, index=close.index, columns=close.columns)
        else:
            closed_above = close.shift(1).rolling(lag - 1, min_periods=lag - 1).min() > gap_edge
        held = low > gap_edge
        reclaim = (close > gap_edge) & (close > open_.reindex_like(close))
        signal |= (
            gap_day.fillna(False)
            & closed_above.fillna(False)
            & held.fillna(False)
            & reclaim.fillna(False)
        )

    valid = close.notna() & gap.notna() & low.notna() & open_.reindex_like(close).notna()
    return signal.astype(float).where(valid)


def _triple_screen(
    hist: pd.DataFrame,
    ma30: pd.DataFrame,
    dev: pd.DataFrame,
    rsi_below: pd.DataFrame,
    *,
    band: float = 2.0,
) -> pd.DataFrame:
    signal = hist.eq(1.0) & ma30.eq(1.0) & (dev.abs() <= band) & rsi_below.eq(1.0)
    valid = hist.notna() & ma30.notna() & dev.notna() & rsi_below.notna()
    return signal.astype(float).where(valid)


@register_factor_decorator(
    name="s30_triple_screen",
    display_name="S30三重滤网",
    description=(
        "定义：周线定势 + 日线回调的三重滤网候选买点。"
        "计算：周线HIST>0、周线收盘>MA30周、日线收盘距EMA13在±2%内、日线RSI14<50；"
        "全部满足输出1，否则0，任一层数据不足输出NaN。周线值在周结束后后移一根日线可见。"
        "数据：FactorData.hfq_close后复权日线面板（周线重采样）与EMA13/RSI14。"
        "判断意义：1代表中期向上且短期回调到位，是三重滤网的日线回踩候选。"
    ),
    category="tech",
    params={"band": 2.0},
    preprocess=[],
    metadata={
        "definition": "周MACD+周MA30+EMA13±2%+RSI<50",
        "family": "reversal",
        "history_days": 250,
    },
)
def s30_triple_screen(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    band = float(params.get("band", 2.0))
    hist = weekly_factors.weekly_hist_pos(data, {})
    ma30 = weekly_factors.weekly_ma30_above(data, {})
    dev = weekly_factors.ema13_dev_pct(data, {})
    rsi_below = weekly_factors.day_rsi_below_50(data, {})
    if hist.empty or ma30.empty or dev.empty or rsi_below.empty:
        return pd.DataFrame()
    return _triple_screen(hist, ma30, dev, rsi_below, band=band)


@register_factor_decorator(
    name="s33_divergence",
    display_name="S33背离反转",
    description=(
        "定义：MACD底背离或价跌量缩确认日，且短期相对强度未创新低。"
        "计算：macd_bottom_divergence=1 或 price_low_volume_shrink=1，且RPS20≥前20日RPS20最低值；"
        "同时满足输出1，否则0，背离或RPS数据不足输出NaN。"
        "数据：FactorData.hfq_close/hfq_low/hfq_high/volume后复权面板。"
        "判断意义：1代表下跌动能衰竭的确认日，用于背离类反转买入。"
    ),
    category="tech",
    params={"rps_window": 20},
    preprocess=[],
    metadata={"definition": "底背离/量缩+RPS20不创新低", "family": "reversal", "history_days": 120},
)
def s33_divergence(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("rps_window", 20))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    bottom = divergence_factors.macd_bottom_divergence(data, {})
    shrink = divergence_factors.price_low_volume_shrink(data, {})
    rps = rps_factors.rps_20(data, {})
    if bottom.empty or shrink.empty or rps.empty:
        return pd.DataFrame()
    prior_min = rps.shift(1).rolling(window, min_periods=window).min()
    not_new_low = rps >= prior_min

    trigger = bottom.eq(1.0) | shrink.eq(1.0)
    signal = trigger.fillna(False) & not_new_low.fillna(False)
    valid = bottom.notna() & shrink.notna() & rps.notna() & prior_min.notna()
    return signal.astype(float).where(valid)
