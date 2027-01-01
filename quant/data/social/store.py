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

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.data.social.base import (
    SHANGHAI,
    SOCIAL_PLATFORMS,
    AuthorMeta,
    AuthorStat,
    PostDetail,
    SocialAttempt,
    SocialComment,
    SocialPost,
    SocialTopic,
    derive_title,
    is_stock_tag_title,
    sanitize_value,
)


def day_window(biz_date: date) -> tuple[datetime, datetime]:
    """采集窗口：当日 00:00 → 次日 00:00（Asia/Shanghai）。"""
    start = datetime.combine(biz_date, time.min, tzinfo=SHANGHAI)
    return start, start + timedelta(days=1)


def _normalized_profile_url(platform: str, author_id: str, value: str | None) -> str:
    """同花顺 `t.10jqka.com.cn/{uid}/` 是「同顺号创作平台」，不能当博客主页存。"""
    text = str(value or "").strip()
    if (
        platform == "ths"
        and text.startswith("https://t.10jqka.com.cn/")
        and "/lgt/community/" not in text
    ):
        return _default_profile_url(platform, author_id)
    return text


def _default_profile_url(platform: str, author_id: str) -> str:
    if platform == "taoguba":
        return f"https://www.tgb.cn/blog/{author_id}"
    # 同花顺旧主页 `t.10jqka.com.cn/{uid}/` 是「同顺号创作平台」，不是社区个人主页；
    # 社区个人页按数字 uid 拼，数字作者 ID 全量可用。
    if str(author_id).isdigit():
        return f"https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid={author_id}"
    return ""


def store_posts(conn: Connection, posts: Sequence[SocialPost]) -> int:
    """写入帖子并 upsert 作者；返回实际插入的帖子行数（热榜排名对已有行单独刷新）。"""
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
            post.hot_rank,
            post.content_hash,
            Jsonb(jsonable(sanitize_value(dict(post.raw)))),
            Jsonb(list(post.images)),
        )
        for post in seen.values()
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_post
              (platform, post_id, author_id, symbol, title, body, url,
               published_at, view_count, reply_count, useful_count,
               is_pinned, hot_rank, content_hash, raw, images)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, post_id) DO NOTHING
            """,
            rows,
        )
        inserted = cur.rowcount
        # 热榜名次与互动数每轮都变；标题/正文/图片可能在改版后补全。
        cur.executemany(
            """
            UPDATE social_post SET
              hot_rank = COALESCE(%s, hot_rank),
              view_count = COALESCE(%s, view_count),
              reply_count = COALESCE(%s, reply_count),
              useful_count = COALESCE(%s, useful_count),
              title = COALESCE(NULLIF(%s, ''), title),
              body = CASE
                WHEN detail_status = 'ok' THEN body
                ELSE COALESCE(NULLIF(%s, ''), body)
              END,
              images = CASE
                WHEN %s::jsonb <> '[]'::jsonb THEN %s::jsonb
                ELSE images
              END
            WHERE platform = %s AND post_id = %s
            """,
            [
                (
                    post.hot_rank,
                    post.view_count,
                    post.reply_count,
                    post.useful_count,
                    post.title or "",
                    post.body or "",
                    Jsonb(list(post.images)),
                    Jsonb(list(post.images)),
                    post.platform,
                    post.post_id,
                )
                for post in seen.values()
            ],
        )
    _upsert_authors(conn, list(seen.values()))
    return int(inserted) if inserted is not None and inserted > 0 else 0


def save_post_detail(conn: Connection, detail: PostDetail) -> None:
    """补采正文后合并回列表行：正文被详情覆盖，列表摘要不再反写（见 store_posts）。"""
    stock_refs = [
        {"symbol": item.symbol, "name": item.name, "source": item.source} for item in detail.stocks
    ]
    raw_detail = {**dict(detail.raw), "stocks": stock_refs}
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE social_post SET
              body = COALESCE(NULLIF(%s, ''), body),
              title = COALESCE(NULLIF(%s, ''), title),
              images = CASE
                WHEN %s::jsonb <> '[]'::jsonb THEN %s::jsonb
                ELSE images
              END,
              raw = COALESCE(raw, '{}'::jsonb) || jsonb_build_object('detail', %s::jsonb),
              detail_status = 'ok',
              detail_fetched_at = now(),
              detail_error = NULL
            WHERE platform = %s AND post_id = %s
            """,
            (
                detail.body or "",
                detail.title or "",
                Jsonb(jsonable(list(detail.images))),
                Jsonb(jsonable(list(detail.images))),
                Jsonb(jsonable(sanitize_value(raw_detail))),
                detail.platform,
                detail.post_id,
            ),
        )


