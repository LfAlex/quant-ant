"""核心宽基 ETF 日份额入库与查询。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
from psycopg.connection import Connection

CORE_ETFS = {
    "510300.SH": "沪深300ETF",
    "510310.SH": "沪深300ETF易方达",
    "510330.SH": "沪深300ETF华夏",
    "159919.SZ": "沪深300ETF嘉实",
    "510050.SH": "上证50ETF",
    "510500.SH": "中证500ETF",
    "512500.SH": "中证500ETF华夏",
    "159845.SZ": "中证1000ETF",
    "512100.SH": "中证1000ETF南方",
    "560010.SH": "中证1000ETF广发",
    "159629.SZ": "中证1000ETF富国",
    "159633.SZ": "中证1000ETF易方达",
    "588000.SH": "科创50ETF",
    "588080.SH": "科创板50ETF",
    "159915.SZ": "创业板ETF",
    "510180.SH": "上证180ETF",
    "159901.SZ": "深证100ETF",
    "515800.SH": "中证800ETF",
}
CORE_ETF_SYMBOLS = tuple(CORE_ETFS)
ETF_SHARE_COLUMNS = pd.Index(
    ["trade_date", "symbol", "name", "shares", "reference_price", "source"]
)


@dataclass
class EtfShareRecord:
    trade_date: date
    symbol: str
    name: str
    shares: float
    reference_price: float | None = None
    source: str = "akshare"


def store_etf_shares(conn: Connection, records: list[EtfShareRecord]) -> int:
    """批量 upsert 核心 ETF 日份额，返回写入行数。"""
    if not records:
        return 0
    rows = [
        (
            record.trade_date,
            record.symbol,
            record.name,
            record.shares,
            record.reference_price,
            record.source,
        )
        for record in records
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO etf_share_daily
              (trade_date, symbol, name, shares, reference_price, source)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol) DO UPDATE SET
              name = EXCLUDED.name,
              shares = EXCLUDED.shares,
              reference_price = EXCLUDED.reference_price,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def load_etf_shares(
    conn: Connection,
    start: date,
    end: date,
    symbols: list[str] | None = None,
) -> pd.DataFrame:
    """读取区间 ETF 日份额；未指定 symbols 时返回全部核心清单数据。"""
    sql = """
        SELECT trade_date, symbol, name, shares, reference_price, source
        FROM etf_share_daily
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
        return pd.DataFrame(columns=ETF_SHARE_COLUMNS)
    frame = pd.DataFrame(rows, columns=ETF_SHARE_COLUMNS)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.date
    frame["symbol"] = frame["symbol"].astype(str)
    frame["shares"] = pd.to_numeric(frame["shares"], errors="coerce")
    frame["reference_price"] = pd.to_numeric(frame["reference_price"], errors="coerce")
    return frame
