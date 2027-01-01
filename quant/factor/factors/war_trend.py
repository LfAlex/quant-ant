"""票 78：A 层趋势回踩族信号（S19/S21/S24/S25/S28）。

信号因子只做收盘确认，输出 0/1；S19 输出加权满足度分，由 factor_min 0.75 门控。
退出规则沿用 pct/candle_low + take_profit_r + max_holding_days（v1 近似）。
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import volume as volume_factors


def _ma(close: pd.DataFrame, window: int) -> pd.DataFrame:
    return cast(pd.DataFrame, close.rolling(window, min_periods=window).mean())


def _bull_alignment(close: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    ma5, ma10, ma20, ma60 = (_ma(close, window) for window in (5, 10, 20, 60))
    bull = (ma5 > ma10) & (ma10 > ma20) & (ma20 > ma60)
    return bull, ma20


def _kv(data: FactorData) -> pd.DataFrame:
    return volume_factors.kv_prev5(data, {})


@register_factor_decorator(
    name="s19_pullback_signal",
    display_name="S19均线趋势低吸",
    description=(
        "定义：多头排列中回踩MA20的均线趋势低吸满足度分（0—1）。"
        "计算：完整多头排列0.25、|C-MA20|/MA20<2%记0.20、kv<0.8记0.20、收阳或十字记0.15、"
        "RPS120>0.80记0.20，加权求和；历史不足输出NaN，配置用factor_min 0.75门控。"
        "数据：hfq_close/hfq_open、volume；RPS120为面板内截面百分位。"
        "判断意义：分数越高代表趋势强、缩量回踩且相对强度居前，用于趋势低吸候选。"
    ),
    category="tech",
    params={"pullback_pct": 0.02, "kv_max": 0.8, "rps_min": 0.8},
    preprocess=[],
    metadata={"ruleset": "S19", "history_days": 140, "output": "score"},
)
def s19_pullback_signal(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    pullback_pct = float(params.get("pullback_pct", 0.02))
    kv_max = float(params.get("kv_max", 0.8))
    rps_min = float(params.get("rps_min", 0.8))
    close, open_ = data.hfq_close, data.hfq_open
    if close.empty or open_.empty:
        return pd.DataFrame()
    bull, ma20 = _bull_alignment(close)
    kv = _kv(data)
    rps120 = close.div(close.shift(120)).sub(1.0).rank(axis=1, pct=True)
    pullback = close.sub(ma20).abs().div(ma20.replace(0, np.nan)) < pullback_pct
    candle = close >= open_
    score = (
        0.25 * bull.astype(float)
        + 0.20 * pullback.astype(float)
        + 0.20 * (kv < kv_max).astype(float)
        + 0.15 * candle.astype(float)
        + 0.20 * (rps120 > rps_min).astype(float)
    )
    valid = ma20.notna() & kv.notna() & rps120.notna() & close.notna()
    return score.where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="s21_retest_confirm",
    display_name="S21回踩确认",
    description=(
        "定义：突破箱体上轨后3日内回踩确认信号。"
        "计算：上轨取前60日最高价P95（不含当日）；此前1—3日收盘曾突破上轨，"
        "当日最低价距上轨≤1.5%、收盘仍不低于上轨且kv<0.8时输出1，否则0；历史不足输出NaN。"
        "数据：hfq_high/hfq_low/hfq_close与volume。"
        "判断意义：1代表突破后缩量回踩不破，是二次上车点；跌破上轨或放量则不确认。"
    ),
    category="tech",
    params={"rail_window": 60, "retest_pct": 0.015, "lookback": 3, "kv_max": 0.8},
    preprocess=[],
    metadata={"ruleset": "S21", "history_days": 70, "output": "flag"},
)
def s21_retest_confirm(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    rail_window = int(params.get("rail_window", 60))
    retest_pct = float(params.get("retest_pct", 0.015))
    lookback = int(params.get("lookback", 3))
    kv_max = float(params.get("kv_max", 0.8))
    close, low, high = data.hfq_close, data.hfq_low, data.hfq_high
    if close.empty or low.empty or high.empty:
        return pd.DataFrame()
    upper = high.rolling(rail_window, min_periods=20).quantile(0.95).shift(1)
    broken = (close > upper).shift(1).rolling(lookback, min_periods=1).max() == 1
    retest = low.sub(upper).abs().div(upper.replace(0, np.nan)) <= retest_pct
    reclaim = close >= upper
    kv = _kv(data)
    signal = broken & retest & reclaim & (kv < kv_max)
    valid = upper.notna() & kv.notna()
    return signal.astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="s24_yearline_break",
    display_name="S24年线突破",
    description=(
        "定义：站上年线且年线向上、放量回踩不破的突破信号。"
        "计算：C>MA250且MA250>20日前MA250、kv>1.5、当日最低价回踩至年线上方3%内且收盘仍在年线上，"
        "全部满足输出1，否则0；不足250日历史输出NaN。"
        "数据：hfq_close/hfq_low与volume。"
        "判断意义：1代表年线由平转升后的放量确认，用于长周期趋势启动的右侧介入。"
    ),
    category="tech",
    params={"ma_window": 250, "slope_lag": 20, "kv_min": 1.5, "touch_pct": 0.03},
    preprocess=[],
    metadata={"ruleset": "S24", "history_days": 280, "output": "flag"},
)
def s24_yearline_break(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    ma_window = int(params.get("ma_window", 250))
    slope_lag = int(params.get("slope_lag", 20))
    kv_min = float(params.get("kv_min", 1.5))
    touch_pct = float(params.get("touch_pct", 0.03))
    close, low = data.hfq_close, data.hfq_low
    if close.empty or low.empty:
        return pd.DataFrame()
    ma = _ma(close, ma_window)
    rising = ma > ma.shift(slope_lag)
    above = close > ma
    touched = low <= ma * (1 + touch_pct)
    kv = _kv(data)
    signal = above & rising & touched & (kv > kv_min)
    valid = ma.notna() & rising.notna() & kv.notna()
    return signal.astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="s25_shrink_pullback",
    display_name="S25缩量回踩",
    description=(
        "定义：主升趋势中缩量回踩MA10/MA20且不破前低的信号。"
        "计算：MA20较前日上行、C>MA60、kv<0.7、最低价触及MA10或MA20上方2%内、"
        "收盘不破MA20且最低价高于前10日最低价，全部满足输出1，否则0；历史不足输出NaN。"
        "数据：hfq_close/hfq_low与volume。"
        "判断意义：1代表上升趋势内的缩量承接点，用于低吸加仓而非追高。"
    ),
    category="tech",
    params={"kv_max": 0.7, "touch_pct": 0.02, "prior_window": 10},
    preprocess=[],
    metadata={"ruleset": "S25", "history_days": 90, "output": "flag"},
)
def s25_shrink_pullback(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    kv_max = float(params.get("kv_max", 0.7))
    touch_pct = float(params.get("touch_pct", 0.02))
    prior_window = int(params.get("prior_window", 10))
    close, low = data.hfq_close, data.hfq_low
    if close.empty or low.empty:
        return pd.DataFrame()
    ma10, ma20, ma60 = (_ma(close, window) for window in (10, 20, 60))
    rising = ma20 > ma20.shift(1)
    above_ma60 = close > ma60
    touched = (low <= ma10 * (1 + touch_pct)) | (low <= ma20 * (1 + touch_pct))
    holds = (close > ma20) & (low > ma20 * (1 - touch_pct))
    prior_low = low.shift(1).rolling(prior_window, min_periods=prior_window).min()
    not_break = low > prior_low
    kv = _kv(data)
    signal = rising & above_ma60 & touched & holds & not_break & (kv < kv_max)
    valid = ma60.notna() & kv.notna() & prior_low.notna()
    return signal.astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="s28_ma_expansion",
    display_name="S28多头排列初期",
    description=(
        "定义：均线粘合后首次转完整多头排列的张开度突变信号。"
        "计算：张开度ADX_MA=(max(MA5,MA10,MA20)-min)/MA20×100；5日前<3%、当日>8%，"
        "且当日首次满足MA5>MA10>MA20>MA60（前一日不满足）时输出1，否则0；历史不足输出NaN。"
        "数据：hfq_close。"
        "判断意义：1标识趋势由粘合转向发散的启动日，避免在单日跳变假设下产生未来函数。"
    ),
    category="tech",
    params={"spread_window": 5, "spread_low": 3.0, "spread_high": 8.0},
    preprocess=[],
    metadata={"ruleset": "S28", "history_days": 80, "output": "flag"},
)
def s28_ma_expansion(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    spread_window = int(params.get("spread_window", 5))
    spread_low = float(params.get("spread_low", 3.0))
    spread_high = float(params.get("spread_high", 8.0))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    ma5, ma10, ma20, ma60 = (_ma(close, window) for window in (5, 10, 20, 60))
    stacked = np.stack([ma5.to_numpy(), ma10.to_numpy(), ma20.to_numpy()], axis=0)
    spread = (
        pd.DataFrame(
            (np.max(stacked, axis=0) - np.min(stacked, axis=0)) / ma20.to_numpy(),
            index=close.index,
            columns=close.columns,
        )
        * 100
    )
    bull = (ma5 > ma10) & (ma10 > ma20) & (ma20 > ma60)
    first_bull = bull & ~bull.shift(1, fill_value=False)
    prior_spread = spread.shift(spread_window)
    signal = (prior_spread < spread_low) & (spread > spread_high) & first_bull
    valid = ma60.notna() & prior_spread.notna()
    return signal.astype(float).where(valid)  # type: ignore[return-value]
