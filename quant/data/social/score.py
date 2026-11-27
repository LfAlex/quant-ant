"""博主评分（票 69）：三档降级 + 命中广度冷启动 + 可解释。

粉丝数是稀疏字段（票 68 结论：只有榜单覆盖头部作者）。若直接按粉丝数打分，
大量真实活跃作者会一律 0 分。命中广度（近 30 天出现在多少只不同个股讨论中）
既进正式公式，也当冷启动主信号——单股吧高互动经常是吵架或刷屏。

A 档权重来自设计稿 `doc/design/社区舆情采集设计.md` 第八节，作为决策记录保留在常量里。
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any

from psycopg.connection import Connection

from quant.data.social.base import SHANGHAI

WEIGHTS_A = {"fans": 0.35, "activity": 0.25, "engage": 0.20, "breadth": 0.20}
WEIGHTS_C = {"breadth": 0.45, "engage": 0.35, "activity": 0.20}
DEFAULT_LOOKBACK_DAYS = 30
DEFAULT_MIN_POSTS = 3


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _percentiles(
    values: dict[tuple[str, str], float], platform: str
) -> dict[tuple[str, str], float]:
    """站内百分位（并列取中位秩）。跨站绝对值不可比，所以按平台分组。"""
    keys = [key for key in values if key[0] == platform]
    pool = [values[key] for key in keys]
    total = len(pool)
    result: dict[tuple[str, str], float] = {}
    for key in keys:
        value = values[key]
        less = sum(1 for other in pool if other < value)
        equal = sum(1 for other in pool if other == value)
        result[key] = (less + 0.5 * equal) / total if total else 0.0
    return result


def _windows(score_date: date, lookback_days: int) -> tuple[datetime, datetime]:
    until = datetime.combine(score_date, time.max, tzinfo=SHANGHAI)
    return until - timedelta(days=max(1, int(lookback_days))), until


def score_authors(
    conn: Connection,
    *,
    score_date: date,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    min_posts: int = DEFAULT_MIN_POSTS,
    platform: str | None = None,
) -> list[dict[str, Any]]:
    """计算并落库当日评分；返回本次写入的行（已按平台分组排名）。

    `sample_posts < min_posts` 的作者不参与百分位、不落行——防止一篇爆款帖把陌生号顶到 Top 10。
    """
    since, until = _windows(score_date, lookback_days)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT platform, author_id, symbol, view_count, reply_count
            FROM social_post
            WHERE published_at >= %s AND published_at <= %s
            """,
            (since, until),
        )
        post_rows = cur.fetchall()
        cur.execute("SELECT platform, author_id, latest_fans FROM social_author")
        author_rows = cur.fetchall()
        cur.execute(
            """
            SELECT platform, author_id, max(fans) FROM social_author_stat
            WHERE source = 'rank' AND fans IS NOT NULL
            GROUP BY platform, author_id
            """
        )
        rank_rows = cur.fetchall()

    grouped: dict[tuple[str, str], list[tuple[str | None, int | None, int | None]]] = defaultdict(
        list
    )
    for p, author_id, symbol, views, replies in post_rows:
        if platform and p != platform:
            continue
        grouped[(str(p), str(author_id))].append((symbol, views, replies))

    latest_fans = {(str(p), str(a)): f for p, a, f in author_rows}
    rank_fans = {(str(p), str(a)): int(f) for p, a, f in rank_rows if f is not None}

    raw: dict[tuple[str, str], dict[str, float]] = {}
    tier_of: dict[tuple[str, str], str] = {}
    for key, posts in grouped.items():
        if len(posts) < max(1, int(min_posts)):
            continue
        symbols = {s for s, _, _ in posts if s}
        engage_values = [float(v) if v is not None else float(r or 0) for _, v, r in posts]
        fans = latest_fans.get(key)
        tier = "A" if fans is not None else ("B" if key in rank_fans else "C")
        tier_of[key] = tier
        raw[key] = {
            "fans": float(fans if fans is not None else rank_fans.get(key) or 0),
            "activity": math.log1p(len(posts)),
            "engage": math.log1p(max(0.0, _median(engage_values))),
            "breadth": math.log1p(len(symbols)),
            "sample_posts": float(len(posts)),
            "sample_symbols": float(len(symbols)),
        }

    platforms = sorted({key[0] for key in raw})
    pct: dict[tuple[str, str], dict[tuple[str, str], float]] = {}
    for name in platforms:
        for metric in ("fans", "activity", "engage", "breadth"):
            pct[(name, metric)] = _percentiles(
                {key: values[metric] for key, values in raw.items()}, name
            )

    rows: list[dict[str, Any]] = []
    for key, values in raw.items():
        platform_name, author_id = key
        parts = {metric: pct[(platform_name, metric)][key] for metric in WEIGHTS_A}
        weights = WEIGHTS_A if tier_of[key] in {"A", "B"} else WEIGHTS_C
        score = sum(weights[metric] * parts[metric] for metric in weights)
        detail = {
            "tier": tier_of[key],
            "sample_posts": int(values["sample_posts"]),
            "sample_symbols": int(values["sample_symbols"]),
            "raw": {
                "fans": values["fans"],
                "activity": values["activity"],
                "engage": values["engage"],
                "breadth": values["breadth"],
            },
            "percentiles": parts,
            "weights": weights,
            "lookback_days": lookback_days,
        }
        rows.append(
            {
                "platform": platform_name,
                "author_id": author_id,
                "score_date": score_date,
                "score": score,
                "fans_score": parts["fans"] if tier_of[key] in {"A", "B"} else None,
                "activity_score": parts["activity"],
                "engage_score": parts["engage"],
                "breadth_score": parts["breadth"],
                "tier": tier_of[key],
                "detail": detail,
                "rank": 0,
            }
        )

    for name in platforms:
        subset = sorted(
            (row for row in rows if row["platform"] == name),
            key=lambda row: (-row["score"], row["author_id"]),
        )
        for index, row in enumerate(subset, start=1):
            row["rank"] = index

    from quant.data.social.store import save_scores

    save_scores(conn, rows, score_date=score_date, platform=platform)
    return rows


__all__ = [
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_MIN_POSTS",
    "WEIGHTS_A",
    "WEIGHTS_C",
    "score_authors",
]
