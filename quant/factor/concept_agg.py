"""概念成分聚合工具：时点快照、板块指标、成分映射。

概念成分按 `snap_date` 保存，聚合时只使用 <= 当前交易日的最新快照，
避免用未来成分回算历史（"成分变更保留日期"）。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from typing import cast

import numpy as np
import pandas as pd

from quant.core.numeric import normalized_dates


def normalize_members(frame: pd.DataFrame) -> pd.DataFrame:
    """标准化概念成分为 [snap_date, concept_name, symbol] 并去重。"""
    if frame is None or frame.empty:
        return pd.DataFrame(columns=pd.Index(["snap_date", "concept_name", "symbol"]))
    data = frame.loc[:, ["snap_date", "concept_name", "symbol"]].copy()
    data["snap_date"] = pd.to_datetime(data["snap_date"]).dt.normalize()
    data["concept_name"] = data["concept_name"].astype(str)
    data["symbol"] = data["symbol"].astype(str)
    data = data.dropna(subset=["snap_date", "concept_name", "symbol"])
    return data.drop_duplicates(subset=["snap_date", "concept_name", "symbol"])


def date_index(dates: Iterable) -> pd.DatetimeIndex:
    return normalized_dates(pd.to_datetime(list(dates)))


def snapshot_blocks(
    members: pd.DataFrame,
    dates: pd.DatetimeIndex,
) -> Iterator[tuple[np.ndarray, pd.DataFrame]]:
    """按快照分组：产出 (交易日行号, 该快照成分)。

    快照日之后的交易日使用最近一次快照；首个快照之前的日期无成分（跳过）。
    """
    if members.empty or len(dates) == 0:
        return
    snap_dates = (
        pd.DatetimeIndex(pd.to_datetime(members["snap_date"]).dt.normalize())
        .sort_values()
        .unique()
        .to_numpy(dtype="datetime64[ns]")
    )
    positions = snap_dates.searchsorted(dates.to_numpy(), side="right") - 1
    for position in sorted({int(p) for p in positions if p >= 0}):
        rows = np.where(positions == position)[0]
        block = cast(pd.DataFrame, members[members["snap_date"] == snap_dates[position]])
        yield rows, block


def concept_aggregate(
    members: pd.DataFrame,
    panel: pd.DataFrame,
    dates: pd.DatetimeIndex,
    *,
    how: str = "mean",
) -> pd.DataFrame:
    """按概念聚合个股面板 → date × concept。

    how: mean / sum / max；成员不在面板列中时忽略。
    """
    if panel is None or panel.empty or members.empty:
        return pd.DataFrame(index=dates)
    aligned = panel.copy()
    aligned.index = date_index(aligned.index)
    aligned.columns = aligned.columns.astype(str)
    concepts = sorted(members["concept_name"].unique())
    out = pd.DataFrame(np.nan, index=dates, columns=pd.Index(concepts))
    for rows, block in snapshot_blocks(members, dates):
        block_dates = dates[rows]
        available = aligned.reindex(block_dates)
        for concept, group in block.groupby("concept_name", sort=False):
            symbols = [s for s in group["symbol"] if s in available.columns]
            if not symbols:
                continue
            sub = available[symbols]
            if how == "mean":
                values = sub.mean(axis=1)
            elif how == "sum":
                values = sub.sum(axis=1, min_count=1)
            elif how == "max":
                values = sub.max(axis=1)
            else:
                raise ValueError(f"未知聚合方式 {how!r}")
            out.iloc[rows, out.columns.get_loc(concept)] = np.asarray(values)
    return out


def concept_rank(
    members: pd.DataFrame,
    panels: Sequence[tuple[pd.DataFrame, float]],
    dates: pd.DatetimeIndex,
) -> pd.DataFrame:
    """概念内截面百分位排名加权 → date × concept（0~1，越大越领先）。"""
    if members.empty or not panels:
        return pd.DataFrame(index=dates)
    prepared: list[tuple[pd.DataFrame, float]] = []
    for panel, weight in panels:
        if panel is None or panel.empty:
            continue
        aligned = panel.copy()
        aligned.index = date_index(aligned.index)
        aligned.columns = aligned.columns.astype(str)
        prepared.append((aligned, weight))
    if not prepared:
        return pd.DataFrame(index=dates)

    concepts = sorted(members["concept_name"].unique())
    out = pd.DataFrame(np.nan, index=dates, columns=pd.Index(concepts))
    for rows, block in snapshot_blocks(members, dates):
        block_dates = dates[rows]
        for concept, group in block.groupby("concept_name", sort=False):
            symbols = [
                s for s in group["symbol"] if all(s in panel.columns for panel, _ in prepared)
            ]
            if not symbols:
                continue
            combined: pd.Series | None = None
            for panel, weight in prepared:
                ranked = panel.reindex(block_dates)[symbols].rank(axis=1, pct=True)
                combined = ranked * weight if combined is None else combined + ranked * weight
            assert combined is not None
            out.iloc[rows, out.columns.get_loc(concept)] = combined.mean(axis=1).to_numpy()
    return out


def map_concepts_to_stocks(
    concept_values: pd.DataFrame,
    members: pd.DataFrame,
    dates: pd.DatetimeIndex,
    *,
    how: str = "max",
) -> pd.DataFrame:
    """把板块指标映射到成分股：同一股票取所属概念中的最优值。"""
    if concept_values.empty or members.empty:
        return pd.DataFrame(index=dates)
    symbols = sorted(members["symbol"].unique())
    matrix = np.full((len(dates), len(symbols)), np.nan)
    symbol_pos = {symbol: index for index, symbol in enumerate(symbols)}
    concept_pos = {name: index for index, name in enumerate(concept_values.columns)}
    for rows, block in snapshot_blocks(members, dates):
        values = concept_values.iloc[rows]
        for concept, group in block.groupby("concept_name", sort=False):
            column = concept_pos.get(concept)
            if column is None:
                continue
            cols = [symbol_pos[s] for s in group["symbol"] if s in symbol_pos]
            if not cols:
                continue
            arr = values.iloc[:, column].to_numpy()[:, None]
            indexer = np.ix_(np.asarray(rows, dtype=np.intp), np.asarray(cols, dtype=np.intp))
            current = matrix[indexer]
            if how != "max":
                raise ValueError(f"未知映射方式 {how!r}")
            matrix[indexer] = np.where(np.isnan(current), arr, np.fmax(current, arr))
    return pd.DataFrame(matrix, index=dates, columns=pd.Index(symbols))


def zscore_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """截面标准化，保留 NaN。"""
    if frame.empty:
        return frame
    mean = frame.mean(axis=1)
    std = cast(pd.Series, frame.std(axis=1)).replace(0, np.nan)
    return frame.sub(mean, axis=0).div(std, axis=0)


def limit_up_flags(data) -> pd.DataFrame:
    """各交易日各股是否涨停（1/0），用于板块涨停家数。"""
    close = data.hfq_close
    pool = data.limit_pool
    if close is None or close.empty or pool is None or pool.empty:
        return pd.DataFrame()
    dates = date_index(close.index)
    flags = pd.DataFrame(0.0, index=dates, columns=pd.Index(close.columns.astype(str)))
    zt = pool[pool["pool_type"].astype(str) == "zt"]
    for _, row in zt.iterrows():
        stamp = cast(pd.Timestamp, pd.Timestamp(row["trade_date"])).normalize()
        symbol = str(row["symbol"])
        if stamp in flags.index and symbol in flags.columns:
            flags.at[stamp, symbol] = 1.0
    return flags
