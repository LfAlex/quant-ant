"""社区采集股票宇宙的保留期管理。

每天按选股规则算出「当日候选」，写入 `social_universe` 并刷新 `last_selected`；
连续超过 `keep_days` 个交易日没有被任何规则选中的个股从宇宙中移除。
这样既覆盖复盘/自选/热榜关注的全部个股，又不会让股票数量无限累积。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.db import require_row
from quant.core.logger import logger

_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
DEFAULT_KEEP_DAYS = 10


def _retention_cutoff(conn: Connection, trade_date: date, keep_days: int) -> date:
    """保留期下界：`keep_days` 个交易日之前。

    按交易日历计算；日历缺失或无更早数据时退回自然日近似。
    """
    keep = max(1, int(keep_days))
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('trade_calendar')")
        if require_row(cur.fetchone())[0] is not None:
            cur.execute(
                """
                SELECT cal_date FROM trade_calendar
                WHERE is_open = true AND cal_date < %s
                ORDER BY cal_date DESC
                LIMIT 1 OFFSET %s
                """,
                (trade_date, keep),
            )
            row = cur.fetchone()
            if row and row[0] is not None:
                return row[0]
    return trade_date - timedelta(days=keep + 1)


def sync_social_universe(
    conn: Connection,
    trade_date: date,
    candidates: Mapping[str, Sequence[str]],
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """刷新宇宙成员并返回本轮要采集的代码列表。

    返回值 `symbols` = 当日候选（保持来源顺序）+ 保留期内未被选中但仍在宇宙中的个股；
    额外统计 `selected / retained / removed / cutoff` 供任务 payload 展示。
    """
    ordered: list[str] = []
    seen: set[str] = set()
    sources: dict[str, list[str]] = {}
    for source, symbols in candidates.items():
        for raw in symbols:
            symbol = str(raw)
            if not _SYMBOL_RE.match(symbol):
                continue
            bucket = sources.setdefault(symbol, [])
            if source not in bucket:
                bucket.append(source)
            if symbol not in seen:
                seen.add(symbol)
                ordered.append(symbol)

    if dry_run:
        return {
            "symbols": ordered,
            "selected": len(ordered),
            "retained": 0,
            "removed": 0,
            "keep_days": keep_days,
            "cutoff": None,
        }

    cutoff = _retention_cutoff(conn, trade_date, keep_days)
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_universe (symbol, first_selected, last_selected, sources)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (symbol) DO UPDATE SET
              last_selected = EXCLUDED.last_selected,
              sources = EXCLUDED.sources,
              updated_at = now()
            """,
            [(symbol, trade_date, trade_date, Jsonb(sources[symbol])) for symbol in ordered],
        )
        cur.execute("DELETE FROM social_universe WHERE last_selected < %s", (cutoff,))
        removed = cur.rowcount
        cur.execute(
            """
            SELECT symbol FROM social_universe
            WHERE last_selected >= %s AND NOT (symbol = ANY(%s))
            ORDER BY last_selected DESC, symbol
            """,
            (cutoff, ordered),
        )
        retained = [str(row[0]) for row in cur.fetchall()]

    logger.info(
        "社区宇宙：候选 {} 只、保留 {} 只、移除 {} 只（保留期 {} 个交易日，下界 {}）",
        len(ordered),
        len(retained),
        removed,
        keep_days,
        cutoff,
    )
    return {
        "symbols": ordered + retained,
        "selected": len(ordered),
        "retained": len(retained),
        "removed": removed,
        "keep_days": keep_days,
        "cutoff": cutoff.isoformat(),
    }


__all__ = ["DEFAULT_KEEP_DAYS", "sync_social_universe"]
