"""股票池过滤器：板块 / ST / 停牌 / 涨跌停 / 市值 / 行业 / 财务指标。

输入为单日截面 meta（index=symbol），过滤器逐项可验证，
任一项不满足即记入排除原因（首次失败原因优先）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

import pandas as pd

from quant.strategy.config import FilterConfig

FILTER_BOARD = "board"
FILTER_ST = "st"
FILTER_SUSPEND = "suspend"
FILTER_LIMIT = "limit"
FILTER_MKTCAP = "mktcap"
FILTER_INDUSTRY = "industry"
FILTER_ROE = "roe"
FILTER_DEBT = "debt_ratio"

# 过滤器 → meta 必需列（用于可读报错）
REQUIRED_META_COLUMNS: dict[str, tuple[str, ...]] = {
    FILTER_BOARD: ("board",),
    FILTER_ST: ("is_st",),
    FILTER_SUSPEND: ("tradestatus",),
    FILTER_LIMIT: ("limit_up", "limit_down"),
    FILTER_MKTCAP: ("circ_mv",),
    FILTER_INDUSTRY: ("industry",),
    FILTER_ROE: ("roe",),
    FILTER_DEBT: ("debt_ratio",),
}

REQUIRED_META_DOC = """meta 需为单日截面（index=symbol），按过滤器要求包含列：
  board, is_st, tradestatus(1=正常/0=停牌), limit_up, limit_down,
  circ_mv(亿元), industry, roe(小数), debt_ratio(小数)"""


@dataclass
class FilterResult:
    """过滤结果：可交易候选、排除原因，以及「整列无值因而无法判定」的过滤器。

    `unavailable` 里的过滤器被**跳过**而不是全数淘汰：上游字段整列为空
    （如 `financial_report` 缺资产负债表 ⇒ `debt_ratio` 全 NaN）时，
    「不知道」不能被执行成「都不合格」。跳过必须上报，空榜不等于没问题。
    """

    eligible: list[str]
    excluded: dict[str, str] = field(default_factory=dict)
    unavailable: list[str] = field(default_factory=list)


def _require(df: pd.DataFrame, columns: tuple[str, ...], filter_name: str) -> None:
    missing = [col for col in columns if col not in df.columns]
    if missing:
        raise ValueError(f"过滤器 {filter_name!r} 缺少 meta 列 {missing}。\n{REQUIRED_META_DOC}")


def _col(df: pd.DataFrame, name: str) -> pd.Series:
    return cast(pd.Series, df[name])


def _as_bool(series: pd.Series) -> pd.Series:
    if series.dtype == bool:
        return series.fillna(False).astype(bool)
    numeric = cast(pd.Series, pd.to_numeric(series, errors="coerce"))
    return numeric.fillna(0) != 0


def apply_filters(meta: pd.DataFrame, filters: FilterConfig) -> FilterResult:
    """按配置过滤单日截面，返回候选列表与排除原因。"""
    if meta.empty:
        return FilterResult(eligible=[])

    df = meta.copy()
    df.index = df.index.astype(str)
    excluded: dict[str, str] = {}
    unavailable: list[str] = []

    def mark(mask: pd.Series, reason: str) -> None:
        for symbol in df.index[mask.fillna(False).to_numpy()]:
            excluded.setdefault(symbol, reason)

    def judgable(filter_name: str) -> bool:
        """该过滤器需要的 meta 列是否至少有一个值可判；整列无值则记为不可判定。"""
        for column in REQUIRED_META_COLUMNS[filter_name]:
            if bool(_col(df, column).notna().any()):
                return True
        unavailable.append(filter_name)
        return False

    if filters.board is not None:
        _require(df, REQUIRED_META_COLUMNS[FILTER_BOARD], FILTER_BOARD)
        if judgable(FILTER_BOARD):
            mark(~_col(df, "board").isin(filters.board), FILTER_BOARD)

    if not filters.st:
        _require(df, REQUIRED_META_COLUMNS[FILTER_ST], FILTER_ST)
        if judgable(FILTER_ST):
            mark(_as_bool(_col(df, "is_st")), FILTER_ST)

    if not filters.suspend:
        _require(df, REQUIRED_META_COLUMNS[FILTER_SUSPEND], FILTER_SUSPEND)
        if judgable(FILTER_SUSPEND):
            status = cast(pd.Series, pd.to_numeric(_col(df, "tradestatus"), errors="coerce"))
            mark(status.isna() | (status == 0), FILTER_SUSPEND)

    if not filters.limit:
        _require(df, REQUIRED_META_COLUMNS[FILTER_LIMIT], FILTER_LIMIT)
        if judgable(FILTER_LIMIT):
            mark(
                _as_bool(_col(df, "limit_up")) | _as_bool(_col(df, "limit_down")),
                FILTER_LIMIT,
            )

    if filters.mktcap is not None:
        _require(df, REQUIRED_META_COLUMNS[FILTER_MKTCAP], FILTER_MKTCAP)
        if judgable(FILTER_MKTCAP):
            low, high = filters.mktcap
            circ_mv = cast(pd.Series, pd.to_numeric(_col(df, "circ_mv"), errors="coerce"))
            mark(circ_mv.isna() | (circ_mv < low) | (circ_mv > high), FILTER_MKTCAP)

    if filters.industry_include is not None or filters.industry_exclude:
        _require(df, REQUIRED_META_COLUMNS[FILTER_INDUSTRY], FILTER_INDUSTRY)
        if judgable(FILTER_INDUSTRY):
            if filters.industry_include is not None:
                mark(~_col(df, "industry").isin(filters.industry_include), FILTER_INDUSTRY)
            if filters.industry_exclude:
                mark(_col(df, "industry").isin(filters.industry_exclude), FILTER_INDUSTRY)

    if filters.roe_min is not None:
        _require(df, REQUIRED_META_COLUMNS[FILTER_ROE], FILTER_ROE)
        if judgable(FILTER_ROE):
            roe = cast(pd.Series, pd.to_numeric(_col(df, "roe"), errors="coerce"))
            mark(roe.isna() | (roe < filters.roe_min), FILTER_ROE)

    if filters.debt_ratio_max is not None:
        _require(df, REQUIRED_META_COLUMNS[FILTER_DEBT], FILTER_DEBT)
        if judgable(FILTER_DEBT):
            debt = cast(pd.Series, pd.to_numeric(_col(df, "debt_ratio"), errors="coerce"))
            mark(debt.isna() | (debt > filters.debt_ratio_max), FILTER_DEBT)

    eligible = sorted(symbol for symbol in df.index if symbol not in excluded)
    return FilterResult(eligible=eligible, excluded=excluded, unavailable=unavailable)
