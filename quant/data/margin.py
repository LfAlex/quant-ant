"""两融明细入库与查询。

数据来源：AkShare stock_margin_detail_sse / stock_margin_detail_szse。
起始日期：2010-03（融资融券业务启动）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import akshare as ak
import pandas as pd
from psycopg.connection import Connection

from quant.data.ingestion.base import RateLimiter

MARGIN_START = date(2010, 3, 31)


@dataclass
class MarginDetail:
    trade_date: date
    symbol: str
    margin_buy: float | None = None
    margin_repay: float | None = None
    margin_bal: float | None = None
    short_sell: float | None = None
    short_repay: float | None = None
    short_bal: float | None = None
    source: str = "akshare"


def _to_symbol(code: str, exchange: str) -> str:
    return f"{code}.{exchange}"


# 交易所尚未发布当日数据时，akshare 对空表直接赋列名，会抛这些错；
# 它们等价于“当日无数据”，不是取数失败，不能触发重试。
_EMPTY_PAYLOAD_SIGNS = (
    "Length mismatch: Expected axis has 0 elements",
    "No objects to concatenate",
    "No columns to parse from file",
)


def _is_empty_payload(exc: Exception) -> bool:
    text = str(exc)
    return any(sign in text for sign in _EMPTY_PAYLOAD_SIGNS)


def fetch_margin_detail(
    trade_date: date,
    limiter: RateLimiter | None = None,
) -> list[MarginDetail]:
    """拉取指定日期两融明细（沪深合并）。

    两所都为空的交易日（通常是数据尚未发布）返回空列表，由调用方按“无数据”处理；
    只有一所为空、另一所有数据时抛错，避免把缺一半的结果当成完整数据入库。
    """
    if limiter is None:
        limiter = RateLimiter(0.5)

    records: list[MarginDetail] = []
    failures: list[str] = []
    empty_sources: list[str] = []
    dt_str = trade_date.strftime("%Y%m%d")

    def _fetch_sse():
        limiter.wait()
        return ak.stock_margin_detail_sse(date=dt_str)

    try:
        sse_df = _fetch_sse()
        if sse_df is None or sse_df.empty:
            empty_sources.append("上交所 SSE")
        for _, row in [] if sse_df is None else sse_df.iterrows():
            code = str(row.get("证券代码", "")).strip()
            if not code:
                continue
            records.append(
                MarginDetail(
                    trade_date=trade_date,
                    symbol=_to_symbol(code, "SH"),
                    margin_buy=_safe_float(row.get("融资买入额")),
                    margin_repay=_safe_float(row.get("融资偿还额")),
                    margin_bal=_safe_float(row.get("融资余额")),
                    short_sell=_safe_float(row.get("融券卖出量")),
                    short_repay=_safe_float(row.get("融券偿还量")),
                    short_bal=_safe_float(row.get("融券余额")),
                    source="akshare",
                )
            )
    except Exception as exc:
        if _is_empty_payload(exc):
            empty_sources.append("上交所 SSE")
        else:
            failures.append(f"上交所 SSE：{type(exc).__name__}: {exc}")

    def _fetch_szse():
        limiter.wait()
        return ak.stock_margin_detail_szse(date=dt_str)

    try:
        szse_df = _fetch_szse()
        if szse_df is None or szse_df.empty:
            empty_sources.append("深交所 SZSE")
        for _, row in [] if szse_df is None else szse_df.iterrows():
            code = str(row.get("证券代码", "")).strip()
            if not code:
                continue
            records.append(
                MarginDetail(
                    trade_date=trade_date,
                    symbol=_to_symbol(code, "SZ"),
                    margin_buy=_safe_float(row.get("融资买入额")),
                    margin_repay=_safe_float(row.get("融资偿还额")),
                    margin_bal=_safe_float(row.get("融资余额")),
                    short_sell=_safe_float(row.get("融券卖出量")),
                    short_repay=_safe_float(row.get("融券偿还量")),
                    short_bal=_safe_float(row.get("融券余额")),
                    source="akshare",
                )
            )
    except Exception as exc:
        if _is_empty_payload(exc):
            empty_sources.append("深交所 SZSE")
        else:
            failures.append(f"深交所 SZSE：{type(exc).__name__}: {exc}")

    if failures:
        raise RuntimeError("两融抓取失败（" + "；".join(failures) + "）")
    if empty_sources and records:
        raise RuntimeError(
            "两融抓取不完整（" + "、".join(empty_sources) + " 无数据，另一所已有数据）"
        )
    return records


def _safe_float(val) -> float | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def store_margin(conn: Connection, records: list[MarginDetail]) -> int:
    """两融明细入库（upsert）。"""
    if not records:
        return 0
    rows = [
        (
            r.trade_date,
            r.symbol,
            r.margin_buy,
            r.margin_repay,
            r.margin_bal,
            r.short_sell,
            r.short_repay,
            r.short_bal,
            r.source,
        )
        for r in records
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO margin_trading_detail
              (trade_date, symbol, margin_buy, margin_repay, margin_bal,
               short_sell, short_repay, short_bal, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol) DO UPDATE SET
              margin_buy = EXCLUDED.margin_buy,
              margin_repay = EXCLUDED.margin_repay,
              margin_bal = EXCLUDED.margin_bal,
              short_sell = EXCLUDED.short_sell,
              short_repay = EXCLUDED.short_repay,
              short_bal = EXCLUDED.short_bal,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def get_margin(
    conn: Connection,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """查询指定股票区间两融明细。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol, margin_buy, margin_repay, margin_bal,
                   short_sell, short_repay, short_bal, source
            FROM margin_trading_detail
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
                    "trade_date",
                    "symbol",
                    "margin_buy",
                    "margin_repay",
                    "margin_bal",
                    "short_sell",
                    "short_repay",
                    "short_bal",
                    "source",
                ]
            )
        )

    return pd.DataFrame(
        rows,
        columns=pd.Index(
            [
                "trade_date",
                "symbol",
                "margin_buy",
                "margin_repay",
                "margin_bal",
                "short_sell",
                "short_repay",
                "short_bal",
                "source",
            ]
        ),
    )
