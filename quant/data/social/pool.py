"""社区采集股票池：自选/复盘/热榜合并，按成交额兜底。

日线主存储在 `data/daily/` 的 Parquet（PG 里没有日线价格表，见 ADR-0002），
成交额排名用 DuckDB 扫 Parquet；读不到时降级到 `stock` 表，保证脚本不会因数据缺失而空跑。

两个入口：
- `resolve_symbol_pool`：自选/信号 + 成交额 Top N（CLI 与旧链路沿用）；
- `resolve_social_universe`：「复盘」页四个模板的相关个股 + 自选/信号 + 平台人气榜，
  默认不截断——社区采集要覆盖复盘关注的全部个股，而不是股票池前 60 只。
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any, LiteralString

from psycopg.connection import Connection

from quant.core.logger import logger

_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")

# 人气榜每个口径最多取多少名：榜单本身 100 名，这里保持全量。
_RANK_PER_BOARD = 100


def _symbols_of(rows: list[tuple[Any, ...]]) -> list[str]:
    return [str(row[0]) for row in rows if row[0]]


def _table_exists(conn: Connection, table: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (table,))
        row = cur.fetchone()
    return bool(row and row[0] is not None)


def _optional_symbols(conn: Connection, table: str, sql: LiteralString, params: tuple) -> list[str]:
    """可选表来源：表缺失（老库/测试 schema）时返回空，不让整个股票池失败。"""
    if not _table_exists(conn, table):
        return []
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return _symbols_of(cur.fetchall())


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
        return _symbols_of(cur.fetchall())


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
        return _symbols_of(cur.fetchall())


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


def _limit_pool_symbols(conn: Connection, trade_date: date) -> list[str]:
    """涨停复盘：当日涨停池 + 炸板池中的连板股（连板高度 >= 2）。

    首板个股每天数百只，全量采集既慢又无区分度；情绪复盘的五段位置
    仍由完整涨停池驱动，这里只决定「要采谁」。
    """
    return _optional_symbols(
        conn,
        "limit_pool",
        """
        SELECT DISTINCT symbol FROM limit_pool
        WHERE trade_date = %s AND COALESCE(consec_boards, 1) >= 2
        ORDER BY symbol
        """,
        (trade_date,),
    )


def _lhb_symbols(conn: Connection, trade_date: date) -> list[str]:
    """龙虎榜复盘：当日上榜个股。"""
    return _optional_symbols(
        conn,
        "top_traders",
        "SELECT DISTINCT symbol FROM top_traders WHERE trade_date = %s ORDER BY symbol",
        (trade_date,),
    )


def _volume_review_symbols(
    conn: Connection, trade_date: date, data_dir: Path | None, *, top: int
) -> list[str]:
    """爆量复盘：放量榜 + 换手异常榜。数据来自日线 Parquet，读不到就跳过。"""
    if data_dir is None:
        return []
    try:
        from quant.market_review import volume_review

        payload = volume_review(conn, trade_date, data_dir, top=max(1, int(top)))
    except Exception as exc:  # noqa: BLE001 - 爆量榜依赖 Parquet，失败只降级
        logger.warning("爆量复盘股票池不可用，跳过该来源：{}", exc)
        return []
    if payload.get("empty"):
        return []
    symbols: list[str] = []
    for key in ("burst", "turnover"):
        symbols.extend(str(row["symbol"]) for row in payload.get(key) or [] if row.get("symbol"))
    return symbols


def _hot_rank_symbols(
    conn: Connection, trade_date: date, platforms: list[str], *, per_board: int
) -> list[str]:
    """热门个股：各平台人气榜最新一期（不晚于 trade_date）的前 N 名。"""
    if not platforms or not _table_exists(conn, "social_stock_rank"):
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.symbol
            FROM social_stock_rank r
            WHERE r.platform = ANY(%s)
              AND r.rank <= %s
              AND r.rank_date = (
                SELECT max(r2.rank_date) FROM social_stock_rank r2
                WHERE r2.platform = r.platform
                  AND r2.board = r.board
                  AND r2.rank_date <= %s
              )
            ORDER BY r.platform, r.board, r.rank
            """,
            (list(platforms), max(1, int(per_board)), trade_date),
        )
        return _symbols_of(cur.fetchall())


def collect_social_candidates(
    conn: Connection,
    trade_date: date,
    *,
    data_dir: Path | None = None,
    rank_platforms: list[str] | None = None,
    volume_top: int = 30,
) -> dict[str, list[str]]:
    """当日命中选股规则的个股，按来源分组（保持来源内顺序，未去重）。"""
    raw = {
        "watchlist": _priority_symbols(conn, trade_date),
        "limit_pool": _limit_pool_symbols(conn, trade_date),
        "lhb": _lhb_symbols(conn, trade_date),
        "volume": _volume_review_symbols(conn, trade_date, data_dir, top=volume_top),
        "hot_rank": _hot_rank_symbols(
            conn, trade_date, list(rank_platforms or []), per_board=_RANK_PER_BOARD
        ),
    }
    return {
        source: [symbol for symbol in symbols if _SYMBOL_RE.match(symbol)]
        for source, symbols in raw.items()
    }


def resolve_social_universe(
    conn: Connection,
    trade_date: date,
    *,
    data_dir: Path | None = None,
    rank_platforms: list[str] | None = None,
    volume_top: int = 30,
    limit: int | None = None,
) -> list[str]:
    """当日候选去重后的扁平列表（不含历史保留）。

    `limit` 为空或 <=0 表示不限量（默认）；传入正整数时按
    「自选 → 涨停/炸板 → 龙虎榜 → 爆量 → 热榜」的顺序截断。
    """
    cap = None if not limit or int(limit) <= 0 else int(limit)
    ordered: list[str] = []
    seen: set[str] = set()
    counts: dict[str, int] = {}
    candidates = collect_social_candidates(
        conn, trade_date, data_dir=data_dir, rank_platforms=rank_platforms, volume_top=volume_top
    )
    for source, symbols in candidates.items():
        added = 0
        for symbol in symbols:
            if not _SYMBOL_RE.match(symbol):
                continue
            if symbol in seen:
                continue
            if cap is not None and len(ordered) >= cap:
                break
            seen.add(symbol)
            ordered.append(symbol)
            added += 1
        counts[source] = added
    logger.info("社区采集当日候选 {} 只，来源 {}", len(ordered), counts)
    return ordered


__all__ = [
    "collect_social_candidates",
    "resolve_social_universe",
    "resolve_symbol_pool",
]
