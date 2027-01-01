"""资金流入库与查询（fund_flow 表）。

数据源：东财个股资金流（主）/ 同花顺资金流排行（备），见 fund_flow_parse。
口径：main_net_amount 为「主力净流入净额」（元）；备源同花顺为全单净额。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

import pandas as pd
from psycopg.connection import Connection

FLOW_COLUMNS = pd.Index(["trade_date", "symbol", "main_net_amount", "source"])
FUND_FLOW_CHANNEL = "fund_flow_history"

_CHANNEL_STATE_DDL = """
CREATE TABLE IF NOT EXISTS ingest_channel_state (
  channel        varchar(64) PRIMARY KEY,
  cooldown_until timestamptz,
  reason         text,
  updated_at     timestamptz NOT NULL DEFAULT now()
)
"""


@dataclass
class FundFlowRecord:
    trade_date: date
    symbol: str
    main_net_amount: float
    source: str = "akshare"


def store_fund_flow(conn: Connection, records: list[FundFlowRecord]) -> int:
    """批量 upsert 入 fund_flow 表（幂等）。"""
    if not records:
        return 0
    rows = [(r.trade_date, r.symbol, r.main_net_amount, r.source) for r in records]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO fund_flow (trade_date, symbol, main_net_amount, source)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol) DO UPDATE SET
                main_net_amount = EXCLUDED.main_net_amount,
                source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def records_from_frame(frame: pd.DataFrame) -> list[FundFlowRecord]:
    """标准 frame → 记录列表。"""
    if frame is None or frame.empty:
        return []
    return [
        FundFlowRecord(
            trade_date=cast(date, row["trade_date"]),
            symbol=str(row["symbol"]),
            main_net_amount=float(row["main_net_amount"]),
            source=str(row["source"]),
        )
        for _, row in frame.iterrows()
    ]


def load_fund_flow_dates(
    conn: Connection,
    start: date,
    end: date,
    symbols: list[str],
) -> dict[str, set[date]]:
    """一次查询返回窗口内各标的已有日期，供增量回补计算缺口。"""
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, trade_date FROM fund_flow
            WHERE trade_date BETWEEN %s AND %s AND symbol = ANY(%s)
            """,
            (start, end, symbols),
        )
        rows = cur.fetchall()
    covered = {symbol: set() for symbol in symbols}
    for symbol, trade_date in rows:
        covered.setdefault(str(symbol), set()).add(trade_date)
    return covered


def load_fund_flow(
    conn: Connection,
    start: date,
    end: date,
    symbols: list[str] | None = None,
) -> pd.DataFrame:
    """读取区间资金流明细。"""
    sql = """
        SELECT trade_date, symbol, main_net_amount, source
        FROM fund_flow
        WHERE trade_date BETWEEN %s AND %s
    """
    params: list[object] = [start, end]
    if symbols:
        sql += " AND symbol = ANY(%s)"
        params.append(symbols)
    sql += " ORDER BY trade_date, symbol"
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    if not rows:
        return pd.DataFrame(columns=FLOW_COLUMNS)
    frame = pd.DataFrame(rows, columns=FLOW_COLUMNS)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
    frame["symbol"] = frame["symbol"].astype(str)
    frame["main_net_amount"] = pd.to_numeric(frame["main_net_amount"], errors="coerce")
    return frame


def _ensure_channel_table(conn: Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(_CHANNEL_STATE_DDL)
    conn.commit()


def load_channel_cooldown(conn: Connection, channel: str = FUND_FLOW_CHANNEL) -> datetime | None:
    """读取渠道冷却截止时间；未记录时返回 None。"""
    _ensure_channel_table(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cooldown_until FROM ingest_channel_state WHERE channel = %s",
            (channel,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def set_channel_cooldown(
    conn: Connection,
    until: datetime,
    reason: str,
    channel: str = FUND_FLOW_CHANNEL,
) -> None:
    """记录渠道不可用冷却期，冷却期内不再发起同类抓取。"""
    _ensure_channel_table(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingest_channel_state (channel, cooldown_until, reason, updated_at)
            VALUES (%s, %s, %s, now())
            ON CONFLICT (channel) DO UPDATE SET
                cooldown_until = EXCLUDED.cooldown_until,
                reason = EXCLUDED.reason,
                updated_at = now()
            """,
            (channel, until, reason),
        )
    conn.commit()


def clear_channel_cooldown(conn: Connection, channel: str = FUND_FLOW_CHANNEL) -> None:
    """渠道恢复后清除冷却标记。"""
    _ensure_channel_table(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM ingest_channel_state WHERE channel = %s", (channel,))
    conn.commit()
