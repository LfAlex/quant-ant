"""票 77：全市场情绪分、涨停溢价与首板成功率。

所有因子为日期级市场指标，按列广播到当日全部股票。
收盘口径；无集合竞价数据，不提供 open 口径溢价。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import sentiment as sentiment_factors


def _market_stats(data: FactorData) -> SimpleNamespace | None:
    up, _, heights = sentiment_factors.limit_flags(data)
    if up.empty:
        return None
    close = data.raw_close if not data.raw_close.empty else data.hfq_close
    close = sentiment_factors._normalize(close)
    ret = close.div(close.shift(1)) - 1.0
    zt_count = (heights >= 1).sum(axis=1).astype(float)
    max_height = heights.clip(lower=0.0).max(axis=1).astype(float)
    break_rate = sentiment_factors.market_break_rate(data).reindex(up.index)
    prev_up = up.shift(1, fill_value=False)
    premium_y1 = ret.where(prev_up).mean(axis=1)
    prev_hot = heights.shift(1) >= 2
    premium_y2 = ret.where(prev_hot).mean(axis=1)
    return SimpleNamespace(
        panel=up,
        heights=heights,
        ret=ret,
        zt_count=zt_count,
        max_height=max_height,
        break_rate=break_rate,
        premium_y1=premium_y1,
        premium_y2=premium_y2,
    )


def _broadcast(series: pd.Series, panel: pd.DataFrame) -> pd.DataFrame:
    values = series.reindex(panel.index).to_numpy(dtype=float)[:, None]
    return pd.DataFrame(
        np.repeat(values, panel.shape[1], axis=1),
        index=panel.index,
        columns=panel.columns,
    )


def _rolling_pct(values: pd.Series, window: int, min_obs: int) -> pd.Series:
    def rank(window_values: np.ndarray) -> float:
        valid = window_values[~np.isnan(window_values)]
        if len(valid) < min_obs or np.isnan(window_values[-1]):
            return np.nan
        last = window_values[-1]
        return float((valid < last).mean() + 0.5 * (valid == last).mean())

    return cast(pd.Series, values.rolling(window, min_periods=1).apply(rank, raw=True))


def _first_board_success(heights: pd.DataFrame, ret: pd.DataFrame, window: int = 20) -> pd.Series:
    """首板事件次日收涨比例；窗口只纳入次日收益已实现的板。"""
    board = heights == 1
    next_ret = ret.shift(-1)
    known = board & next_ret.notna()
    success = known & (next_ret > 0)
    success_sum = success.sum(axis=1).astype(float).rolling(window, min_periods=1).sum()
    known_sum = known.sum(axis=1).astype(float).rolling(window, min_periods=1).sum()
    ratio = success_sum.shift(1) / known_sum.shift(1).replace(0, np.nan)
    return ratio


@register_factor_decorator(
    name="emotion_score",
    display_name="市场情绪分",
    description=(
        "定义：0—100的全市场情绪合成指标。"
        "计算：涨停家数、1-炸板率、昨日连板股今日涨幅、连板高度四个分量各取过去60个交易日百分位，"
        "按0.3/0.25/0.25/0.2加权后乘100；任一分量不足20个有效观测，当日输出NaN。"
        "炸板率在limit_pool缺失日用最高价触及涨停但收盘未封测算。"
        "数据：limit_pool、raw/hfq日线OHLC与is_st；收盘口径，无集合竞价数据故不提供开盘口径。"
        "判断意义：分数越高代表涨停扩散、封板稳、溢价强、高度打开，用于仓位与风格切换。"
    ),
    category="alt",
    params={"window": 60, "min_obs": 20},
    preprocess=[],
    metadata={
        "definition": "四分量百分位加权 0—100",
        "weights": {"zt": 0.3, "seal": 0.25, "y2": 0.25, "height": 0.2},
        "price_basis": "close",
    },
)
def emotion_score(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 60))
    min_obs = int(params.get("min_obs", 20))
    stats = _market_stats(data)
    if stats is None:
        return pd.DataFrame()
    zt_pct = _rolling_pct(stats.zt_count, window, min_obs)
    zb_pct = _rolling_pct(stats.break_rate, window, min_obs)
    y2_pct = _rolling_pct(stats.premium_y2, window, min_obs)
    height_pct = _rolling_pct(stats.max_height, window, min_obs)
    score = 100 * (0.3 * zt_pct + 0.25 * (1 - zb_pct) + 0.25 * y2_pct + 0.2 * height_pct)
    return _broadcast(score, stats.panel)


@register_factor_decorator(
    name="limit_premium_y1",
    display_name="涨停溢价Y1",
    description=(
        "定义：昨日涨停股今日收盘平均涨幅。"
        "计算：以涨停状态机识别t-1日涨停（含复现口径），统计其close_t/close_{t-1}-1的均值；"
        "当日无昨日涨停股输出NaN。收盘口径，无竞价数据不提供open口径。"
        "数据：limit_pool优先、raw/hfq收盘价兜底；按日期广播到全部股票。"
        "判断意义：溢价越高说明打板赚钱效应越强，用于评估接力环境。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={"definition": "昨日涨停股今日收盘涨幅均值", "price_basis": "close"},
)
def limit_premium_y1(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    stats = _market_stats(data)
    if stats is None:
        return pd.DataFrame()
    return _broadcast(stats.premium_y1, stats.panel)


@register_factor_decorator(
    name="limit_premium_y2",
    display_name="连板溢价Y2",
    description=(
        "定义：昨日连板股今日收盘平均涨幅。"
        "计算：以涨停状态机识别t-1日连板高度≥2的股票，统计其close_t/close_{t-1}-1的均值；"
        "当日无昨日连板股输出NaN。收盘口径，无竞价数据不提供open口径。"
        "数据：limit_pool优先、raw/hfq收盘价兜底；按日期广播到全部股票。"
        "判断意义：连板溢价反映高位接力意愿，收缩通常先于情绪退潮。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={"definition": "昨日连板股今日收盘涨幅均值", "price_basis": "close", "min_height": 2},
)
def limit_premium_y2(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    stats = _market_stats(data)
    if stats is None:
        return pd.DataFrame()
    return _broadcast(stats.premium_y2, stats.panel)


@register_factor_decorator(
    name="first_board_success",
    display_name="首板次日成功率",
    description=(
        "定义：滚动20个交易日内首板股次日收涨的比例。"
        "计算：识别连板高度=1的首板事件，次日收盘涨幅>0记成功；"
        "统计窗口内次日收益已实现的事件，除以事件数；当日无事件输出NaN。"
        "数据：limit_pool优先、raw/hfq收盘价兜底；按日期广播到全部股票，收盘口径。"
        "判断意义：比例持续走高说明首板赚钱效应扩散，走低代表打板亏钱效应上升。"
    ),
    category="alt",
    params={"window": 20},
    preprocess=[],
    metadata={"definition": "近20日首板次日收涨比例", "price_basis": "close"},
)
def first_board_success(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 20))
    stats = _market_stats(data)
    if stats is None:
        return pd.DataFrame()
    ratio = _first_board_success(stats.heights, stats.ret, window=window)
    return _broadcast(ratio, stats.panel)
