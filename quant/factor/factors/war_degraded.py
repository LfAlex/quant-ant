"""B 层日线降级战法因子（手册 S10/S15/S35/S37）。

这些战法原本依赖分时、板块、封单或筹码分布数据，平台只能用日线做近似，
因此全部在 `metadata.degraded=true` 下注册，并在策略报告中暴露降级原因；
不得作为模拟组合默认跟随策略。S37 没有 CYQ90 数据时输出全 NaN，不伪造数值。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.factors import structure as structure_factors
from quant.factor.factors import volume as volume_factors
from quant.factor.factors.volatility import atr_panel

_DEGRADED_DAILY = {
    "degraded": True,
    "degraded_reason": "daily_only_approximation",
    "family": "degraded",
    "rule_version": "v3.1",
}


@register_factor_decorator(
    name="s10_second_wave",
    display_name="S10 龙回头二波(降级)",
    description=(
        "定义：B 层 S10 龙回头的日线近似——首板后 1—5 日内回调不破首板最低、"
        "回调期缩量（k_v<0.8）、再起日收盘突破首板最高。"
        "计算：复用 N 字结构，将回调期 k_v 均值阈值收紧为 0.8；不还原「第一波涨幅>50%、"
        "回调30%—50%、DIF 回零轴」等需更完整结构确认的条件。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close/volume/raw_close 与涨停状态。"
        "判断意义：1代表二波再起日；降级标记 daily_only_approximation，实盘需人工复核。"
    ),
    category="tech",
    params={"max_pullback_days": 5, "kv_max": 0.8},
    preprocess=[],
    metadata={
        "definition": "首板→缩量回调→收复首板高(二波近似)",
        "history_days": 30,
        **_DEGRADED_DAILY,
    },
)
def s10_second_wave(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return structure_factors.n_pattern(
        data,
        {
            "max_pullback_days": int(params.get("max_pullback_days", 5)),
            "kv_max": float(params.get("kv_max", 0.8)),
        },
    )


@register_factor_decorator(
    name="s15_n_pattern",
    display_name="S15 N字(降级)",
    description=(
        "定义：B 层 S15 N 字的日线近似，直接复用票 74 的 n_pattern。"
        "计算：首板涨停 → 回调不破首板最低 → 回调期 k_v<1.0 → 再起日收盘收复首板最高。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close/volume/raw_close 与涨停状态。"
        "判断意义：1代表N字再起日；降级标记 daily_only_approximation，目标位 TP1/TP2 不在此因子内。"
    ),
    category="tech",
    params={"max_pullback_days": 5},
    preprocess=[],
    metadata={"definition": "首板→缩量回调→收复首板高(N字)", "history_days": 30, **_DEGRADED_DAILY},
)
def s15_n_pattern(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return structure_factors.n_pattern(
        data, {"max_pullback_days": int(params.get("max_pullback_days", 5))}
    )


def _event_values(extreme: pd.DataFrame, flags: pd.DataFrame, k: int) -> pd.DataFrame:
    """把确认日标记映射回 k 根之前的极值，供「最近两次摆动」比较。"""
    return extreme.shift(k).where(flags == 1)


@register_factor_decorator(
    name="s35_dow_confirm",
    display_name="S35 道氏确认(降级)",
    description=(
        "定义：B 层 S35 道氏趋势确认的日线近似。"
        "计算：用 k=2 已确认摆动点检查最近两个相邻摆动高点、两个相邻摆动低点是否同时抬高，"
        "且当日收盘 > 最近确认摆动高点 + 0.5×ATR14、量能 k_v>1.5 时输出1。"
        "摆动点不足两个或数据不足输出NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close/volume 前复权日线面板。"
        "判断意义：1代表道氏高低点递进后的放量突破；降级标记 daily_only_approximation，"
        "摆动点由日线分型近似，未做人工结构标注。"
    ),
    category="tech",
    params={"k": 2, "atr_window": 14, "atr_mult": 0.5, "kv_min": 1.5},
    preprocess=[],
    metadata={"definition": "摆动高低点递进+放量突破前高", "history_days": 40, **_DEGRADED_DAILY},
)
def s35_dow_confirm(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    k = int(params.get("k", 2))
    atr_window = int(params.get("atr_window", 14))
    atr_mult = float(params.get("atr_mult", 0.5))
    kv_min = float(params.get("kv_min", 1.5))
    high, low, close = data.qfq_high, data.qfq_low, data.qfq_close
    if high.empty or low.empty or close.empty:
        return pd.DataFrame()
    swing_h = structure_factors.swing_high(data, {"k": k})
    swing_l = structure_factors.swing_low(data, {"k": k})
    atr = atr_panel(high, low, close, atr_window)
    kv = volume_factors.kv_prev5(data, {})
    if swing_h.empty or swing_l.empty or atr.empty or kv.empty:
        return pd.DataFrame()

    high_events = _event_values(high, swing_h, k)
    low_events = _event_values(low, swing_l, k)
    # 最近一次摆动值直接前填；"上一次摆动"只在出现新摆动确认时刷新，
    # 之后一直保持，这样突破日不必与摆动确认日重合。
    last_high = high_events.ffill()
    prev_high = last_high.shift(1).where(high_events.notna()).ffill()
    last_low = low_events.ffill()
    prev_low = last_low.shift(1).where(low_events.notna()).ffill()

    rising = (last_high > prev_high) & (last_low > prev_low)
    breakout = close > last_high + atr_mult * atr
    signal = rising & breakout & (kv > kv_min)
    valid = (
        last_high.notna()
        & prev_high.notna()
        & last_low.notna()
        & prev_low.notna()
        & atr.notna()
        & kv.notna()
        & close.notna()
    )
    return signal.astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="s37_chip_concentration",
    display_name="S37 筹码集中度(降级)",
    description=(
        "定义：B 层 S37 筹码分布战法依赖 CYQ90 筹码集中度与筹码峰数据，平台没有该数据源。"
        "计算：无 CYQ90 时输出与收盘面板同形的全 NaN，不用 close/amount/volume 伪造筹码值。"
        "数据：需要外部筹码分布数据；当前仅返回 NaN 占位并标注降级。"
        "判断意义：NaN 表示不可判定；配置引用本因子时报告会记入 data_missing_flags。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={
        "definition": "CYQ90<12% + 站上筹码峰（无数据）",
        "history_days": 0,
        "degraded": True,
        "degraded_reason": "chip_data_missing",
        "family": "degraded",
        "rule_version": "v3.1",
        "data_missing_flags": ["cyq90"],
    },
)
def s37_chip_concentration(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = data.qfq_close
    if close.empty:
        return pd.DataFrame()
    return pd.DataFrame(float("nan"), index=close.index, columns=close.columns)
