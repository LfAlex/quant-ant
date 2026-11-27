"""社区采集股票池（票 67）：自选/信号池优先，按成交额补足。

日线主存储在 `data/daily/` 的 Parquet（PG 里没有日线价格表，见 ADR-0002），
成交额排名用 DuckDB 扫 Parquet；读不到时降级到 `stock` 表，保证脚本不会因数据缺失而空跑。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from psycopg.connection import Connection

from quant.core.logger import logger


def _priority_symbols(conn: Connection, trade_date: date) -> list[str]:
    """自选股 + 当日日终选股榜单，去重后按代码排序（顺序稳定，便于复现）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol FROM watchlist_item
            UNION
            SELECT symbol FROM strategy_signal WHERE trade_date = %s
            ORDER BY symbol
            """,
            (trade_date,),
        )
        return [str(row[0]) for row in cur.fetchall()]


def _amount_top(data_dir: Path | None, trade_date: date, limit: int) -> list[str]:
    """取「不晚于 trade_date 的最近交易日」成交额 Top N；失败返回空列表。"""
    if data_dir is None or limit <= 0:
        return []
    pattern = str(data_dir / "daily" / "year=*" / "symbol=*.parquet")
    if not list(data_dir.glob("daily/year=*/symbol=*.parquet")):
        return []
    try:
        import duckdb

        con = duckdb.connect()
        try:
            source = (
                f"read_parquet('{pattern}', hive_partitioning=true, "
                "union_by_name=true, filename=true)"
            )
            sql = f"""
                WITH latest AS (
                  SELECT max(date) AS d FROM {source} WHERE date <= DATE '{trade_date.isoformat()}'
                )
                SELECT regexp_extract(filename, 'symbol=([^/]+)\\.parquet', 1) AS symbol
                FROM {source}
                WHERE date = (SELECT d FROM latest)
                ORDER BY amount DESC NULLS LAST
                LIMIT {int(limit)}
            """
            return [str(row[0]) for row in con.execute(sql).fetchall() if row[0]]
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - 读不到 Parquet 只是降级，不是故障
        logger.warning("成交额排名不可用，跳过该来源：{}", exc)
        return []


def _fallback_symbols(conn: Connection, limit: int) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol LIMIT %s", (max(1, int(limit)),))
        return [str(row[0]) for row in cur.fetchall()]


def resolve_symbol_pool(
    conn: Connection,
    trade_date: date,
    *,
    limit: int = 60,
    data_dir: Path | None = None,
) -> list[str]:
    """优先级：自选/信号池 → 成交额 Top N 补足 → stock 表兜底。总量不超过 limit。"""
    cap = max(1, int(limit))
    ordered: list[str] = []
    seen: set[str] = set()

    def add(symbols: list[str]) -> None:
        for symbol in symbols:
            if symbol and symbol not in seen and len(ordered) < cap:
                seen.add(symbol)
                ordered.append(symbol)

    add(_priority_symbols(conn, trade_date))
    if len(ordered) < cap:
        add(_amount_top(data_dir, trade_date, cap - len(ordered)))
    if not ordered:
        add(_fallback_symbols(conn, cap))
    return ordered


__all__ = ["resolve_symbol_pool"]
