"""结构类因子（手册 §9）：摆动点、箱体、有效缺口、N 字。

所有"前 N 日"窗口不含当日；分型用到未来 K 线，因此信号记在确认日，
不回填极值日，也不得用未来 K 线补齐。
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import volume as volume_factors
from quant.factor.factors.sentiment import limit_flags
from quant.factor.factors.volatility import atr_panel


def _confirmed_swing(
    extreme: pd.DataFrame,
    other: pd.DataFrame,
    k: int,
    *,
    top: bool,
) -> pd.DataFrame:
    """k 根左右极值 + 三 K 分型的方向条件，确认日打标。"""
    neighbor_frames = [extreme.shift(offset) for offset in range(-k, k + 1) if offset != 0]
    stacked = np.stack([frame.to_numpy() for frame in neighbor_frames], axis=0)
    neighbor_extreme = np.max(stacked, axis=0) if top else np.min(stacked, axis=0)
    values = extreme.to_numpy()
    strict = values > neighbor_extreme if top else values < neighbor_extreme
    left, right = other.shift(1), other.shift(-1)
    pair = np.maximum(left.to_numpy(), right.to_numpy())
    if not top:
        pair = np.minimum(left.to_numpy(), right.to_numpy())
    fractal = other.to_numpy() > pair if top else other.to_numpy() < pair
    flags = pd.DataFrame(
        strict & fractal,
        index=extreme.index,
        columns=extreme.columns,
    )
    window_ok = ~np.isnan(neighbor_extreme) & ~np.isnan(pair) & extreme.notna().to_numpy()
    flags = flags.where(window_ok)
    return flags.shift(k)


@register_factor_decorator(
    name="swing_high",
    display_name="摆动高点确认",
    description=(
        "定义：手册 k=2 摆动高点，用于结构突破与止损锚点。"
        "计算：H_t0 高于左右各2根最高价且满足顶分型方向条件（L_t0 高于左右相邻低点），"
        "在 t0+2 确认日输出1、其余0；窗口不足输出NaN，不回填极值日。"
        "数据：FactorData.hfq_high/hfq_low后复权日线面板。"
        "判断意义：1代表此处已确认一个摆动高点，可作为前高或结构止损的锚点。"
    ),
    category="tech",
    params={"k": 2},
    preprocess=[],
    metadata={"definition": "k=2 摆动高点", "family": "structure", "history_days": 30},
)
def swing_high(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    k = int(params.get("k", 2))
    high, low = data.hfq_high, data.hfq_low
    if high.empty or low.empty:
        return pd.DataFrame()
    return _confirmed_swing(high, low, k, top=True).astype(float)  # type: ignore[return-value]


@register_factor_decorator(
    name="swing_low",
    display_name="摆动低点确认",
    description=(
        "定义：手册 k=2 摆动低点，用于结构止损与回踩判断。"
        "计算：L_t0 低于左右各2根最低价且满足底分型方向条件（H_t0 低于左右相邻高点），"
        "在 t0+2 确认日输出1、其余0；窗口不足输出NaN，不回填极值日。"
        "数据：FactorData.hfq_high/hfq_low后复权日线面板。"
        "判断意义：1代表此处已确认一个摆动低点，可作为结构止损或回踩不破的参考位。"
    ),
    category="tech",
    params={"k": 2},
    preprocess=[],
    metadata={"definition": "k=2 摆动低点", "family": "structure", "history_days": 30},
)
def swing_low(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    k = int(params.get("k", 2))
    high, low = data.hfq_high, data.hfq_low
    if high.empty or low.empty:
        return pd.DataFrame()
    return _confirmed_swing(low, high, k, top=False).astype(float)  # type: ignore[return-value]


def _touch_positions(touch: pd.DataFrame) -> pd.DataFrame:
    positions = np.arange(len(touch.index))[:, None]
    return pd.DataFrame(
        np.where(touch.to_numpy(), positions, np.nan),
        index=touch.index,
        columns=touch.columns,
    )


def box_levels(
    data: FactorData,
    *,
    window: int = 60,
    tol_atr: float = 0.5,
    min_touch: int = 2,
    max_touch: int = 5,
    min_gap: int = 5,
    max_height_ratio: float = 0.25,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """箱体上下轨与成立标记，供箱体突破/回归战法复用。"""
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    empty = pd.DataFrame()
    atr = atr_panel(high, low, close)
    if atr.empty:
        return empty, empty, empty

    upper = high.shift(1).rolling(window, min_periods=window).quantile(0.95)
    lower = low.shift(1).rolling(window, min_periods=window).quantile(0.05)
    mid = (upper + lower) / 2
    upper_touch = (high >= upper - tol_atr * atr) & upper.notna() & atr.notna()
    lower_touch = (low <= lower + tol_atr * atr) & lower.notna() & atr.notna()

    def _stats(touch: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        starts = touch & ~touch.shift(1, fill_value=False)
        count = cast(
            pd.DataFrame, starts.astype(float).shift(1).rolling(window, min_periods=1).sum()
        )
        positions = _touch_positions(starts)
        first = cast(pd.DataFrame, positions.shift(1).rolling(window, min_periods=1).min())
        last = cast(pd.DataFrame, positions.shift(1).rolling(window, min_periods=1).max())
        previous = positions.shift(1).ffill()
        rows = np.arange(len(touch.index))[:, None]
        distance = pd.DataFrame(
            rows - previous.to_numpy(), index=touch.index, columns=touch.columns
        )
        bad = starts & (distance < min_gap) & previous.notna()
        bad_count = cast(
            pd.DataFrame, bad.astype(float).shift(1).rolling(window, min_periods=1).sum()
        )
        return count, last - first, bad_count

    up_count, up_span, up_bad = _stats(upper_touch)
    down_count, down_span, down_bad = _stats(lower_touch)
    min_span = window / 3

    def _side(count: pd.DataFrame, span: pd.DataFrame, bad: pd.DataFrame) -> pd.DataFrame:
        return (count >= min_touch) & (count <= max_touch) & (span >= min_span) & (bad == 0)

    valid_side = _side(up_count, up_span, up_bad) & _side(down_count, down_span, down_bad)
    height_ratio = (upper - lower) / mid.replace(0, float("nan"))
    boxed = valid_side & (height_ratio < max_height_ratio) & upper.notna() & lower.notna()
    return upper, lower, boxed.astype(float).where(upper.notna())  # type: ignore[return-value]


@register_factor_decorator(
    name="box_state",
    display_name="箱体成立",
    description=(
        "定义：以P95(前60日最高价)为上轨、P5(前60日最低价)为下轨的横盘箱体是否成立。"
        "计算：窗口不含当日；上下轨各触及2—5次、触及容差0.5ATR、相邻触及间隔≥5日、"
        "首末触及间隔≥窗口1/3、箱高/中轴<25%时输出1，否则0；窗口不足输出NaN。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close后复权日线面板。"
        "判断意义：1代表价格被限制在窄幅区间，是箱体突破或高抛低吸战法的前提。"
    ),
    category="tech",
    params={
        "window": 60,
        "tol_atr": 0.5,
        "min_touch": 2,
        "max_touch": 5,
        "min_gap": 5,
        "max_height_ratio": 0.25,
    },
    preprocess=[],
    metadata={"definition": "P95/P5 箱体", "family": "structure", "history_days": 100},
)
def box_state(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    _, _, boxed = box_levels(
        data,
        window=int(params.get("window", 60)),
        tol_atr=float(params.get("tol_atr", 0.5)),
        min_touch=int(params.get("min_touch", 2)),
        max_touch=int(params.get("max_touch", 5)),
        min_gap=int(params.get("min_gap", 5)),
        max_height_ratio=float(params.get("max_height_ratio", 0.25)),
    )
    return boxed


@register_factor_decorator(
    name="gap_up",
    display_name="有效向上缺口",
    description=(
        "定义：当日最低价高于前一日最高价，且缺口幅度超过0.5倍ATR14。"
        "计算：L_t-H_{t-1}>0.5×ATR14 输出1，否则0；ATR或前高不足输出NaN。"
        "“3日不回补”是持有条件，不在入场日提前使用未来K线。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close后复权日线面板。"
        "判断意义：1代表出现有幅度的向上跳空，可用于缺口战法的入场与持有判定。"
    ),
    category="tech",
    params={"atr_window": 14, "atr_mult": 0.5},
    preprocess=[],
    metadata={"definition": "L_t-H_{t-1}>0.5ATR", "family": "structure", "history_days": 40},
)
def gap_up(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    atr_window = int(params.get("atr_window", 14))
    atr_mult = float(params.get("atr_mult", 0.5))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    atr = atr_panel(high, low, close, atr_window)
    if atr.empty:
        return pd.DataFrame()
    gap = low - high.shift(1)
    valid = gap.notna() & atr.notna()
    return (gap > atr_mult * atr).astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="n_pattern",
    display_name="N字结构",
    description=(
        "定义：首板涨停后短暂回调、缩量且不破首板最低，再起收复首板最高。"
        "计算：首板日起1—5个交易日内，回调期最低价>首板最低、回调期k_v均值<1.0、"
        "当日收盘>首板最高时输出1；窗口内任一条件不满足为0，数据不足为NaN。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close/volume/raw_close与涨停状态。"
        "判断意义：1代表强趋势中继的N字再起日，用于二波/N字战法入场。"
    ),
    category="tech",
    params={"max_pullback_days": 5},
    preprocess=[],
    metadata={"definition": "首板→缩量回调→收复首板高", "family": "structure", "history_days": 30},
)
def n_pattern(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    max_days = int(params.get("max_pullback_days", 5))
    kv_max = float(params.get("kv_max", 1.0))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    if high.empty or low.empty or close.empty:
        return pd.DataFrame()
    kv = volume_factors.kv_prev5(data, {})
    if kv.empty:
        return pd.DataFrame()
    _, _, height = limit_flags(data)
    if height.empty:
        return pd.DataFrame()
    first_board = (height == 1).reindex_like(close).fillna(False).astype(bool)

    signal = pd.DataFrame(False, index=close.index, columns=close.columns)
    for lag in range(1, max_days + 1):
        board = first_board.shift(lag, fill_value=False)
        reclaim = close > high.shift(lag)
        if lag == 1:
            pull_ok = pd.DataFrame(True, index=close.index, columns=close.columns)
            shrink_ok = pull_ok
        else:
            pull_low = low.shift(1).rolling(lag - 1, min_periods=lag - 1).min()
            pull_ok = (pull_low > low.shift(lag)).fillna(False)
            shrink = cast(pd.DataFrame, kv.shift(1).rolling(lag - 1, min_periods=lag - 1).mean())
            shrink_ok = (shrink < kv_max).fillna(False)
        signal |= board & pull_ok & shrink_ok & reclaim.fillna(False)

    valid = close.notna() & high.notna() & low.notna()
    return signal.astype(float).where(valid)  # type: ignore[return-value]
