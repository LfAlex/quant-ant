"""逐日停牌/ST 状态宽表入库与查询。

数据来源：baostock 日 K 的 tradestatus/isST 字段（已随日线数据拉取）。
用途：撮合时判断任意 symbol×date 是否可交易（停牌/ST）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
from psycopg.connection import Connection


@dataclass
class StockStatus:
    symbol: str
    trade_date: date
    tradestatus: int | None = None  # 1=正常交易, 0=停牌
    is_st: int | None = None  # 1=ST, 0=非ST
    source: str = "baostock"


def extract_status_from_daily(df: pd.DataFrame, symbol: str) -> list[StockStatus]:
    """从含 tradestatus/isST 列的日线 DataFrame 提取状态记录。"""
    records: list[StockStatus] = []
    for _, row in df.iterrows():
        td = row["date"]
        if isinstance(td, pd.Timestamp):
            td = td.date()

        ts = row.get("tradestatus")
        st = row.get("isST")

        ts_val: int | None = None
        if ts is not None and not (isinstance(ts, float) and pd.isna(ts)):
            ts_val = int(ts)  # type: ignore[arg-type]

        st_val: int | None = None
        if st is not None and not (isinstance(st, float) and pd.isna(st)):
            st_val = int(st)  # type: ignore[arg-type]

        records.append(
            StockStatus(
                symbol=symbol,
                trade_date=td,  # type: ignore[arg-type]
                tradestatus=ts_val,
                is_st=st_val,
                source="baostock",
            )
        )
    return records


def store_status(conn: Connection, records: list[StockStatus]) -> int:
    """状态宽表入库（upsert）。"""
    if not records:
        return 0
    rows = [(r.symbol, r.trade_date, r.tradestatus, r.is_st, r.source) for r in records]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO stock_status (symbol, trade_date, tradestatus, is_st, source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (symbol, trade_date) DO UPDATE SET
              tradestatus = EXCLUDED.tradestatus,
              is_st = EXCLUDED.is_st,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def get_status(
    conn: Connection,
    symbol: str,
    trade_date: date,
) -> StockStatus | None:
    """查询任意 symbol×date 的交易状态。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, trade_date, tradestatus, is_st, source "
            "FROM stock_status WHERE symbol = %s AND trade_date = %s",
            (symbol, trade_date),
        )
        row = cur.fetchone()

    if row is None:
        return None

    return StockStatus(
        symbol=row[0],
        trade_date=row[1],
        tradestatus=int(row[2]) if row[2] is not None else None,
        is_st=int(row[3]) if row[3] is not None else None,
        source=row[4],
    )


def get_status_range(
    conn: Connection,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """查询指定股票区间状态。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, trade_date, tradestatus, is_st, source
            FROM stock_status
            WHERE symbol = %s AND trade_date BETWEEN %s AND %s
            ORDER BY trade_date
            """,
            (symbol, start, end),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(
            columns=pd.Index(
                [
                    "symbol",
                    "trade_date",
                    "tradestatus",
                    "is_st",
                    "source",
                ]
            )
        )

    return pd.DataFrame(
        rows,
        columns=pd.Index(
            [
                "symbol",
                "trade_date",
                "tradestatus",
                "is_st",
                "source",
            ]
        ),
    )


def is_tradeable(conn: Connection, symbol: str, trade_date: date) -> bool:
    """判断指定 symbol×date 是否可交易（非停牌且非 ST 不阻断交易，仅停牌阻断）。"""
    status = get_status(conn, symbol, trade_date)
    if status is None:
        return False
    return status.tradestatus == 1