def mark_detail_failed(conn: Connection, platform: str, post_id: str, error: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE social_post SET
              detail_status = 'failed',
              detail_fetched_at = now(),
              detail_error = %s
            WHERE platform = %s AND post_id = %s
            """,
            (str(error)[:500], platform, post_id),
        )


def replace_post_symbols(
    conn: Connection,
    platform: str,
    post_id: str,
    rows: Sequence[dict[str, Any]],
) -> int:
    """一帖多股整集替换：重标注幂等，旧的低置信标注不会残留。"""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM social_post_symbol WHERE platform = %s AND post_id = %s",
            (platform, post_id),
        )
        if not rows:
            return 0
        cur.executemany(
            """
            INSERT INTO social_post_symbol (platform, post_id, symbol, confidence, source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (platform, post_id, symbol) DO UPDATE SET
              confidence = EXCLUDED.confidence,
              source = EXCLUDED.source
            """,
            [
                (
                    platform,
                    post_id,
                    str(row["symbol"]),
                    float(row.get("confidence", 1.0)),
                    str(row.get("source") or "tag"),
                )
                for row in rows
            ],
        )
    return len(rows)


def load_post_symbols(
    conn: Connection,
    *,
    platform: str | None = None,
    post_id: str | None = None,
    symbol: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses = [sql.SQL("1=1")]
    params: list[Any] = []
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if post_id:
        clauses.append(sql.SQL("post_id = %s"))
        params.append(post_id)
    if symbol:
        clauses.append(sql.SQL("symbol = %s"))
        params.append(symbol.upper())
    params.append(max(1, int(limit)))
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                """
                SELECT platform, post_id, symbol, confidence, source
                FROM social_post_symbol
                WHERE {where}
                ORDER BY post_id, confidence DESC, symbol
                LIMIT %s
                """
            ).format(where=sql.SQL(" AND ").join(clauses)),
            params,
        )
        rows = cur.fetchall()
    keys = ("platform", "post_id", "symbol", "confidence", "source")
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def save_post_analysis(
    conn: Connection,
    *,
    platform: str,
    post_id: str,
    model: str,
    content_hash: str,
    prompt_hash: str,
    status: str,
    stance: str | None = None,
    horizon: str | None = None,
    theme: str | None = None,
    quote: str | None = None,
    error: str | None = None,
    latency_ms: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    code_version: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO social_post_analysis (
              platform, post_id, model, content_hash, prompt_hash, status,
              stance, horizon, theme, quote, error, latency_ms,
              prompt_tokens, completion_tokens, code_version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, post_id, model, content_hash) DO UPDATE SET
              prompt_hash = EXCLUDED.prompt_hash,
              status = EXCLUDED.status,
              stance = EXCLUDED.stance,
              horizon = EXCLUDED.horizon,
              theme = EXCLUDED.theme,
              quote = EXCLUDED.quote,
              error = EXCLUDED.error,
              latency_ms = EXCLUDED.latency_ms,
              prompt_tokens = EXCLUDED.prompt_tokens,
              completion_tokens = EXCLUDED.completion_tokens,
              code_version = EXCLUDED.code_version,
              created_at = now()
            """,
            (
                platform,
                post_id,
                model,
                content_hash,
                prompt_hash,
                status,
                stance,
                horizon,
                theme,
                quote,
                error,
                latency_ms,
                prompt_tokens,
                completion_tokens,
                code_version,
            ),
        )


def load_post_analyses(
    conn: Connection,
    *,
    platform: str | None = None,
    post_id: str | None = None,
    statuses: Sequence[str] | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses = [sql.SQL("1=1")]
    params: list[Any] = []
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if post_id:
        clauses.append(sql.SQL("post_id = %s"))
        params.append(post_id)
    if statuses:
        clauses.append(sql.SQL("status = ANY(%s)"))
        params.append(list(statuses))
    params.append(max(1, int(limit)))
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                """
                SELECT platform, post_id, model, content_hash, status, stance,
                       horizon, theme, quote, error, latency_ms, created_at
                FROM social_post_analysis
                WHERE {where}
                ORDER BY created_at DESC, post_id
                LIMIT %s
                """
            ).format(where=sql.SQL(" AND ").join(clauses)),
            params,
        )
        rows = cur.fetchall()
    keys = (
        "platform",
        "post_id",
        "model",
        "content_hash",
        "status",
        "stance",
        "horizon",
        "theme",
        "quote",
        "error",
        "latency_ms",
        "created_at",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def _upsert_authors(conn: Connection, posts: Sequence[SocialPost]) -> None:
    """只刷新名字与最近出现时间；`author_fans=None` 时保留已有粉丝数。"""
    if not posts:
        return
    unique: dict[tuple[str, str], SocialPost] = {}
    for post in posts:
        unique.setdefault((post.platform, post.author_id), post)
    rows = []
    for (platform, author_id), post in unique.items():
        # 平台在帖子里带了真实主页（同花顺 user_code）时优先用它，且后续没有
        # 主页地址的帖子不能把它降级回按 id 拼的旧地址。
        raw_profile = (post.author_profile_url or "").strip()
        profile = _normalized_profile_url(platform, author_id, raw_profile)
        explicit = bool(raw_profile) and profile == raw_profile
        rows.append(
            (
                platform,
                author_id,
                post.author_name,
                profile or _default_profile_url(platform, author_id),
                post.author_fans,
                post.published_at,
                explicit,
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author
              (platform, author_id, name, profile_url, latest_fans, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id) DO UPDATE SET
              name = CASE
                WHEN EXCLUDED.name <> '' AND EXCLUDED.name <> EXCLUDED.author_id
                  THEN EXCLUDED.name
                ELSE COALESCE(social_author.name, EXCLUDED.name)
              END,
              profile_url = CASE
                WHEN %s THEN EXCLUDED.profile_url
                ELSE social_author.profile_url
              END,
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
    sort: str = "recent",
) -> list[dict[str, Any]]:
    """按 PIT 读取：只返回 `published_at <= until` 的行。

    `sort="hot"` 按人气分排序（阅读 + 3×回复 + 2×点赞），用于个股高人气讨论；
    未知排序值直接报错，避免静默退化成默认口径。
    """
    if sort not in ("recent", "hot"):
        raise ValueError(f"未知排序口径：{sort}（可选 recent / hot）")
    order = (
        sql.SQL(
            "(COALESCE(p.view_count, 0) + 3 * COALESCE(p.reply_count, 0) "
            "+ 2 * COALESCE(p.useful_count, 0)) DESC, p.published_at DESC, p.id DESC"
        )
        if sort == "hot"
        else sql.SQL("p.published_at DESC, p.id DESC")
    )
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if symbol:
        clauses.append(sql.SQL("p.symbol = %s"))
        params.append(symbol)
    if platform:
        clauses.append(sql.SQL("p.platform = %s"))
        params.append(platform)
    if author_id:
        clauses.append(sql.SQL("p.author_id = %s"))
        params.append(author_id)
    if since is not None:
        clauses.append(sql.SQL("p.published_at >= %s"))
        params.append(since)
    if until is not None:
        clauses.append(sql.SQL("p.published_at <= %s"))
        params.append(until)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT p.platform, p.post_id, p.author_id,
               COALESCE(NULLIF(a.name, ''), p.author_id) AS author_name,
               p.symbol, p.title, p.body, p.url,
               p.published_at, p.crawled_at, p.view_count, p.reply_count,
               p.useful_count, p.is_pinned, p.hot_rank, p.content_hash, p.images
        FROM social_post p
        LEFT JOIN social_author a
          ON a.platform = p.platform AND a.author_id = p.author_id
        WHERE {where}
        ORDER BY {order}
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses), order=order)
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "post_id",
        "author_id",
        "author_name",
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
        "hot_rank",
        "content_hash",
        "images",
    )
    items = [jsonable(dict(zip(keys, row, strict=True))) for row in rows]
    for item in items:
        if not item["title"] or is_stock_tag_title(item["title"]):
            derived = derive_title(item["body"])
            if derived:
                item["title"] = derived
    return items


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
    rows = []
    for meta in metas:
        raw_profile = (meta.profile_url or "").strip()
        profile = _normalized_profile_url(meta.platform, meta.author_id, raw_profile)
        explicit = bool(raw_profile) and profile == raw_profile
        rows.append(
            (
                meta.platform,
                meta.author_id,
                meta.name,
                profile or _default_profile_url(meta.platform, meta.author_id),
                meta.fans,
                meta.posts,
                meta.source if meta.fans is not None else None,
                explicit,
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author
              (platform, author_id, name, profile_url,
               latest_fans, latest_posts, fans_source)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id) DO UPDATE SET
              name = CASE
                WHEN EXCLUDED.name <> '' AND EXCLUDED.name <> EXCLUDED.author_id
                  THEN EXCLUDED.name
                ELSE COALESCE(social_author.name, EXCLUDED.name)
              END,
              profile_url = CASE
                WHEN %s THEN EXCLUDED.profile_url
                ELSE COALESCE(
                  NULLIF(social_author.profile_url, ''), EXCLUDED.profile_url
                )
              END,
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


_AUTHOR_BOARD_SORT_COLUMNS = {
    "fans": sql.SQL("a.latest_fans"),
    "score": sql.SQL("s.score"),
    "breadth": sql.SQL("s.breadth_score"),
}


def load_author_board(
    conn: Connection,
    *,
    platform: str | None = None,
    min_score: float | None = None,
    limit: int = 50,
    score_date: date | None = None,
    sort: str = "fans",
    order: str = "desc",
) -> list[dict[str, Any]]:
    """票 71：博主榜。分数取最新的 `score_date`，无评分作者排末尾但不丢弃。

    默认按粉丝数降序；`sort` 可切 score / breadth，`order` 可切 asc。
    """
    if sort not in _AUTHOR_BOARD_SORT_COLUMNS:
        raise ValueError(f"未知排序字段：{sort}（可选 {sorted(_AUTHOR_BOARD_SORT_COLUMNS)}）")
    if order not in ("asc", "desc"):
        raise ValueError(f"未知排序方向：{order}（可选 asc / desc）")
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
    order_by = sql.SQL(
        "{column} {direction} NULLS LAST, s.score DESC NULLS LAST, a.author_id"
    ).format(
        column=_AUTHOR_BOARD_SORT_COLUMNS[sort],
        direction=sql.SQL(order.upper()),
    )
    query = sql.SQL("""
        SELECT a.platform, a.author_id, a.name, a.profile_url,
               a.latest_fans, a.fans_source,
               s.score, s.rank, s.tier, s.breadth_score, s.score_date,
               (w.platform IS NOT NULL) AS watching
        FROM social_author a
        LEFT JOIN social_author_score s
          ON s.platform = a.platform AND s.author_id = a.author_id
         AND s.score_date = (SELECT max(score_date) FROM social_author_score)
        LEFT JOIN social_watch w
          ON w.platform = a.platform AND w.author_id = a.author_id
        WHERE {where}
        ORDER BY {order_by}
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses), order_by=order_by)
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "name",
        "profile_url",
        "latest_fans",
        "fans_source",
        "score",
        "rank",
        "tier",
        "breadth_score",
        "score_date",
        "watching",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def load_watches(
    conn: Connection,
    *,
    platforms: Sequence[str] | None = None,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    """监听名单；作者资料从 `social_author` 兜底，监听行可以先于任何帖子存在。

    owner_id=None 表示系统口径（采集任务/超管）不过滤归属。
    """
    clauses = [sql.SQL("1=1")]
    params: list[Any] = []
    if platforms:
        clauses.append(sql.SQL("w.platform = ANY(%s)"))
        params.append(list(platforms))
    if owner_id is not None:
        clauses.append(sql.SQL("w.owner_id = %s"))
        params.append(owner_id)
    query = sql.SQL("""
        SELECT w.platform, w.author_id,
               COALESCE(NULLIF(w.author_name, ''), a.name, w.author_id) AS author_name,
               COALESCE(NULLIF(w.profile_url, ''), a.profile_url, '') AS profile_url,
               w.baseline_at, w.last_checked_at, w.last_new_at,
               w.last_status, w.last_error, w.created_at,
               (SELECT p.post_id FROM social_post p
                 WHERE p.platform = w.platform AND p.author_id = w.author_id
                 ORDER BY p.published_at DESC, p.id DESC LIMIT 1) AS latest_post_id,
               (SELECT p.url FROM social_post p
                 WHERE p.platform = w.platform AND p.author_id = w.author_id
                 ORDER BY p.published_at DESC, p.id DESC LIMIT 1) AS latest_post_url
        FROM social_watch w
        LEFT JOIN social_author a
          ON a.platform = w.platform AND a.author_id = w.author_id
        WHERE {where}
        ORDER BY w.platform, w.last_new_at DESC NULLS LAST, w.author_id
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "author_name",
        "profile_url",
        "baseline_at",
        "last_checked_at",
        "last_new_at",
        "last_status",
        "last_error",
        "created_at",
        "latest_post_id",
        "latest_post_url",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def upsert_watch(
    conn: Connection,
    *,
    platform: str,
    author_id: str,
    author_name: str = "",
    profile_url: str = "",
    owner_id: int | None = None,
) -> dict[str, Any]:
    """加入监听；同时补一条作者维表，让还没发过帖的博主也能出现在榜单里。

    监听按 (owner_id, platform, author_id) 归属；owner_id 为 NULL 时唯一索引
    不生效（PG 默认 NULL 互不相等），因此手写「查—插/更新」而非 ON CONFLICT。
    """
    platform = str(platform).strip()
    author_id = str(author_id).strip()
    if platform not in SOCIAL_PLATFORMS:
        raise ValueError(f"未知平台：{platform}")
    if not author_id:
        raise ValueError("作者 ID 不能为空")
    name = str(author_name or "").strip() or author_id
    profile = str(profile_url or "").strip() or _default_profile_url(platform, author_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO social_author
              (platform, author_id, name, profile_url, last_seen_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (platform, author_id) DO UPDATE SET
              name = CASE
                WHEN EXCLUDED.name <> '' AND EXCLUDED.name <> EXCLUDED.author_id
                  THEN EXCLUDED.name
                ELSE social_author.name
              END,
              profile_url = COALESCE(NULLIF(EXCLUDED.profile_url, ''), social_author.profile_url)
            """,
            (platform, author_id, name, profile),
        )
        cur.execute(
            """
            SELECT watch_id FROM social_watch
            WHERE platform = %s AND author_id = %s AND owner_id IS NOT DISTINCT FROM %s
            LIMIT 1
            """,
            (platform, author_id, owner_id),
        )
        existing = cur.fetchone()
        if existing is not None:
            cur.execute(
                """
                UPDATE social_watch SET
                  author_name = COALESCE(NULLIF(%s, ''), author_name),
                  profile_url = COALESCE(NULLIF(%s, ''), profile_url),
                  updated_at = now()
                WHERE watch_id = %s
                """,
                (str(author_name or "").strip(), str(profile_url or "").strip(), existing[0]),
            )
        else:
            cur.execute(
                """
                INSERT INTO social_watch
                  (platform, author_id, author_name, profile_url, owner_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    platform,
                    author_id,
                    str(author_name or "").strip(),
                    str(profile_url or "").strip(),
                    owner_id,
                ),
            )
    row = next(
        (
            item
            for item in load_watches(conn, platforms=[platform], owner_id=owner_id)
            if item["author_id"] == author_id
        ),
        None,
    )
    if row is None:
        raise RuntimeError("监听写入后读取失败")
    return row


def remove_watch(
    conn: Connection,
    *,
    platform: str,
    author_id: str,
    owner_id: int | None = None,
) -> bool:
    owner_clause = " AND owner_id IS NOT DISTINCT FROM %s"
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM social_watch WHERE platform = %s AND author_id = %s" + owner_clause,
            (str(platform).strip(), str(author_id).strip(), owner_id),
        )
        return bool(cur.rowcount and cur.rowcount > 0)


def record_watch_result(
    conn: Connection,
    *,
    platform: str,
    author_id: str,
    status: str,
    checked_at: datetime,
    error: str | None = None,
    establish_baseline: bool = False,
    new_count: int = 0,
    new_at: datetime | None = None,
) -> None:
    """更新监听健康度；首次检查只落基线，不算「新帖」。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE social_watch SET
              last_checked_at = %s,
              last_status = %s,
              last_error = %s,
              baseline_at = CASE
                WHEN %s AND baseline_at IS NULL THEN %s
                ELSE baseline_at
              END,
              last_new_at = CASE
                WHEN %s > 0 THEN COALESCE(%s, last_new_at)
                ELSE last_new_at
              END,
              updated_at = now()
            WHERE platform = %s AND author_id = %s
            """,
            (
                checked_at,
                status,
                (error or "")[:500] or None,
                bool(establish_baseline),
                checked_at,
                int(new_count),
                new_at,
                str(platform).strip(),
                str(author_id).strip(),
            ),
        )


def existing_post_ids(
    conn: Connection, *, platform: str, post_ids: Sequence[str]
) -> frozenset[str]:
    """批量查已入库的帖子 ID；监听据此区分基线/新帖，不依赖抓取顺序。"""
    wanted = [str(post_id) for post_id in post_ids if str(post_id).strip()]
    if not wanted:
        return frozenset()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT post_id FROM social_post WHERE platform = %s AND post_id = ANY(%s)",
            (str(platform).strip(), wanted),
        )
        return frozenset(row[0] for row in cur.fetchall())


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


