"""入选原因标签：在因子贡献之上补充市场情境标签（涨停/连板/龙虎榜/炸板/情绪）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import Any, cast

import pandas as pd
from psycopg.connection import Connection

from quant.strategy.engine import Signal

TAG_LIMIT_UP = "涨停"
TAG_LIMIT_BREAK = "炸板"
TAG_CONSECUTIVE = "连板"
TAG_LHB = "龙虎榜"
TAG_SENTIMENT = "情绪"


def market_context(
    conn: Connection,
    trade_date: date,
    symbols: list[str],
) -> dict[str, list[str]]:
    """查询当日涨停池/龙虎榜，返回 symbol → 情境标签。"""
    if not symbols:
        return {}
    tags: dict[str, list[str]] = {}

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, pool_type, consec_boards
            FROM limit_pool
            WHERE trade_date = %s AND symbol = ANY(%s)
            """,
            (trade_date, list(symbols)),
        )
        for row in cur.fetchall():
            symbol = str(row[0])
            pool_type = str(row[1] or "")
            boards = int(row[2] or 1)
            bucket = tags.setdefault(symbol, [])
            if pool_type == "zt":
                _append(bucket, TAG_LIMIT_UP)
                if boards >= 2:
                    _append(bucket, TAG_CONSECUTIVE)
                    _append(bucket, TAG_SENTIMENT)
            elif pool_type == "zb":
                _append(bucket, TAG_LIMIT_BREAK)

        cur.execute(
            """
            SELECT DISTINCT symbol
            FROM top_traders
            WHERE trade_date = %s AND symbol = ANY(%s)
            """,
            (trade_date, list(symbols)),
        )
        for row in cur.fetchall():
            _append(tags.setdefault(str(row[0]), []), TAG_LHB)

    return tags


def market_summary(conn: Connection, trade_date: date) -> dict[str, int]:
    """当日市场情绪摘要（涨停/炸板数量）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT pool_type, count(*)
            FROM limit_pool
            WHERE trade_date = %s
            GROUP BY pool_type
            """,
            (trade_date,),
        )
        counts = {str(row[0]): int(row[1]) for row in cur.fetchall()}
    return {"limit_up": counts.get("zt", 0), "limit_break": counts.get("zb", 0)}


def augment_reason_codes(
    conn: Connection,
    trade_date: date,
    signals: list[Signal],
) -> list[Signal]:
    """给榜单补充市场情境标签；同标签去重，因子标签保持在前。"""
    if not signals:
        return []
    context = market_context(conn, trade_date, [signal.symbol for signal in signals])
    if not context:
        return signals
    enriched: list[Signal] = []
    for signal in signals:
        extra = context.get(signal.symbol, [])
        codes = list(signal.reason_codes)
        for code in extra:
            _append(codes, code)
        enriched.append(
            replace(signal, reason_codes=codes) if codes != signal.reason_codes else signal
        )
    return enriched


def _append(bucket: list[str], value: str) -> None:
    if value not in bucket:
        bucket.append(value)


def tags_frame(tags: dict[str, list[str]]) -> pd.DataFrame:
    """调试/测试辅助：标签字典 → DataFrame。"""
    rows = [
        {"symbol": symbol, "tags": cast(Any, list(values))}
        for symbol, values in sorted(tags.items())
    ]
    return pd.DataFrame(rows, columns=pd.Index(["symbol", "tags"]))
