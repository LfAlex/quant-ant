"""新闻/公告落库与读取（票 62）。

- `store_items`：跨源按 `dedupe_hash` 唯一，重复只留先写入的 provider。
- `load_news`：PIT 过滤在 SQL 层完成（`published_at <= until`）。
- `record_attempt`：同一天同 (scope, symbol, provider, until) 重跑覆盖同一行，历史不膨胀。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any, LiteralString

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.jsonutil import jsonable
from quant.data.news.base import NewsAttempt, NewsItem, normalize_url


def store_items(conn: Connection, items: Sequence[NewsItem]) -> int:
    """按去重哈希写入；已存在的不覆盖（provider 记首个来源）。返回实际插入行数。"""
    if not items:
        return 0
    seen: dict[str, NewsItem] = {}
    for item in items:
        seen.setdefault(item.dedupe_hash, item)
    rows = [
        (
            item.symbol,
            item.kind,
            item.provider,
            item.source,
            item.title,
            item.summary,
            normalize_url(item.url),
            item.published_at,
            item.dedupe_hash,
            Jsonb(dict(item.raw)),
        )
        for item in seen.values()
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO news_item
              (symbol, kind, provider, source, title, summary, url,
               published_at, dedupe_hash, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dedupe_hash) DO NOTHING
            """,
            rows,
        )
        inserted = cur.rowcount
    return int(inserted) if inserted is not None and inserted > 0 else 0