def load_symbol_coverage(conn: Connection, symbol: str) -> dict[str, Any]:
    """个股社区覆盖度：区分「没进过采集范围」与「在范围内但还没讨论」。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(published_at), count(*) FROM social_post WHERE symbol = %s",
            (symbol,),
        )
        latest, total = require_row(cur.fetchone())
        cur.execute("SELECT to_regclass('social_universe')")
        universe = None
        if require_row(cur.fetchone())[0] is not None:
            cur.execute(
                "SELECT last_selected, sources FROM social_universe WHERE symbol = %s",
                (symbol,),
            )
            universe = cur.fetchone()
    return jsonable(
        {
            "symbol": symbol,
            "post_count": int(total or 0),
            "latest_post_at": latest,
            "in_universe": universe is not None,
            "last_selected": universe[0] if universe else None,
            "sources": list(universe[1] or []) if universe else [],
        }
    )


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


def save_author_stocks(conn: Connection, hits: Sequence[Any]) -> int:
    """作者关注/持仓个股：同主键重跑更新首末日期、命中次数与证据样例。"""
    if not hits:
        return 0
    rows = [
        (
            hit.platform,
            hit.author_id,
            hit.symbol,
            hit.signal,
            hit.seen_date,
            hit.seen_date,
            1,
            Jsonb(
                jsonable(
                    [
                        sanitize_value(
                            {
                                "post_id": hit.post_id,
                                "keyword": hit.keyword,
                                "snippet": hit.snippet,
                                "date": hit.seen_date.isoformat(),
                            }
                        )
                    ]
                )
            ),
        )
        for hit in hits
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_author_stock
              (platform, author_id, symbol, signal, first_seen, last_seen, hits, evidence)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, author_id, symbol, signal) DO UPDATE SET
              first_seen = LEAST(social_author_stock.first_seen, EXCLUDED.first_seen),
              last_seen = GREATEST(social_author_stock.last_seen, EXCLUDED.last_seen),
              hits = social_author_stock.hits + 1,
              evidence = CASE
                WHEN jsonb_array_length(social_author_stock.evidence) >= 10
                THEN social_author_stock.evidence
                ELSE social_author_stock.evidence || EXCLUDED.evidence
              END
            """,
            rows,
        )
    return len(rows)


