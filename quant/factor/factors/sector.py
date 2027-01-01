"""板块因子：sector_strength / leader_rank / turnover_agg。

概念成分来自 `concept_member` 时点快照（as-of，不使用未来成分）。
三因子均把板块指标映射到成分股，同一股票取所属板块中的最优值；
历史快照尚未覆盖的日期输出 NaN（不伪造历史成分）。
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.concept_agg import (
    concept_aggregate,
    concept_rank,
    date_index,
    limit_up_flags,
    map_concepts_to_stocks,
    normalize_members,
    zscore_rows,
)
from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="sector_strength",
    display_name="板块强度",
    description=(
        "定义：综合概念板块短中期涨幅和涨停成员占比，形成映射到成分股的板块相对强度分数。"
        "计算：按as-of概念成分分别聚合个股5日、20日涨幅均值并做板块截面zscore，"
        "得分加入0.5*短期z分与0.3*长期z分；有涨停池时再聚合板块涨停占比并加入0.2*z分。"
        "板块分数映射回成分股，同股属于多个概念时取最大值。"
        "数据：FactorData.hfq_close、concept_member的snap_date/concept_name/symbol时点快照及limit_pool。"
        "判断意义：高值代表所属板块兼具较强价格动量与涨停扩散，可识别市场主线及个股所处板块环境。"
    ),
    category="alt",
    params={"short_window": 5, "long_window": 20, "limit_weight": 0.2},
    preprocess=[],
    metadata={
        "source": "concept_member",
        "snapshot_policy": "asof",
        "limit_metric": "板块涨停家数占比",
        "coverage_class": "structural",
        "coverage_note": "厚度受 concept_member 快照数（实测 1 个）约束，重算补不回来",
    },
)
def sector_strength(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """板块强度：R5/R20 涨幅截面 z 分 + 涨停家数占比。"""
    close = data.hfq_close
    members = normalize_members(data.concept_member)
    if close is None or close.empty or members.empty:
        return pd.DataFrame()

    short = int(params.get("short_window", 5))
    long = int(params.get("long_window", 20))
    limit_weight = float(params.get("limit_weight", 0.2))
    panel = close.copy()
    panel.index = date_index(panel.index)
    panel.columns = panel.columns.astype(str)
    dates = pd.DatetimeIndex(panel.index)

    r_short = panel.pct_change(short)
    r_long = panel.pct_change(long)
    score = 0.5 * zscore_rows(concept_aggregate(members, r_short, dates, how="mean"))
    score = score.add(
        0.3 * zscore_rows(concept_aggregate(members, r_long, dates, how="mean")),
        fill_value=0.0,
    )

    flags = limit_up_flags(data)
    if not flags.empty:
        limit_ratio = concept_aggregate(members, flags, dates, how="mean")
        score = score.add(limit_weight * zscore_rows(limit_ratio), fill_value=0.0)

    result = map_concepts_to_stocks(score, members, dates, how="max")
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result.reindex(columns=panel.columns)


@register_factor_decorator(
    name="leader_rank",
    display_name="龙头排名",
    description=(
        "定义：以成交额和20日涨幅的概念内百分位衡量板块龙头特征；实际输出为概念内均值分数，并非个股名次。"
        "计算：各成分股分别计算成交额与20日收益率的当日概念内rank(pct=True)，按0.6和0.4加权，"
        "再对同一概念的成分股加权分取均值；概念分数映射回成员，同股多概念取最大值。"
        "数据：FactorData.amount、hfq_close及concept_member的snap_date/concept_name/symbol，成分按as-of快照选取。"
        "判断意义：高值表示所属概念成员整体在成交额与涨幅上更领先，可比较板块活跃度与强势程度，不应解读为单只股票排名。"
    ),
    category="alt",
    params={"amount_weight": 0.6, "return_weight": 0.4, "return_window": 20},
    preprocess=[],
    metadata={
        "source": "concept_member",
        "snapshot_policy": "asof",
        "definition": "板块内成交额/区间涨幅百分位加权",
        "coverage_class": "structural",
        "coverage_note": "厚度受 concept_member 快照数（实测 1 个）约束，重算补不回来",
    },
)
def leader_rank(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """板块内龙头排名：成交额与 20 日涨幅的板块内百分位。"""
    close = data.hfq_close
    amount = data.amount
    members = normalize_members(data.concept_member)
    if close is None or close.empty or amount is None or amount.empty or members.empty:
        return pd.DataFrame()

    window = int(params.get("return_window", 20))
    amount_weight = float(params.get("amount_weight", 0.6))
    return_weight = float(params.get("return_weight", 0.4))

    returns = close.copy()
    returns.index = date_index(returns.index)
    returns.columns = returns.columns.astype(str)
    returns = returns.pct_change(window)
    amount_panel = amount.copy()
    amount_panel.index = date_index(amount_panel.index)
    amount_panel.columns = amount_panel.columns.astype(str)
    dates = pd.DatetimeIndex(returns.index)

    ranked = concept_rank(
        members,
        [(amount_panel, amount_weight), (returns, return_weight)],
        dates,
    )
    result = map_concepts_to_stocks(ranked, members, dates, how="max")
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result.reindex(columns=returns.columns)


@register_factor_decorator(
    name="turnover_agg",
    display_name="板块换手率聚合",
    description=(
        "定义：实际以成分股成交额相对自身历史均值的增速聚合板块交易活跃度，不使用换手率字段。"
        "计算：逐股计算amount/(此前5日成交额滚动均值)-1，基准shift(1)不含当日且至少需3个观测，"
        "增速截断在-0.95至10；再按as-of概念成分取均值并映射回股票，同股多概念取最大值。"
        "数据：FactorData.amount成交额和concept_member的snap_date/concept_name/symbol时点快照。"
        "判断意义：正值表示板块成交额较各自近期基准扩张，高值可识别资金关注度上升及板块放量，负值表示缩量。"
    ),
    category="alt",
    params={"window": 5, "min_periods": 3},
    preprocess=[],
    metadata={
        "source": "concept_member",
        "snapshot_policy": "asof",
        "definition": "成分股成交额相对自身前 N 日均值的增速，板块内取均值",
        "coverage_class": "structural",
        "coverage_note": "厚度受 concept_member 快照数（实测 1 个）约束，重算补不回来",
    },
)
def turnover_agg(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """板块成交额变化：成分股成交额增速的板块内均值。

    按个股计算 `amount / 前 N 日均值 - 1`，再映射到当日的 as-of 成分股。
    这样不依赖历史成分快照，单日快照也能在当日给出非空截面；
    历史日期仍无成分，输出 NaN。
    """
    amount = data.amount
    members = normalize_members(data.concept_member)
    if amount is None or amount.empty or members.empty:
        return pd.DataFrame()

    window = int(params.get("window", 5))
    min_periods = int(params.get("min_periods", 3))
    panel = amount.copy()
    panel.index = date_index(panel.index)
    panel.columns = panel.columns.astype(str)
    dates = pd.DatetimeIndex(panel.index)

    baseline = cast(pd.DataFrame, panel.rolling(window, min_periods=min_periods).mean()).shift(1)
    change = (panel / baseline.replace(0, np.nan) - 1).clip(lower=-0.95, upper=10.0)
    concept_change = concept_aggregate(members, change, dates, how="mean")
    result = map_concepts_to_stocks(concept_change, members, dates, how="max")
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result.reindex(columns=panel.columns)
