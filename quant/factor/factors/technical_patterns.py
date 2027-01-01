"""技术形态因子：limit_shakeout / limit_down_reversal / rps_breakout。

三个形态均为 1/0 事件因子，供 ConfigurableStrategy 的 factor_min 约束直接使用。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors.sentiment import limit_flags


def _prices(data: FactorData, field: str) -> pd.DataFrame:
    raw = getattr(data, f"raw_{field}", pd.DataFrame())
    return raw if not raw.empty else getattr(data, f"hfq_{field}", pd.DataFrame())


def _mask_valid(result: pd.DataFrame, *frames: pd.DataFrame) -> pd.DataFrame:
    valid = pd.DataFrame(True, index=result.index, columns=result.columns)
    for frame in frames:
        if frame is None or frame.empty:
            continue
        valid &= frame.reindex(index=result.index, columns=result.columns).notna()
    return result.where(valid)


@register_factor_decorator(
    name="limit_shakeout",
    display_name="涨停洗盘",
    description=(
        "定义：识别昨日涨停后，今日放量收阴但收盘仍守住昨收的洗盘观察候选。"
        "计算：同时满足昨日涨停、今日成交量大于此前5日均量的1.5倍、close<open且close>=昨收时输出1，"
        "否则输出0；均量窗口shift(1)不含今日，必要输入不可判定时保留NaN，不包含次日确认逻辑。"
        "数据：FactorData.limit_pool与raw_close/raw_open（缺失时回退hfq_close/hfq_open）用于涨停和价格判断，"
        "另使用volume成交量及is_st辅助复现历史涨停。"
        "判断意义：该事件用于区分涨停后的放量分歧是否仍未破坏昨收支撑，是后续确认的候选而非已完成反转信号。"
    ),
    category="tech",
    params={"volume_window": 5, "volume_ratio": 1.5},
    preprocess=[],
    metadata={
        "definition": "昨日涨停 + 今日放量收阴 + 不破昨收",
        "binary": True,
        "requires_next_day_confirm": True,
    },
)
def limit_shakeout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """涨停洗盘观察候选（1/0）。"""
    up, _, _ = limit_flags(data)
    close = _prices(data, "close")
    open_ = _prices(data, "open")
    volume = data.volume
    if up.empty or close.empty or open_.empty or volume.empty:
        return pd.DataFrame()

    window = int(params.get("volume_window", 5))
    ratio = float(params.get("volume_ratio", 1.5))
    close = close.reindex(index=up.index, columns=up.columns)
    open_ = open_.reindex(index=up.index, columns=up.columns)
    volume = volume.reindex(index=up.index, columns=up.columns)

    prev_limit = up.shift(1, fill_value=False).astype(bool)
    volume_mean = cast(pd.DataFrame, volume.rolling(window, min_periods=window).mean()).shift(1)
    volume_spike = volume > volume_mean * ratio
    bearish = close < open_
    holds_prev = close >= close.shift(1)
    result = (prev_limit & volume_spike & bearish & holds_prev).astype(float)
    return _mask_valid(result, close, open_, volume_mean)


@register_factor_decorator(
    name="limit_down_reversal",
    display_name="跌停反转",
    description=(
        "定义：识别均线上升趋势中，近期跌停之后出现阳线并收复跌停日收盘价的反包事件。"
        "计算：要求此前1至3日内出现跌停、昨日MA20高于昨日MA60，且今日close>open、close>昨收，"
        "并高于近3日窗口内跌停日收盘价的最大值；满足输出1、否则0，必要输入不足为NaN。"
        "数据：limit_pool及raw_close/raw_open（缺失回退后复权字段）用于跌停和反包，"
        "趋势均线优先使用FactorData.hfq_close，limit_flags还使用is_st复现历史跌停。"
        "判断意义：输出1表示下跌趋势冲击后出现价格修复且原有中期趋势未破，可筛选跌停后的强修复候选。"
    ),
    category="tech",
    params={"lookback": 3, "fast_window": 20, "slow_window": 60},
    preprocess=[],
    metadata={
        "definition": "上升趋势中跌停后，次日阳线反包跌停日收盘价",
        "binary": True,
    },
)
def limit_down_reversal(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """趋势跌停反包（1/0）。"""
    _, down, _ = limit_flags(data)
    close = _prices(data, "close")
    open_ = _prices(data, "open")
    trend_px = data.hfq_close if not data.hfq_close.empty else close
    if down.empty or close.empty or open_.empty or trend_px.empty:
        return pd.DataFrame()

    close = close.reindex(index=down.index, columns=down.columns)
    open_ = open_.reindex(index=down.index, columns=down.columns)
    trend_px = trend_px.reindex(index=down.index, columns=down.columns)
    lookback = int(params.get("lookback", 3))
    fast = int(params.get("fast_window", 20))
    slow = int(params.get("slow_window", 60))

    recent_down = down.shift(1).rolling(lookback, min_periods=1).max() > 0
    down_close = cast(
        pd.DataFrame, close.where(down).shift(1).rolling(lookback, min_periods=1).max()
    )
    fast_ma = cast(pd.DataFrame, trend_px.rolling(fast, min_periods=fast).mean())
    slow_ma = cast(pd.DataFrame, trend_px.rolling(slow, min_periods=slow).mean())
    uptrend = fast_ma.shift(1) > slow_ma.shift(1)

    reversal = (close > open_) & (close > close.shift(1)) & (close > down_close)
    result = (recent_down & uptrend & reversal).astype(float)
    return _mask_valid(result, close, open_, down_close, slow_ma)


@register_factor_decorator(
    name="rps_breakout",
    display_name="RPS突破",
    description=(
        "定义：识别120日相对强度处于市场前列且收盘价接近自身120日新高的动量突破事件。"
        "计算：以120日涨跌幅的当日截面百分位作为RPS，要求RPS>=0.90，且close不低于完整120日"
        "滚动最高收盘价的0.95倍；同时满足输出1、否则0，窗口或必要价格不足时输出NaN。"
        "数据：FactorData.hfq_close后复权收盘价，既用于收益率排名，也用于滚动高点判断。"
        "判断意义：输出1兼具跨股票相对强势和自身接近新高的绝对趋势确认，可筛选强势延续候选。"
    ),
    category="tech",
    params={"window": 120, "rps_min": 0.90, "high_ratio": 0.95},
    preprocess=[],
    metadata={
        "definition": "RPS >= 阈值且收盘价接近 N 日新高",
        "binary": True,
        "history_days": 200,
    },
)
def rps_breakout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """RPS 动量突破（1/0）。"""
    close = data.hfq_close
    if close is None or close.empty:
        return pd.DataFrame()
    window = int(params.get("window", 120))
    rps_min = float(params.get("rps_min", 0.90))
    high_ratio = float(params.get("high_ratio", 0.95))

    rps = close.pct_change(window, fill_method=None).rank(axis=1, pct=True)
    rolling_high = cast(pd.DataFrame, close.rolling(window, min_periods=window).max())
    near_high = close >= rolling_high * high_ratio
    result = ((rps >= rps_min) & near_high).astype(float)
    return _mask_valid(result, close, rolling_high)
