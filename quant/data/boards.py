"""行业与概念板块刷新：申万二级 + 东财行业 + 东财概念。

三个数据源各司其职：
- 申万二级（131 个，含「半导体」）→ sw_industry_map，带计入日期，可做时点回放
- 东财行业（L2 优先）→ board_snapshot(board_type='industry')
- 东财概念（553 个，含「存储芯片」）→ concept_member

脚本与任务中心（board_refresh）共用这里的实现，避免两套逻辑漂移。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import cast

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.concept import ConceptMember, store_concept_members
from quant.data.industry import IndustryMapping, store_board_snapshot, store_industry
from quant.data.ingestion.akshare_adapter import AkShareAdapter

STEPS = ("sw_industry", "em_industry", "em_concept")


@dataclass
class BoardRefreshSummary:
    sw_rows: int = 0
    em_industry_rows: int = 0
    concept_rows: int = 0
    symbols: int = 0
    snap_date: date | None = None
    failures: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "sw_rows": self.sw_rows,
            "em_industry_rows": self.em_industry_rows,
            "concept_rows": self.concept_rows,
            "symbols": self.symbols,
            "snap_date": self.snap_date.isoformat() if self.snap_date else None,
            "failures": dict(self.failures),
        }


def pick_industry(frame: pd.DataFrame) -> pd.DataFrame:
    """每股一条行业：优先 L2（半导体），缺失时退 L1（电子）。"""
    industries = cast(pd.DataFrame, frame[frame["board_type"] == "行业"]).copy()
    if industries.empty:
        return industries
    with_l2 = cast(pd.DataFrame, industries[industries["board_level"] == 2])
    missing = set(industries["symbol"]) - set(with_l2["symbol"])
    fallback = cast(
        pd.DataFrame,
        industries[industries["symbol"].isin(list(missing)) & (industries["board_level"] == 1)],
    )
    picked = pd.concat([with_l2, fallback], ignore_index=True)
    return picked.drop_duplicates(subset=["symbol"], keep="first")


def _store_sw(conn: Connection, frame: pd.DataFrame) -> int:
    mappings = [
        IndustryMapping(
            symbol=str(row["symbol"]),
            sw_code=str(row["sw_code"])[:16],
            sw_name=str(row["sw_name"])[:32],
            effective_date=cast(date, row["effective_date"]),
            parent_name=(str(row["parent_name"])[:32] if row.get("parent_name") else None),
            source="sw",
        )
        for _, row in frame.iterrows()
    ]
    return store_industry(conn, mappings)


def refresh_boards(
    conn: Connection,
    snap_date: date,
    *,
    include_sw: bool = True,
    include_em: bool = True,
    include_concepts: bool = True,
    on_step: Callable[[str], None] | None = None,
) -> BoardRefreshSummary:
    """按需刷新三类归属；单个来源失败只记 failures，不影响其余来源。"""
    summary = BoardRefreshSummary(snap_date=snap_date)
    adapter = AkShareAdapter()

    if include_sw:
        if on_step is not None:
            on_step("sw_industry")
        try:
            summary.sw_rows = _store_sw(conn, adapter.fetch_sw_industry())
        except Exception as exc:  # noqa: BLE001 - 单源失败不阻断其余
            summary.failures["sw_industry"] = f"{type(exc).__name__}: {exc}"
            logger.warning("申万二级刷新失败：{}", exc)

    if include_em or include_concepts:
        if on_step is not None:
            on_step("em_industry")
        try:
            frame = adapter.fetch_em_board_members()
            summary.symbols = int(frame["symbol"].nunique()) if not frame.empty else 0
            if include_em:
                picked = pick_industry(frame)
                summary.em_industry_rows = store_board_snapshot(
                    conn,
                    snap_date,
                    "industry",
                    [
                        (
                            str(row["symbol"]),
                            str(row["board_name"])[:64],
                            str(row["board_code"])[:16],
                        )
                        for _, row in picked.iterrows()
                    ],
                )
            if include_concepts:
                if on_step is not None:
                    on_step("em_concept")
                concepts = frame[frame["board_type"] == ""]
                summary.concept_rows = store_concept_members(
                    conn,
                    [
                        ConceptMember(
                            snap_date=snap_date,
                            concept_name=str(row["board_name"])[:64],
                            symbol=str(row["symbol"]),
                            source="em",
                        )
                        for _, row in concepts.iterrows()
                    ],
                )
        except Exception as exc:  # noqa: BLE001 - 东财口径失败不影响申万
            summary.failures["em"] = f"{type(exc).__name__}: {exc}"
            logger.warning("东财板块刷新失败：{}", exc)

    logger.info(
        "板块刷新完成：申万 {} 条，东财行业 {} 条，概念 {} 条，覆盖 {} 只",
        summary.sw_rows,
        summary.em_industry_rows,
        summary.concept_rows,
        summary.symbols,
    )
    return summary