def load_author_stocks(
    conn: Connection,
    *,
    platform: str,
    author_id: str,
    signal: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[sql.SQL] = [sql.SQL("platform = %s"), sql.SQL("author_id = %s")]
    params: list[Any] = [platform, author_id]
    if signal:
        clauses.append(sql.SQL("signal = %s"))
        params.append(signal)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, author_id, symbol, signal, first_seen, last_seen, hits, evidence
        FROM social_author_stock
        WHERE {where}
        ORDER BY signal, hits DESC, last_seen DESC
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "author_id",
        "symbol",
        "signal",
        "first_seen",
        "last_seen",
        "hits",
        "evidence",
    )
    result = []
    for row in rows:
        item = jsonable(dict(zip(keys, row, strict=True)))
        evidence = item["evidence"]
        item["evidence"] = [evidence] if isinstance(evidence, dict) else (evidence or [])
        result.append(item)
    return result


def save_stock_ranks(conn: Connection, ranks: Sequence[Any]) -> int:
    """写入平台人气榜；同 (platform, board, rank_date, symbol) 重跑覆盖。"""
    if not ranks:
        return 0
    rows = [
        (
            item.platform,
            item.board,
            item.rank_date,
            item.symbol,
            item.name,
            int(item.rank),
            item.heat,
            item.change_pct,
            item.rank_change,
            Jsonb(jsonable(list(item.concepts))),
            Jsonb(jsonable(sanitize_value(dict(item.extra)))),
        )
        for item in ranks
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_stock_rank
              (platform, board, rank_date, symbol, name, rank, heat,
               change_pct, rank_change, concepts, extra)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, board, rank_date, symbol) DO UPDATE SET
              name = EXCLUDED.name,
              rank = EXCLUDED.rank,
              heat = EXCLUDED.heat,
              change_pct = EXCLUDED.change_pct,
              rank_change = EXCLUDED.rank_change,
              concepts = EXCLUDED.concepts,
              extra = EXCLUDED.extra,
              crawled_at = now()
            """,
            rows,
        )
    return len(rows)


def _rank_where(
    platform: str | None, board: str | None, rank_date: date | None
) -> tuple[sql.Composed, list[Any]]:
    clauses: list[sql.SQL] = [sql.SQL("1=1")]
    params: list[Any] = []
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if board:
        clauses.append(sql.SQL("board = %s"))
        params.append(board)
    if rank_date is not None:
        clauses.append(sql.SQL("rank_date = %s"))
        params.append(rank_date)
    return sql.SQL(" AND ").join(clauses), params


_LATEST_RANK_CLAUSE = sql.SQL(
    """
    {where} AND rank_date = (
      SELECT max(r2.rank_date) FROM social_stock_rank r2
      WHERE r2.platform = social_stock_rank.platform
        AND r2.board = social_stock_rank.board
    )
    """
)


def load_stock_ranks(
    conn: Connection,
    *,
    platform: str | None = None,
    board: str | None = None,
    rank_date: date | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """读人气榜；未指定日期时取每个 (platform, board) 的最新一期。"""
    where, params = _rank_where(platform, board, rank_date)
    if rank_date is None:
        where = _LATEST_RANK_CLAUSE.format(where=where)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, board, rank_date, symbol, name, rank, heat,
               change_pct, rank_change, concepts, extra
        FROM social_stock_rank
        WHERE {where}
        ORDER BY platform, board, rank, symbol
        LIMIT %s
    """).format(where=where)
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "board",
        "rank_date",
        "symbol",
        "name",
        "rank",
        "heat",
        "change_pct",
        "rank_change",
        "concepts",
        "extra",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def load_rank_concept_heat(
    conn: Connection,
    *,
    platform: str | None = None,
    board: str | None = None,
    rank_date: date | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """榜单题材热度：同一题材在最新一期榜单中的上榜次数与平均排名。"""
    where, params = _rank_where(platform, board, rank_date)
    if rank_date is None:
        where = _LATEST_RANK_CLAUSE.format(where=where)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT concept, count(*) AS stocks, round(avg(rank)::numeric, 1) AS avg_rank
        FROM social_stock_rank, jsonb_array_elements_text(concepts) AS concept
        WHERE {where}
        GROUP BY concept
        ORDER BY stocks DESC, avg_rank ASC, concept
        LIMIT %s
    """).format(where=where)
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    return [jsonable({"concept": r[0], "stocks": r[1], "avg_rank": float(r[2])}) for r in rows]


def load_known_post_ids(conn: Connection, platform: str, symbol: str) -> frozenset[str]:
    """断点续爬：该平台该股票已入库的全部帖子 ID。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT post_id FROM social_post WHERE platform = %s AND symbol = %s",
            (platform, symbol),
        )
        return frozenset(str(row[0]) for row in cur.fetchall())


