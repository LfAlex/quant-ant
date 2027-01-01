"""社区舆情因子（票 72）：讨论热度排名与高分作者提及。

口径：
- 只消费 `social_post_symbol.source <> 'title'` 的标注；标题匹配只用于页面检索，
  置信度低且易误伤，不进因子。
- PIT：帖子按 `published_at` 落到「首个 09:30 晚于发布时间的交易日」，盘后帖子
  不影响当日盘前截面。
- `social_heat_rank`：近 5 个交易日讨论帖数的横截面百分位（0~1），全市场当日
  无帖子时整行 NaN。
- `social_author_mention`：当日是否有 Top-N 作者提及该股（0/1），当日无任何
  社区数据时为 NaN（未知 ≠ 无人讨论）。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.core.numeric import normalized_dates
from quant.factor.engine import FactorData, register_factor_decorator

HEAT_KEY = "social_heat_counts"
AUTHOR_KEY = "social_author_mentions"


def _panel(data: FactorData, key: str) -> pd.DataFrame:
    frame = data.extra.get(key)
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return pd.DataFrame()
    out = frame.copy()
    out.index = normalized_dates(pd.to_datetime(out.index))
    out.columns = out.columns.astype(str)
    return out.sort_index()


def _price_index(data: FactorData) -> pd.DatetimeIndex | None:
    """面板可多带 15 日预热；输出裁到价格面板日期，避免把预热行写进因子。"""
    frame = data.hfq_close
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    return normalized_dates(pd.to_datetime(frame.index))


@register_factor_decorator(
    name="social_heat_rank",
    display_name="社区讨论热度",
    description=(
        "定义：个股在社区（淘股吧/同花顺）近5个交易日的讨论帖数量，在当日有讨论股票内的百分位排名。"
        "计算：帖子按published_at落到首个09:30晚于发布时间的交易日；只统计平台原生标签与正文$股票$标签"
        "（source为attr/tag），标题匹配不参与；对最近5个交易日计数求和，零讨论记NaN，"
        "其余在有讨论的股票内做横截面pct rank；全市场当日无帖子时整行NaN。"
        "数据：social_post、social_post_symbol，由管线按PIT组装为FactorData.extra面板。"
        "判断意义：值越高代表相对讨论度越高；它是注意力代理，不代表方向，需与价格/情绪因子配合使用。"
    ),
    category="alt",
    params={"window": 5},
    preprocess=[],
    metadata={
        "source": "social_post_symbol",
        "excluded_sources": ["title"],
        "pit": "published_at -> next trade day 09:30",
        "coverage_class": "sample",
        "coverage_note": "社区数据仅覆盖近期，历史回补有限",
    },
)
def social_heat_rank(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    counts = _panel(data, HEAT_KEY)
    if counts.empty:
        return pd.DataFrame()
    window = max(1, int(params.get("window", 5)))
    rolling = cast(pd.DataFrame, counts.rolling(window, min_periods=1).sum())
    active = rolling.where(rolling > 0)
    ranks = active.rank(axis=1, pct=True)
    index = _price_index(data)
    if index is not None:
        ranks = ranks.reindex(index)
    return ranks


@register_factor_decorator(
    name="social_author_mention",
    display_name="高分作者提及",
    description=(
        "定义：当日是否有社会评分排名靠前（Top-N）的作者在社区帖子中提及该股。"
        "计算：帖子按published_at的09:30可见性落到下一交易日；只采用平台原生标签与正文$股票$标签"
        "（source为attr/tag），标题匹配不参与；当日存在任一Top-N作者提及记1，否则记0；"
        "当日没有任何社区帖子时输出NaN，区分「无人提及」与「数据未覆盖」。"
        "数据：social_post、social_post_symbol、social_author_score，由管线按PIT组装为FactorData.extra面板。"
        "判断意义：刻画有历史评分背书的作者注意力，适合作为事件型信号而非连续强度。"
    ),
    category="alt",
    params={"top_n": 50},
    preprocess=[],
    metadata={
        "source": "social_post_symbol+social_author_score",
        "excluded_sources": ["title"],
        "pit": "published_at -> next trade day 09:30",
        "values": {"1": "有Top-N作者提及", "0": "无", "NaN": "当日无社区数据"},
        "coverage_class": "sample",
        "coverage_note": "社区数据仅覆盖近期，历史回补有限",
    },
)
def social_author_mention(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    panel = _panel(data, AUTHOR_KEY)
    if panel.empty:
        return panel
    index = _price_index(data)
    return panel.reindex(index) if index is not None else panel


__all__ = ["HEAT_KEY", "AUTHOR_KEY", "social_author_mention", "social_heat_rank"]
