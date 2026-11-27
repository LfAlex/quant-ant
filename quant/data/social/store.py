"""社区舆情落库与读取（票 67）。

- `store_posts`：按 `(platform, post_id)` 幂等；顺带 upsert 作者，未知粉丝数不覆盖已有值。
- `load_posts`：PIT 过滤在 SQL 层完成（`published_at <= until`）。
- `record_attempt`：同一天同 (platform, target_kind, target_id) 重跑覆盖同一行。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from psycopg import sql
from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.core.jsonutil import jsonable
from quant.data.social.base import (
    SHANGHAI,
    AuthorMeta,
    AuthorStat,
    SocialAttempt,
    SocialPost,
    sanitize_value,
)


def day_window(biz_date: date) -> tuple[datetime, datetime]:
    """采集窗口：当日 00:00 → 次日 00:00（Asia/Shanghai）。"""
    start = datetime.combine(biz_date, time.min, tzinfo=SHANGHAI)
    return start, start + timedelta(days=1)


def store_posts(conn: Connection, posts: Sequence[SocialPost]) -> int:
    """写入帖子并 upsert 作者；返回实际插入的帖子行数。"""
    if not posts:
        return 0
    seen: dict[tuple[str, str], SocialPost] = {}
    for post in posts:
        seen.setdefault((post.platform, post.post_id), post)
    rows = [
        (
            post.platform,
            post.post_id,
            post.author_id,
            post.symbol,
            post.title,
            post.body,
            post.url,
            post.published_at,
            post.view_count,
            post.reply_count,
            post.useful_count,
            post.is_pinned,
            post.content_hash,
            Jsonb(jsonable(sanitize_value(dict(post.raw)))),
        )
        for post in seen.values()
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_post
              (platform, post_id, author_id, symbol, title, body, url,
               published_at, view_count, reply_count, useful_count,
               is_pinned, content_hash, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, post_id) DO NOTHING
            """,
            rows,
        )
        inserted = cur.rowcount
    _upsert_authors(conn, list(seen.values()))
    return int(inserted) if inserted is not None and inserted > 0 else 0


