"""概念板块成分：快照入库与读取（P2 龙头扩散数据源）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger


@dataclass
class ConceptMember:
    snap_date: date
    concept_name: str
    symbol: str
    source: str | None = None


def store_concept_members(conn: Connection, members: list[ConceptMember]) -> int:
    if not members:
        return 0
    rows = [(m.snap_date, m.concept_name, m.symbol, m.source) for m in members]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO concept_member (snap_date, concept_name, symbol, source)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (snap_date, concept_name, symbol) DO UPDATE SET
                source = EXCLUDED.source
            """,
            rows,
        )
    logger.info("concept_member 落库 {} 条", len(rows))
    return len(rows)


def load_concept_members(
    conn: Connection,
    snap_date: date | None = None,
) -> pd.DataFrame:
    """读取概念成分；不给日期时取最近快照日。"""
    with conn.cursor() as cur:
        if snap_date is None:
            cur.execute("SELECT max(snap_date) FROM concept_member")
            row = cur.fetchone()
            snap_date = row[0] if row else None
        if snap_date is None:
            return pd.DataFrame(columns=pd.Index(["snap_date", "concept_name", "symbol"]))
        cur.execute(
            """
            SELECT snap_date, concept_name, symbol
            FROM concept_member
            WHERE snap_date = %s
            ORDER BY concept_name, symbol
            """,
            (snap_date,),
        )
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=pd.Index(["snap_date", "concept_name", "symbol"]))
