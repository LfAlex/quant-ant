"""龙虎榜行口径（top_traders 表的两类行，禁止混加）。

``top_traders`` 里同一个 ``(trade_date, symbol)`` 可能同时存在两类行：

* **汇总行** ``seat_name = ''``：个股当日龙虎榜买入/卖出/净买额，来自东财
  ``stock_lhb_detail_em`` 区间接口。这是「个股净买额」的权威口径，
  供 ``lhb_net`` 因子、LLM 证据/校验、决策层金额使用。
* **席位明细行** ``seat_name <> ''``：买卖前五营业部的买入/卖出/净额，
  来自 ``stock_lhb_stock_detail_em`` 逐股逐日接口。这是「席位」粒度，
  供复盘席位净买榜、个股下钻买卖双表使用。买卖两榜席位与金额口径不同，
  席位金额之和 **不等于** 个股汇总净买额（实测可达 1.7 倍）。

历史 ``--backfill`` 只写汇总行，逐日增量只写席位行；补采过渡期两类行会
共存于同一 (日期, 个股)。若被 ``sum(net_amount)`` / 逐行聚合一起累加，
金额会翻倍，席位榜还会多出一个名为 ``-`` 的假席位。

约定（所有消费者必须遵守）：

* 金额/因子口径 → SQL 加 ``LHB_SUMMARY_COND``，只取汇总行；
* 席位展示口径 → 查出全部行后调用 :func:`scope_lhb_rows` 规范化：
  席位明细优先，仅当同组完全没有席位明细时才保留汇总行，二者永不同时出现；
* 纯存在性判断（如是否上榜）→ 两类行都算，无需过滤。

这样补采推进到哪一天，该日的席位榜就自动切换到席位口径，历史未补采日期
仍能用汇总行展示个股净买榜，全程不重复计数。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

# SQL 条件（列名不带表别名，供聚合类查询直接拼接；表 seat_name 为 NOT NULL，
# 保留 IS NULL 判断仅作防御）
LHB_SUMMARY_COND = "(seat_name = '' OR seat_name IS NULL)"
LHB_SEAT_COND = "(seat_name <> '' AND seat_name IS NOT NULL)"

# 上榜原因里的这些关键词披露的是区间合计金额（可能跨多个交易日），
# 不能与当日分时 / 当日成交额直接对应。与前端 lhbShared.reasonScope 一致。
_CUMULATIVE_MARKERS = ("累计", "连续", "异常期间")


def reason_scope(reason: Any) -> str:
    """上榜原因的统计口径：单日 / 多日累计。"""
    text = str(reason or "")
    if any(marker in text for marker in _CUMULATIVE_MARKERS):
        return "多日累计"
    return "单日"


# 金额/因子口径的个股龙虎榜净买额：同一股票同日可能有多张榜，优先取单日榜
# 汇总行中净额绝对值最大的一份（代表榜）；没有单日榜时取多日累计里最大的一份；
# 只有席位明细时退回席位求和。混合区不与席位行相加（不翻倍）。
LHB_NET_AMOUNT_EXPR = """coalesce(
    (array_agg(net_amount ORDER BY abs(net_amount) DESC) FILTER (
        WHERE (seat_name = '' OR seat_name IS NULL) AND reason_scope = '单日'
    ))[1],
    (array_agg(net_amount ORDER BY abs(net_amount) DESC) FILTER (
        WHERE seat_name = '' OR seat_name IS NULL
    ))[1],
    sum(net_amount) FILTER (WHERE seat_name <> '' AND seat_name IS NOT NULL)
)"""

# 单行版本，便于拼接进 SQL 字符串（避免调用方处理换行）
LHB_NET_AMOUNT_SQL = " ".join(LHB_NET_AMOUNT_EXPR.split())


def _is_summary(seat: Any) -> bool:
    return seat is None or str(seat).strip() == ""


def scope_lhb_rows(
    rows: Sequence[Sequence[Any]], *, group_idx: int = 0, seat_idx: int = 2
) -> list[Sequence[Any]]:
    """规范化龙虎榜行：席位明细优先、汇总行兜底，避免金额重复累加。

    ``group_idx`` 指向「分组键」列（``top_traders_review`` 是 symbol，
    ``stock_lhb_history`` 是 trade_date），``seat_idx`` 指向 seat_name 列。
    同一个分组键下只要存在任意席位明细行，就剔除该组所有汇总行；
    完全没有席位明细的分组保留汇总行。返回顺序与输入一致。
    """
    if not rows:
        return []
    groups_with_seats = {row[group_idx] for row in rows if not _is_summary(row[seat_idx])}
    return [
        row
        for row in rows
        if not _is_summary(row[seat_idx]) or row[group_idx] not in groups_with_seats
    ]