def _upsert_authors(conn: Connection, posts: Sequence[SocialPost]) -> None:
    """只刷新名字与最近出现时间；`author_fans=None` 时保留已有粉丝数。"""
    if not posts:
        return
    unique: dict[tuple[str, str], SocialPost] = {}
    for post in posts:
        unique.setdefault((post.platform, post.author_id), post)
    rows = []
    for (platform, author_id), post in unique.items():
        profile = (
            f"https://www.tgb.cn/blog/{author_id}"
            if platform == "taoguba"
            else f"https://t.10jqka.com.cn/{author_id}/"
        )
        rows.append(
            (
                platform,
                author_id,
                post.author_name,
                profile,
                post.author_fans,
                post.published_at,
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author
              (platform, author_id, name, profile_url, latest_fans, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id) DO UPDATE SET
              name = EXCLUDED.name,
              last_seen_at = GREATEST(social_author.last_seen_at, EXCLUDED.last_seen_at),
              latest_fans = COALESCE(EXCLUDED.latest_fans, social_author.latest_fans)
            """,
            rows,
        )


def load_posts(
    conn: Connection,
    *,
    symbol: str | None = None,
    platform: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    author_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """按 PIT 读取：只返回 `published_at <= until` 的行。"""
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if symbol:
        clauses.append(sql.SQL("symbol = %s"))
        params.append(symbol)
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if author_id:
        clauses.append(sql.SQL("author_id = %s"))
        params.append(author_id)
    if since is not None:
        clauses.append(sql.SQL("published_at >= %s"))
        params.append(since)
    if until is not None:
        clauses.append(sql.SQL("published_at <= %s"))
        params.append(until)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, post_id, author_id, symbol, title, body, url,
               published_at, crawled_at, view_count, reply_count, useful_count,
               is_pinned, content_hash
        FROM social_post
        WHERE {where}
        ORDER BY published_at DESC, id DESC
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "post_id",
        "author_id",
        "symbol",
        "title",
        "body",
        "url",
        "published_at",
        "crawled_at",
        "view_count",
        "reply_count",
        "useful_count",
        "is_pinned",
        "content_hash",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def load_authors(
    conn: Connection,
    *,
    platform: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """作者列表；`latest_fans IS NULL` 一律排最后（NULLS LAST）。"""
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, author_id, name, profile_url, auth_level,
               latest_fans, latest_posts, fans_source, first_seen_at, last_seen_at
        FROM social_author
        WHERE {where}
        ORDER BY latest_fans DESC NULLS LAST, last_seen_at DESC
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "name",
        "profile_url",
        "auth_level",
        "latest_fans",
        "latest_posts",
        "fans_source",
        "first_seen_at",
        "last_seen_at",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def upsert_author_stat(conn: Connection, stats: Sequence[AuthorStat]) -> int:
    """周频粉丝快照；同 (platform, author_id, stat_date) 重跑覆盖。"""
    if not stats:
        return 0
    rows = [
        (
            stat.platform,
            stat.author_id,
            stat.stat_date,
            stat.fans,
            stat.posts,
            stat.source,
        )
        for stat in stats
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author_stat
              (platform, author_id, stat_date, fans, posts, source)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id, stat_date) DO UPDATE SET
              fans = EXCLUDED.fans,
              posts = EXCLUDED.posts,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def upsert_author_meta(conn: Connection, metas: Sequence[AuthorMeta]) -> int:
    """刷新维表最新值；`fans=None` / `posts=None` 用 COALESCE 保留已有值。"""
    if not metas:
        return 0
    rows = [
        (
            meta.platform,
            meta.author_id,
            meta.name,
            meta.profile_url or f"https://www.tgb.cn/blog/{meta.author_id}",
            meta.fans,
            meta.posts,
            meta.source if meta.fans is not None else None,
        )
        for meta in metas
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author
              (platform, author_id, name, profile_url,
               latest_fans, latest_posts, fans_source)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id) DO UPDATE SET
              name = EXCLUDED.name,
              latest_fans = COALESCE(EXCLUDED.latest_fans, social_author.latest_fans),
              latest_posts = COALESCE(EXCLUDED.latest_posts, social_author.latest_posts),
              fans_source = COALESCE(EXCLUDED.fans_source, social_author.fans_source)
            """,
            rows,
        )
    return len(rows)


def load_author_stats(
    conn: Connection,
    stat_date: date,
    *,
    platform: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[sql.SQL] = [sql.SQL("stat_date = %s")]
    params: list[Any] = [stat_date]
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    query = sql.SQL("""
        SELECT platform, author_id, stat_date, fans, posts, source
        FROM social_author_stat
        WHERE {where}
        ORDER BY author_id
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = ("platform", "author_id", "stat_date", "fans", "posts", "source")
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def load_author_board(
    conn: Connection,
    *,
    platform: str | None = None,
    min_score: float | None = None,
    limit: int = 50,
    score_date: date | None = None,
) -> list[dict[str, Any]]:
    """票 71：博主榜。分数取最新的 `score_date`，无评分作者排末尾但不丢弃。"""
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if platform:
        clauses.append(sql.SQL("a.platform = %s"))
        params.append(platform)
    if min_score is not None:
        clauses.append(sql.SQL("s.score >= %s"))
        params.append(float(min_score))
    if score_date is not None:
        clauses.append(sql.SQL("s.score_date = %s"))
        params.append(score_date)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT a.platform, a.author_id, a.name, a.latest_fans, a.fans_source,
               s.score, s.rank, s.tier, s.breadth_score, s.score_date
        FROM social_author a
        LEFT JOIN social_author_score s
          ON s.platform = a.platform AND s.author_id = a.author_id
         AND s.score_date = (SELECT max(score_date) FROM social_author_score)
        WHERE {where}
        ORDER BY s.score DESC NULLS LAST, a.latest_fans DESC NULLS LAST, a.author_id
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "name",
        "latest_fans",
        "fans_source",
        "score",
        "rank",
        "tier",
        "breadth_score",
        "score_date",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def load_social_heat(
    conn: Connection,
    symbol: str,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    """票 71：个股讨论热度日序列。PIT 同样用 `published_at <= until`。"""
    clauses: list[sql.SQL] = [sql.SQL("symbol = %s")]
    params: list[Any] = [symbol]
    if since is not None:
        clauses.append(sql.SQL("published_at >= %s"))
        params.append(since)
    if until is not None:
        clauses.append(sql.SQL("published_at <= %s"))
        params.append(until)
    query = sql.SQL("""
        SELECT date(published_at) AS day, count(*) AS posts,
               count(DISTINCT author_id) AS authors,
               sum(coalesce(view_count, 0)) AS views
        FROM social_post
        WHERE {where}
        GROUP BY 1
        ORDER BY 1
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    return [
        jsonable({"date": row[0], "posts": row[1], "authors": row[2], "views": row[3]})
        for row in rows
    ]


def load_run_summary(conn: Connection, biz_date: date) -> dict[str, Any]:
    """票 71：采集健康度。区分「没抓过」「被熔断」「正常无讨论」。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT status, error_kind, count(*) FROM social_fetch_attempt
            WHERE biz_date = %s GROUP BY status, error_kind
            """,
            (biz_date,),
        )
        rows = cur.fetchall()
    counts = {"ok": 0, "empty": 0, "failed": 0, "skipped": 0}
    blocked = 0
    for status, kind, total in rows:
        if status in counts:
            counts[status] += int(total)
        if kind == "blocked":
            blocked += int(total)
    total = sum(counts.values())
    if total == 0:
        state, hint = "not_collected", "尚未采集，不表示市场无讨论"
    elif blocked > 0 or counts["skipped"] > counts["ok"] + counts["empty"]:
        state, hint = "degraded", "疑似风控熔断或采集被跳过，数据可能不完整"
    elif counts["failed"] > 0:
        state, hint = "degraded", "部分目标采集失败"
    elif counts["empty"] == total:
        state, hint = "empty", "抓过且确认当日无新讨论"
    else:
        state, hint = "ok", "采集正常"
    return jsonable({"date": biz_date, **counts, "blocked": blocked, "status": state, "hint": hint})


def load_known_post_ids(conn: Connection, platform: str, symbol: str) -> frozenset[str]:
    """断点续爬：该平台该股票已入库的全部帖子 ID。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT post_id FROM social_post WHERE platform = %s AND symbol = %s",
            (platform, symbol),
        )
        return frozenset(str(row[0]) for row in cur.fetchall())


def save_scores(
    conn: Connection,
    rows: Sequence[dict[str, Any]],
    *,
    score_date: date,
    platform: str | None = None,
) -> int:
    """票 69：日频评分写入。先清当日（按平台）再插，保证重跑确定性、不残留旧作者。"""
    with conn.cursor() as cur:
        if platform:
            cur.execute(
                "DELETE FROM social_author_score WHERE score_date = %s AND platform = %s",
                (score_date, platform),
            )
        else:
            cur.execute("DELETE FROM social_author_score WHERE score_date = %s", (score_date,))
    if not rows:
        return 0
    payload = [
        (
            row["platform"],
            row["author_id"],
            row["score_date"],
            row["score"],
            row["fans_score"],
            row["activity_score"],
            row["engage_score"],
            row["breadth_score"],
            row["rank"],
            row["tier"],
            Jsonb(jsonable(row["detail"])),
        )
        for row in rows
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author_score
              (platform, author_id, score_date, score, fans_score, activity_score,
               engage_score, breadth_score, rank, tier, detail)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            payload,
        )
    return len(payload)


def load_scores(
    conn: Connection,
    score_date: date,
    *,
    platform: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[sql.SQL] = [sql.SQL("score_date = %s")]
    params: list[Any] = [score_date]
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, author_id, score_date, score, fans_score, activity_score,
               engage_score, breadth_score, rank, tier, detail
        FROM social_author_score
        WHERE {where}
        ORDER BY platform, rank, author_id
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "score_date",
        "score",
        "fans_score",
        "activity_score",
        "engage_score",
        "breadth_score",
        "rank",
        "tier",
        "detail",
    )
    result = []
    for row in rows:
        item = jsonable(dict(zip(keys, row, strict=True)))
        detail = item["detail"]
        if isinstance(detail, str):
            import json

            item["detail"] = json.loads(detail)
        result.append(item)
    return result


def record_attempt(conn: Connection, attempt: SocialAttempt) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO social_fetch_attempt
              (platform, target_kind, target_id, provider, biz_date, status,
               error_kind, http_status, items, duration_ms, code_version, detail, attempted_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (platform, target_kind, target_id, biz_date) DO UPDATE SET
              status = EXCLUDED.status,
              error_kind = EXCLUDED.error_kind,
              http_status = EXCLUDED.http_status,
              items = EXCLUDED.items,
              duration_ms = EXCLUDED.duration_ms,
              code_version = EXCLUDED.code_version,
              detail = EXCLUDED.detail,
              attempted_at = now()
            """,
            (
                attempt.platform,
                attempt.target_kind,
                attempt.target_id,
                attempt.provider,
                attempt.biz_date,
                attempt.status,
                attempt.error_kind,
                attempt.http_status,
                int(attempt.items),
                attempt.duration_ms,
                attempt.code_version,
                Jsonb(jsonable(sanitize_value(dict(attempt.detail)))),
            ),
        )
    return 1


def load_attempts(
    conn: Connection,
    *,
    biz_date: date | None = None,
    platform: str | None = None,
    target_kind: str | None = None,
    statuses: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if biz_date is not None:
        clauses.append(sql.SQL("biz_date = %s"))
        params.append(biz_date)
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if target_kind:
        clauses.append(sql.SQL("target_kind = %s"))
        params.append(target_kind)
    if statuses:
        clauses.append(sql.SQL("status = ANY(%s)"))
        params.append(list(statuses))
    query = sql.SQL("""
        SELECT platform, target_kind, target_id, provider, biz_date, status,
               error_kind, http_status, items, duration_ms, code_version, attempted_at
        FROM social_fetch_attempt
        WHERE {where}
        ORDER BY platform, target_kind, target_id
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "target_kind",
        "target_id",
        "provider",
        "biz_date",
        "status",
        "error_kind",
        "http_status",
        "items",
        "duration_ms",
        "code_version",
        "attempted_at",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


__all__ = [
    "day_window",
    "load_attempts",
    "load_author_board",
    "load_author_stats",
    "load_authors",
    "load_known_post_ids",
    "load_posts",
    "load_run_summary",
    "load_scores",
    "load_social_heat",
    "record_attempt",
    "save_scores",
    "store_posts",
    "upsert_author_meta",
    "upsert_author_stat",
]
