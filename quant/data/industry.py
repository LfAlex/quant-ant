"""申万行业历史映射：含生效日期的行业分类。

同一股票在不同时期可属于不同行业（行业切换可追溯）。
查询时给定 pit_date，返回该日期有效的行业分类。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger


@dataclass
class IndustryMapping:
    """申万行业映射数据类。"""

    symbol: str
    sw_code: str  # 申万代码（二级）
    sw_name: str  # 申万二级行业名称，如「半导体」
    effective_date: date  # 生效日期
    parent_name: str | None = None  # 一级行业，如「电子」
    source: str = "sw"


def store_industry(conn: Connection, mappings: list[IndustryMapping]) -> int:
    """批量 upsert 入 sw_industry_map 表。

    申万成分里会带尚未同步进 stock 表的新股，外键会直接拒绝整批写入，
    所以先按 stock 表现有标的过滤。
    """
    if not mappings:
        return 0

    symbols = sorted({m.symbol for m in mappings})
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock WHERE symbol = ANY(%s)", (symbols,))
        known = {row[0] for row in cur.fetchall()}
    skipped = len(symbols) - len(known)
    if skipped:
        logger.warning("行业映射跳过 {} 只未入 stock 表的标的", skipped)

    rows = [
        (m.symbol, m.sw_code, m.sw_name, m.parent_name, m.source, m.effective_date)
        for m in mappings
        if m.symbol in known
    ]
    if not rows:
        logger.warning("行业映射没有可写入的标的")
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO sw_industry_map
                (symbol, sw_code, sw_name, parent_name, source, effective_date)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (symbol, sw_code, effective_date) DO UPDATE SET
                sw_name = EXCLUDED.sw_name,
                parent_name = EXCLUDED.parent_name,
                source = EXCLUDED.source
            """,
            rows,
        )

    logger.info("sw_industry_map 落库 {} 条", len(rows))
    return len(rows)


def store_board_snapshot(
    conn: Connection,
    snap_date: date,
    board_type: str,
    rows: list[tuple[str, str, str]],
    *,
    source: str = "em",
) -> int:
    """东财行业/概念板块快照入库（board_snapshot 表）。

    rows: [(symbol, board_name, board_code), ...]
    """
    if not rows:
        return 0
    payload = [
        (snap_date, board_type, board_name, symbol, board_code, source)
        for symbol, board_name, board_code in rows
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO board_snapshot
                (snap_date, board_type, board_name, symbol, board_code, source)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (snap_date, board_type, board_name, symbol) DO UPDATE SET
                board_code = EXCLUDED.board_code,
                source = EXCLUDED.source
            """,
            payload,
        )
    logger.info("board_snapshot 落库 {} 条（{}）", len(payload), board_type)
    return len(payload)


def load_board_snapshot(
    conn: Connection,
    symbol: str,
    board_type: str,
    *,
    snap_date: date | None = None,
) -> tuple[date | None, list[dict[str, str]]]:
    """取某标的最近一次快照的板块归属；返回 (快照日期, [{code, name}])。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH latest AS (
                SELECT MAX(snap_date) AS snap_date
                  FROM board_snapshot
                 WHERE board_type = %s AND (%s::date IS NULL OR snap_date = %s)
            )
            SELECT latest.snap_date, board.board_code, board.board_name
              FROM latest
              LEFT JOIN board_snapshot board
                ON board.snap_date = latest.snap_date
               AND board.board_type = %s
               AND board.symbol = %s
             ORDER BY board.board_name
            """,
            (board_type, snap_date, snap_date, board_type, symbol),
        )
        rows = cur.fetchall()
    if not rows or rows[0][0] is None:
        return None, []
    return rows[0][0], [{"code": row[1], "name": row[2]} for row in rows if row[2] is not None]


def get_industry_at(
    conn: Connection,
    symbol: str,
    pit_date: date,
    *,
    source: str = "sw",
) -> IndustryMapping | None:
    """查询 pit_date 当日有效的行业分类。

    逻辑：effective_date <= pit_date 的最新一条记录。一只股票可能同时有申万与
    东财两套口径的行业，必须按 source 过滤，否则会随机命中其中一条。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, sw_code, sw_name, effective_date, parent_name, source
            FROM sw_industry_map
            WHERE symbol = %s AND effective_date <= %s AND source = %s
            ORDER BY effective_date DESC
            LIMIT 1
            """,
            (symbol, pit_date, source),
        )
        row = cur.fetchone()
        if row is None:
            return None

        return IndustryMapping(
            symbol=row[0],
            sw_code=row[1],
            sw_name=row[2],
            effective_date=row[3],
            parent_name=row[4],
            source=row[5],
        )


def get_industry_history(
    conn: Connection,
    symbol: str,
) -> pd.DataFrame:
    """查询行业切换历史。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, sw_code, sw_name, effective_date
            FROM sw_industry_map
            WHERE symbol = %s
            ORDER BY effective_date
            """,
            (symbol,),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(columns=pd.Index(["symbol", "sw_code", "sw_name", "effective_date"]))

    return pd.DataFrame(rows, columns=pd.Index(["symbol", "sw_code", "sw_name", "effective_date"]))