def store_comments(conn: Connection, comments: Sequence[SocialComment]) -> int:
    """评论按 (platform, post_id, comment_key) 幂等；重复抓取只刷新易变字段。"""
    if not comments:
        return 0
    seen: dict[tuple[str, str, str], SocialComment] = {}
    for comment in comments:
        seen.setdefault((comment.platform, comment.post_id, comment.comment_key), comment)
    rows = [
        (
            comment.platform,
            comment.post_id,
            comment.comment_key,
            comment.comment_id,
            comment.root_id,
            comment.author_id,
            comment.author_name,
            comment.content,
            comment.published_at,
            comment.reply_count,
            comment.like_count,
            comment.is_author_reply,
            Jsonb(jsonable(sanitize_value(dict(comment.raw)))),
        )
        for comment in seen.values()
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_post_comment
              (platform, post_id, comment_key, comment_id, root_id,
               author_id, author_name, content, published_at,
               reply_count, like_count, is_author_reply, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, post_id, comment_key) DO UPDATE SET
              content = EXCLUDED.content,
              author_name = EXCLUDED.author_name,
              published_at = COALESCE(EXCLUDED.published_at, social_post_comment.published_at),
              reply_count = COALESCE(EXCLUDED.reply_count, social_post_comment.reply_count),
              like_count = COALESCE(EXCLUDED.like_count, social_post_comment.like_count),
              raw = EXCLUDED.raw,
              crawled_at = now()
            """,
            rows,
        )
    return len(rows)


def load_post_comments(
    conn: Connection,
    *,
    platform: str,
    post_id: str,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """单帖评论：按发布时间倒序，没有时间的预览评论排最后。"""
    params: list[Any] = [platform, post_id, max(1, int(limit))]
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, platform, post_id, comment_key, comment_id, root_id,
                   author_id, author_name, content, published_at,
                   reply_count, like_count, is_author_reply, crawled_at
            FROM social_post_comment
            WHERE platform = %s AND post_id = %s
            ORDER BY published_at DESC NULLS LAST, id
            LIMIT %s
            """,
            params,
        )
        rows = cur.fetchall()
    keys = (
        "id",
        "platform",
        "post_id",
        "comment_key",
        "comment_id",
        "root_id",
        "author_id",
        "author_name",
        "content",
        "published_at",
        "reply_count",
        "like_count",
        "is_author_reply",
        "crawled_at",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


def save_stock_topics(conn: Connection, topics: Sequence[SocialTopic]) -> int:
    """个股话题快照：同 (platform, symbol, topic_date, type, title) 重跑覆盖。"""
    if not topics:
        return 0
    seen: dict[tuple[str, str, date, str, str], SocialTopic] = {}
    for topic in topics:
        seen.setdefault(
            (topic.platform, topic.symbol, topic.topic_date, topic.topic_type, topic.title),
            topic,
        )
    rows = [
        (
            topic.platform,
            topic.symbol,
            topic.topic_date,
            topic.topic_type,
            topic.title,
            topic.talk_num,
            topic.jump_url,
            Jsonb(jsonable(sanitize_value(dict(topic.extra)))),
        )
        for topic in seen.values()
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_stock_topic
              (platform, symbol, topic_date, topic_type, title, talk_num, jump_url, extra)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (platform, symbol, topic_date, topic_type, title) DO UPDATE SET
              talk_num = COALESCE(EXCLUDED.talk_num, social_stock_topic.talk_num),
              jump_url = COALESCE(EXCLUDED.jump_url, social_stock_topic.jump_url),
              extra = EXCLUDED.extra,
              crawled_at = now()
            """,
            rows,
        )
    return len(rows)


def load_stock_topics(
    conn: Connection,
    symbol: str,
    *,
    platform: str | None = None,
    day: date | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """读个股话题；给 `day` 时做 PIT（主题日期 ≤ day）。"""
    clauses: list[sql.SQL] = [sql.SQL("symbol = %s")]
    params: list[Any] = [symbol]
    if platform:
        clauses.append(sql.SQL("platform = %s"))
        params.append(platform)
    if day is not None:
        clauses.append(sql.SQL("topic_date <= %s"))
        params.append(day)
    params.append(max(1, int(limit)))
    query = sql.SQL("""
        SELECT platform, symbol, topic_date, topic_type, title, talk_num, jump_url, extra
        FROM social_stock_topic
        WHERE {where}
        ORDER BY topic_date DESC, talk_num DESC NULLS LAST, id
        LIMIT %s
    """).format(where=sql.SQL(" AND ").join(clauses))
    with conn.cursor() as cur:
        cur.execute(query, params)
        rows = cur.fetchall()
    keys = (
        "platform",
        "symbol",
        "topic_date",
        "topic_type",
        "title",
        "talk_num",
        "jump_url",
        "extra",
    )
    return [jsonable(dict(zip(keys, row, strict=True))) for row in rows]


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
    "existing_post_ids",
    "load_attempts",
    "load_author_board",
    "load_author_stats",
    "load_author_stocks",
    "load_authors",
    "load_known_post_ids",
    "load_post_analyses",
    "load_post_comments",
    "load_post_symbols",
    "load_posts",
    "load_rank_concept_heat",
    "load_stock_ranks",
    "load_stock_topics",
    "load_run_summary",
    "load_scores",
    "load_social_heat",
    "load_symbol_coverage",
    "load_watches",
    "mark_detail_failed",
    "record_attempt",
    "record_watch_result",
    "remove_watch",
    "replace_post_symbols",
    "save_author_stocks",
    "save_post_analysis",
    "save_post_detail",
    "save_scores",
    "save_stock_ranks",
    "save_stock_topics",
    "store_comments",
    "store_posts",
    "upsert_author_meta",
    "upsert_author_stat",
    "upsert_watch",
]
