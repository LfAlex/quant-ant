"""舆情信号化（P1-6）：个股日度讨论热度、环比、历史 z 与异动标记。

热度 = Σ 帖权重 × log1p(1 + 阅读 + 3×回复)，帖权重 = 1 + 作者评分（0~1）。
作者评分缺失按 0 计：陌生号仍有基础热度，但牛人帖放大更明显。
异动 = 帖数达阈值，且（自身历史 z ≥ 2 或环比涨幅 ≥ 150%）。
历史不足 5 天不给 z（`None`），避免新库第二天就满屏「异动」。
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date
from typing import Any

from psycopg import sql
from psycopg.connection import Connection

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.data.social.store import day_window

DEFAULT_LOOKBACK_DAYS = 20
DEFAULT_MIN_POSTS = 5
DEFAULT_MIN_HEAT_CHANGE = 1.5
SURGE_Z = 2.0
MIN_Z_SAMPLES = 5


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))


def compute_stock_signals(
    conn: Connection,
    *,
    trade_date: date,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    min_posts: int = DEFAULT_MIN_POSTS,
    min_heat_change: float = DEFAULT_MIN_HEAT_CHANGE,
) -> dict[str, Any]:
    """聚合当日个股舆情并 upsert 到 social_stock_daily；返回汇总而非全量行。"""
    start, end = day_window(trade_date)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT platform, author_id, symbol,
                   coalesce(view_count, 0), coalesce(reply_count, 0)
            FROM social_post
            WHERE symbol IS NOT NULL AND published_at >= %s AND published_at < %s
            """,
            (start, end),
        )
        posts = cur.fetchall()
        cur.execute(
            """
            SELECT DISTINCT ON (platform, author_id) platform, author_id, score
            FROM social_author_score
            WHERE score_date <= %s
            ORDER BY platform, author_id, score_date DESC
            """,
            (trade_date,),
        )
        scores = {
            (str(platform), str(author_id)): max(0.0, float(score))
            for platform, author_id, score in cur.fetchall()
        }

    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"posts": 0, "authors": set(), "views": 0, "replies": 0, "heat": 0.0}
    )
    for platform, author_id, symbol, views, replies in posts:
        bucket = buckets[str(symbol)]
        views = int(views or 0)
        replies = int(replies or 0)
        score = scores.get((str(platform), str(author_id)), 0.0)
        bucket["posts"] += 1
        bucket["authors"].add((str(platform), str(author_id)))
        bucket["views"] += views
        bucket["replies"] += replies
        bucket["heat"] += (1.0 + score) * math.log1p(1 + views + 3 * replies)

    if not buckets:
        return jsonable({"trade_date": trade_date, "symbols": 0, "surges": [], "rows": 0})

    symbols = sorted(buckets)
    history = _history(conn, symbols, trade_date, lookback_days)
    names = _names(conn, symbols)
    ranked = sorted(buckets.items(), key=lambda item: (-item[1]["heat"], item[0]))
    total = len(ranked)

    rows: list[dict[str, Any]] = []
    for rank, (symbol, bucket) in enumerate(ranked, start=1):
        heat = float(bucket["heat"])
        past = history.get(symbol, [])
        prev_heat = past[0] if past else None
        heat_change = (heat / prev_heat - 1.0) if prev_heat and prev_heat > 0 else None
        sample = past[:lookback_days]
        heat_z = None
        if len(sample) >= MIN_Z_SAMPLES:
            mean = sum(sample) / len(sample)
            stdev = _std(sample)
            if stdev > 0:
                heat_z = (heat - mean) / stdev
        pct_rank = 1.0 - (rank - 1) / total if total > 1 else 1.0
        author_weight = sum(scores.get(author, 0.0) for author in bucket["authors"])
        surge = int(bucket["posts"]) >= min_posts and (
            (heat_z is not None and heat_z >= SURGE_Z)
            or (heat_change is not None and heat_change >= min_heat_change)
        )
        rows.append(
            {
                "trade_date": trade_date,
                "symbol": symbol,
                "name": names.get(symbol),
                "posts": int(bucket["posts"]),
                "authors": len(bucket["authors"]),
                "views": int(bucket["views"]),
                "replies": int(bucket["replies"]),
                "author_weight": round(author_weight, 4),
                "heat": round(heat, 4),
                "heat_change": round(heat_change, 4) if heat_change is not None else None,
                "heat_z": round(heat_z, 4) if heat_z is not None else None,
                "pct_rank": round(pct_rank, 4),
                "surge": bool(surge),
            }
        )

    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_stock_daily
              (trade_date, symbol, name, posts, authors, views, replies,
               author_weight, heat, heat_change, heat_z, pct_rank, surge)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol) DO UPDATE SET
              name = EXCLUDED.name,
              posts = EXCLUDED.posts,
              authors = EXCLUDED.authors,
              views = EXCLUDED.views,
              replies = EXCLUDED.replies,
              author_weight = EXCLUDED.author_weight,
              heat = EXCLUDED.heat,
              heat_change = EXCLUDED.heat_change,
              heat_z = EXCLUDED.heat_z,
              pct_rank = EXCLUDED.pct_rank,
              surge = EXCLUDED.surge,
              updated_at = now()
            """,
            [
                (
                    row["trade_date"],
                    row["symbol"],
                    row["name"],
                    row["posts"],
                    row["authors"],
                    row["views"],
                    row["replies"],
                    row["author_weight"],
                    row["heat"],
                    row["heat_change"],
                    row["heat_z"],
                    row["pct_rank"],
                    row["surge"],
                )
                for row in rows
            ],
        )
    surges = [row["symbol"] for row in rows if row["surge"]][:10]
    return jsonable(
        {
            "trade_date": trade_date,
            "symbols": len(rows),
            "surges": surges,
            "rows": len(rows),
        }
    )


def _history(
    conn: Connection, symbols: list[str], trade_date: date, lookback_days: int
) -> dict[str, list[float]]:
    """每只股票按日期倒序的近期热度（不含当日），用于环比与 z。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, heat FROM social_stock_daily
            WHERE symbol = ANY(%s) AND trade_date < %s
            ORDER BY symbol, trade_date DESC
            """,
            (symbols, trade_date),
        )
        rows = cur.fetchall()
    result: dict[str, list[float]] = defaultdict(list)
    for symbol, heat in rows:
        values = result[str(symbol)]
        if len(values) < lookback_days:
            values.append(float(heat))
    return result


def _names(conn: Connection, symbols: list[str]) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('stock')")
        row = cur.fetchone()
        if row is None or row[0] is None:
            return {}
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (symbols,))
        return {str(symbol): str(name) for symbol, name in cur.fetchall()}


def load_stock_signals(
    conn: Connection,
    *,
    day: date | None = None,
    limit: int = 50,
    only_surge: bool = False,
) -> dict[str, Any]:
    """某日（默认最新）个股舆情热度榜。"""
    with conn.cursor() as cur:
        if day is None:
            cur.execute("SELECT max(trade_date) FROM social_stock_daily")
            day = require_row(cur.fetchone())[0]
        if day is None:
            return {"date": None, "items": [], "count": 0}
        clauses = [sql.SQL("trade_date = %s")]
        params: list[Any] = [day]
        if only_surge:
            clauses.append(sql.SQL("surge"))
        params.append(max(1, int(limit)))
        cur.execute(
            sql.SQL(
                """
                SELECT trade_date, symbol, name, posts, authors, views, replies,
                       author_weight, heat, heat_change, heat_z, pct_rank, surge
                FROM social_stock_daily
                WHERE {where}
                ORDER BY heat DESC, symbol
                LIMIT %s
                """
            ).format(where=sql.SQL(" AND ").join(clauses)),
            params,
        )
        rows = cur.fetchall()
    keys = (
        "trade_date",
        "symbol",
        "name",
        "posts",
        "authors",
        "views",
        "replies",
        "author_weight",
        "heat",
        "heat_change",
        "heat_z",
        "pct_rank",
        "surge",
    )
    items = [jsonable(dict(zip(keys, row, strict=True))) for row in rows]
    return {"date": day, "items": items, "count": len(items)}


def load_symbol_signal_history(conn: Connection, symbol: str, *, days: int = 30) -> dict[str, Any]:
    """个股热度序列（升序），给个股页画趋势与展示最新信号。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, posts, authors, views, replies, heat,
                   heat_change, heat_z, pct_rank, surge
            FROM social_stock_daily
            WHERE symbol = %s
            ORDER BY trade_date DESC
            LIMIT %s
            """,
            (symbol, max(1, int(days))),
        )
        rows = cur.fetchall()
    keys = (
        "trade_date",
        "posts",
        "authors",
        "views",
        "replies",
        "heat",
        "heat_change",
        "heat_z",
        "pct_rank",
        "surge",
    )
    items = [jsonable(dict(zip(keys, row, strict=True))) for row in rows]
    items.reverse()
    return {"symbol": symbol, "items": items, "latest": items[-1] if items else None}


__all__ = [
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_MIN_HEAT_CHANGE",
    "DEFAULT_MIN_POSTS",
    "compute_stock_signals",
    "load_stock_signals",
    "load_symbol_signal_history",
]
