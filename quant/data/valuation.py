"""估值数据：daily_valuation 双源合并（pe_ttm/pb）。

数据源：
- AkShare stock_value_em（2018 至今）
- baostock peTTM（回退，2018 前）

合并规则：优先 AkShare，缺失时回退 baostock，source 字段标注来源。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger


@dataclass
class DailyValuation:
    """逐日估值数据类。"""

    symbol: str
    trade_date: date
    pe_ttm: Decimal | None = None
    pb: Decimal | None = None
    source: str | None = None  # akshare / baostock / merged


def store_valuation(conn: Connection, valuations: list[DailyValuation]) -> int:
    """批量 upsert 入 daily_valuation 表。"""
    if not valuations:
        return 0

    rows = []
    for v in valuations:
        rows.append(
            (
                v.symbol,
                v.trade_date,
                float(v.pe_ttm) if v.pe_ttm is not None else None,
                float(v.pb) if v.pb is not None else None,
                v.source,
            )
        )

    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO daily_valuation (symbol, trade_date, pe_ttm, pb, source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (symbol, trade_date) DO UPDATE SET
                pe_ttm = EXCLUDED.pe_ttm,
                pb = EXCLUDED.pb,
                source = EXCLUDED.source
            """,
            rows,
        )

    logger.info("daily_valuation 落库 {} 条", len(rows))
    return len(rows)


def get_valuation(
    conn: Connection,
    symbol: str,
    trade_date: date,
) -> DailyValuation | None:
    """查询单只股票单日估值。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, trade_date, pe_ttm, pb, source
            FROM daily_valuation
            WHERE symbol = %s AND trade_date = %s
            """,
            (symbol, trade_date),
        )
        row = cur.fetchone()
        if row is None:
            return None

        return DailyValuation(
            symbol=row[0],
            trade_date=row[1],
            pe_ttm=Decimal(str(row[2])) if row[2] is not None else None,
            pb=Decimal(str(row[3])) if row[3] is not None else None,
            source=row[4],
        )


def get_valuation_series(
    conn: Connection,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """查询估值时间序列。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, trade_date, pe_ttm, pb, source
            FROM daily_valuation
            WHERE symbol = %s AND trade_date >= %s AND trade_date <= %s
            ORDER BY trade_date
            """,
            (symbol, start, end),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(columns=pd.Index(["symbol", "trade_date", "pe_ttm", "pb", "source"]))

    return pd.DataFrame(rows, columns=pd.Index(["symbol", "trade_date", "pe_ttm", "pb", "source"]))


def merge_valuation_sources(
    akshare_df: pd.DataFrame,
    baostock_df: pd.DataFrame,
    symbol: str,
) -> list[DailyValuation]:
    """合并双源估值数据：优先 AkShare，缺失时回退 baostock。

    akshare_df: columns [trade_date, pe_ttm, pb]
    baostock_df: columns [trade_date, pe_ttm, pb]
    """
    merged = {}

    # 先填充 baostock
    for _, row in baostock_df.iterrows():
        td = row["trade_date"]
        merged[td] = DailyValuation(
            symbol=symbol,
            trade_date=td,  # type: ignore[arg-type]
            pe_ttm=Decimal(str(row["pe_ttm"])) if pd.notna(row.get("pe_ttm")) else None,  # type: ignore[arg-type]
            pb=Decimal(str(row["pb"])) if pd.notna(row.get("pb")) else None,  # type: ignore[arg-type]
            source="baostock",
        )

    # AkShare 覆盖
    for _, row in akshare_df.iterrows():
        td = row["trade_date"]
        merged[td] = DailyValuation(
            symbol=symbol,
            trade_date=td,  # type: ignore[arg-type]
            pe_ttm=Decimal(str(row["pe_ttm"])) if pd.notna(row.get("pe_ttm")) else None,  # type: ignore[arg-type]
            pb=Decimal(str(row["pb"])) if pd.notna(row.get("pb")) else None,  # type: ignore[arg-type]
            source="akshare",
        )

    return list(merged.values())