def load_news(
    conn: Connection,
    *,
    symbol: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """按 PIT 读取：只返回 `published_at <= until` 的行。

    给 `symbol` 时同时带上市场级新闻（`symbol IS NULL`），因为个股卡也需要大盘消息。
    """
    clauses: list[LiteralString] = ["1=1"]
    params: list[Any] = []
    if symbol:
        clauses.append("(symbol = %s OR symbol IS NULL)")
        params.append(symbol)
    if since is not None:
        clauses.append("published_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("published_at <= %s")
        params.append(until)
    if kind:
        clauses.append("kind = %s")
        params.append(kind)
    params.append(max(1, int(limit)))
    sql = f"""
        SELECT news_id, symbol, kind, provider, source, title, summary, url,
               published_at, fetched_at, dedupe_hash
        FROM news_item
        WHERE {" AND ".join(clauses)}
        ORDER BY published_at DESC, news_id DESC
        LIMIT %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return [
        jsonable(
            {
                "news_id": int(row[0]),
                "symbol": row[1],
                "kind": str(row[2]),
                "provider": str(row[3]),
                "source": row[4],
                "title": str(row[5]),
                "summary": row[6],
                "url": row[7],
                "published_at": row[8],
                "fetched_at": row[9],
                "dedupe_hash": str(row[10]),
            }
        )
        for row in rows
    ]


def load_news_by_symbols(
    conn: Connection,
    symbols: Sequence[str],
    *,
    since: datetime | None,
    until: datetime | None,
    per_symbol: int = 5,
) -> dict[str | None, list[dict[str, Any]]]:
    """批量读取（供仪表盘）：每个标的最多 `per_symbol` 条，市场级新闻单独挂在 `None` 下。

    一次查询用窗口函数截断，避免 173 张卡各查一次；PIT 条件与 `load_news` 相同。
    """
    if not symbols:
        return {}
    clauses: list[LiteralString] = ["(symbol = ANY(%s) OR symbol IS NULL)"]
    params: list[Any] = [list(dict.fromkeys(symbols))]
    if since is not None:
        clauses.append("published_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("published_at <= %s")
        params.append(until)
    params.append(max(1, int(per_symbol)))
    sql = f"""
        SELECT symbol, news_id, kind, provider, source, title, summary, url,
               published_at, fetched_at, dedupe_hash
        FROM (
          SELECT *, row_number() OVER (
            PARTITION BY symbol ORDER BY published_at DESC, news_id DESC
          ) AS rn
          FROM news_item
          WHERE {" AND ".join(clauses)}
        ) ranked
        WHERE rn <= %s
        ORDER BY published_at DESC, news_id DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    grouped: dict[str | None, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row[0], []).append(
            jsonable(
                {
                    "news_id": int(row[1]),
                    "symbol": row[0],
                    "kind": str(row[2]),
                    "provider": str(row[3]),
                    "source": row[4],
                    "title": str(row[5]),
                    "summary": row[6],
                    "url": row[7],
                    "published_at": row[8],
                    "fetched_at": row[9],
                    "dedupe_hash": str(row[10]),
                }
            )
        )
    return grouped


def record_attempt(conn: Connection, attempt: NewsAttempt) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO news_fetch_attempt
              (scope, symbol, provider, status, item_rows, since_ts, until_ts,
               duration_ms, error, batch, code_version, attempted_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (scope, coalesce(symbol, ''), provider, until_ts) DO UPDATE SET
              status = EXCLUDED.status,
              item_rows = EXCLUDED.item_rows,
              since_ts = EXCLUDED.since_ts,
              duration_ms = EXCLUDED.duration_ms,
              error = EXCLUDED.error,
              batch = EXCLUDED.batch,
              code_version = EXCLUDED.code_version,
              attempted_at = now()
            """,
            (
                attempt.scope,
                attempt.symbol,
                attempt.provider,
                attempt.status,
                int(attempt.item_rows),
                attempt.since_ts,
                attempt.until_ts,
                attempt.duration_ms,
                attempt.error,
                attempt.batch,
                attempt.code_version,
            ),
        )
    return 1


def day_window(trade_date: date) -> tuple[datetime, datetime]:
    """抓取窗口：交易日 00:00 → 次日 00:00（Asia/Shanghai），用于 until_ts。"""
    from quant.data.news.base import SHANGHAI

    start = datetime.combine(trade_date, time.min, tzinfo=SHANGHAI)
    return start, start + timedelta(days=1)


def load_attempts(
    conn: Connection,
    *,
    trade_date: date | None = None,
    scope: str | None = None,
    symbol: str | None = None,
    providers: Sequence[str] | None = None,
    latest_only: bool = False,
) -> list[dict[str, Any]]:
    """读台账。`trade_date` 按 `until_ts` 的上海日期圈定。

    `until_ts` 是窗口右开边界（次日 00:00），所以用 `(start, end]` 而不是 `[start, end)`；
    用后者的直接后果是当日所有尝试都查不到，`--resume` 与门禁会天天报「没抓过」。
    """
    clauses: list[LiteralString] = ["1=1"]
    params: list[Any] = []
    if trade_date is not None:
        start, end = day_window(trade_date)
        clauses.append("until_ts > %s AND until_ts <= %s")
        params.extend([start, end])
    if scope:
        clauses.append("scope = %s")
        params.append(scope)
    if symbol:
        clauses.append("symbol = %s")
        params.append(symbol)
    if providers:
        clauses.append("provider = ANY(%s)")
        params.append(list(providers))
    sql = f"""
        SELECT scope, symbol, provider, status, item_rows, since_ts, until_ts,
               duration_ms, error, batch, code_version, attempted_at
        FROM news_fetch_attempt
        WHERE {" AND ".join(clauses)}
        ORDER BY provider, scope, coalesce(symbol, ''), attempted_at DESC, id DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    items = [
        jsonable(
            {
                "scope": str(row[0]),
                "symbol": row[1],
                "provider": str(row[2]),
                "status": str(row[3]),
                "item_rows": int(row[4]),
                "since_ts": row[5],
                "until_ts": row[6],
                "duration_ms": row[7],
                "error": row[8],
                "batch": row[9],
                "code_version": row[10],
                "attempted_at": row[11],
            }
        )
        for row in rows
    ]
    if latest_only:
        latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in items:
            key = (item["provider"], item["scope"], item["symbol"] or "")
            latest.setdefault(key, item)
        return list(latest.values())
    return items
