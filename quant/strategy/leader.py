"""龙头战法候选池：板块强度 → 板块内龙头 → 同概念扩散。

只做同概念成分聚合，不引入图数据库。输入为概念成分快照与两个板块因子面板
（sector_strength / leader_rank），输出可解释的候选池。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import cast

import pandas as pd

from quant.core.numeric import normalized_dates


@dataclass(frozen=True)
class LeaderCandidate:
    symbol: str
    role: str  # leader / diffusion
    concept_name: str
    sector_score: float
    leader_rank: float

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "role": self.role,
            "concept_name": self.concept_name,
            "sector_score": self.sector_score,
            "leader_rank": self.leader_rank,
        }


def _latest_members(members: pd.DataFrame, trade_date: date) -> pd.DataFrame:
    frame = members.copy()
    frame["snap_date"] = pd.to_datetime(frame["snap_date"]).dt.normalize()
    frame["symbol"] = frame["symbol"].astype(str)
    frame["concept_name"] = frame["concept_name"].astype(str)
    target = cast(pd.Timestamp, pd.Timestamp(trade_date)).normalize()
    available = cast(pd.DataFrame, frame.loc[frame["snap_date"] <= target, :])
    if available.empty:
        return frame.iloc[0:0]
    latest = available["snap_date"].max()
    return cast(pd.DataFrame, available.loc[available["snap_date"] == latest, :])


def build_leader_pool(
    trade_date: date,
    members: pd.DataFrame,
    panels: Mapping[str, pd.DataFrame],
    *,
    top_sectors: int = 3,
    leaders_per_sector: int = 2,
    diffusion_per_sector: int = 3,
) -> list[LeaderCandidate]:
    """板块强度 TopN → 每板块龙头 TopK → 同概念扩散候选。

    因子面板须为 date × symbol 截面；缺失的股票不进入候选池。
    """
    strength = panels.get("sector_strength")
    rank = panels.get("leader_rank")
    if strength is None or strength.empty or rank is None or rank.empty:
        return []
    snapshot = _latest_members(members, trade_date)
    if snapshot.empty:
        return []

    stamp = cast(pd.Timestamp, pd.Timestamp(trade_date)).normalize()
    dates = normalized_dates(pd.to_datetime(list(strength.index)))
    if stamp not in dates:
        return []
    if not dates.is_unique:
        raise ValueError("板块强度存在重复交易日")
    position = int(dates.get_indexer([stamp])[0])
    strength_row = pd.Series(strength.iloc[position], dtype=float)
    rank_row = pd.Series(rank.iloc[position], dtype=float)
    strength_row.index = strength_row.index.astype(str)
    rank_row.index = rank_row.index.astype(str)

    candidates: dict[str, LeaderCandidate] = {}
    sectors: list[tuple[str, float]] = []
    for concept, group in snapshot.groupby("concept_name", sort=False):
        values = strength_row.reindex(group["symbol"]).dropna()
        if values.empty:
            continue
        sectors.append((str(concept), float(values.mean())))
    sectors.sort(key=lambda item: item[1], reverse=True)

    for concept, sector_score in sectors[: max(0, top_sectors)]:
        group = snapshot[snapshot["concept_name"] == concept]
        ranked = rank_row.reindex(group["symbol"]).dropna().sort_values(ascending=False)
        symbols = list(map(str, ranked.index))
        leaders = symbols[: max(0, leaders_per_sector)]
        for symbol in leaders:
            _keep(candidates, symbol, "leader", concept, sector_score, rank_row)
        diffusion = [symbol for symbol in symbols if symbol not in leaders]
        for symbol in diffusion[: max(0, diffusion_per_sector)]:
            _keep(candidates, symbol, "diffusion", concept, sector_score, rank_row)

    ordered = sorted(
        candidates.values(),
        key=lambda item: (item.role != "leader", -item.sector_score, -item.leader_rank),
    )
    return ordered


def _keep(
    candidates: dict[str, LeaderCandidate],
    symbol: str,
    role: str,
    concept: str,
    sector_score: float,
    rank_row: pd.Series,
) -> None:
    value = rank_row.get(symbol)
    if value is None or pd.isna(value):
        return
    current = candidates.get(symbol)
    if current is not None:
        if current.role == "leader" and role != "leader":
            return
        if current.role == role and current.sector_score >= sector_score:
            return
    candidates[symbol] = LeaderCandidate(
        symbol=symbol,
        role=role,
        concept_name=concept,
        sector_score=sector_score,
        leader_rank=float(value),
    )
