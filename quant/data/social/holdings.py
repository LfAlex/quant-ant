"""作者关注/持仓个股抽取（社区舆情三大用途之一）。

两种信号，不能混为一谈：
- `focus`：帖子发在该个股吧，说明「关注」或参与讨论，**不等于持仓**；
- `holding`：正文出现「持仓 / 买入 / 加仓」等意图词且附近命中股票名或代码，
  属于作者自述的持仓线索。

抽取只依赖已落库的 `social_post`，不额外爬页面；PIT 用 `published_at` 的日期。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from psycopg.connection import Connection

from quant.data.social.base import SHANGHAI

# 意图词：正向表达持仓/买入；「卖出/清仓」单独收集为证据，不计入持仓命中。
HOLDING_PATTERN = re.compile(
    "持仓|持有|满仓|重仓|买入|加仓|建仓|买了|抄底|锁仓|补仓|低吸|上车|拿住"
)
EXIT_PATTERN = re.compile("卖出|清仓|减仓|割肉|下车|清掉")
CODE_PATTERN = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_WINDOW = 22
_MAX_HITS_PER_POST = 5
_MIN_NAME_LENGTH = 2


@dataclass(frozen=True)
class StockHit:
    platform: str
    author_id: str
    symbol: str
    signal: str
    seen_date: date
    post_id: str
    keyword: str
    snippet: str

    def __post_init__(self) -> None:
        if self.signal not in ("focus", "holding"):
            raise ValueError(f"未知信号口径：{self.signal}")


def load_stock_lexicon(conn: Connection) -> tuple[dict[str, str], dict[str, str]]:
    """从 `stock` 表构建「名称→代码」「6 位代码→代码」两个查表。"""
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock")
        rows = cur.fetchall()
    by_name: dict[str, str] = {}
    by_code: dict[str, str] = {}
    for symbol, name in rows:
        symbol = str(symbol)
        by_code[symbol[:6]] = symbol
        clean = str(name or "").strip()
        if len(clean) >= _MIN_NAME_LENGTH:
            by_name.setdefault(clean, symbol)
    return by_name, by_code


def _nearby_symbols(
    text: str,
    *,
    by_name: Mapping[str, str],
    by_code: Mapping[str, str],
) -> list[tuple[int, str, str]]:
    """意图词附近的股票命中：长名优先，重叠片段不重复计。"""
    found: list[tuple[int, str, str]] = []
    covered: list[tuple[int, int]] = []
    for match in CODE_PATTERN.finditer(text):
        symbol = by_code.get(match.group(1))
        if symbol:
            found.append((match.start(), symbol, match.group(1)))
            covered.append((match.start(), match.end()))
    for length in (6, 5, 4, 3, 2):
        for start in range(len(text) - length + 1):
            end = start + length
            if any(start < e and end > s for s, e in covered):
                continue
            symbol = by_name.get(text[start:end])
            if symbol:
                found.append((start, symbol, text[start:end]))
                covered.append((start, end))
    return sorted(found, key=lambda item: item[0])


def extract_hits(
    posts: Sequence[Mapping[str, Any]],
    *,
    by_name: Mapping[str, str],
    by_code: Mapping[str, str],
    max_per_post: int = _MAX_HITS_PER_POST,
) -> list[StockHit]:
    """从帖子列表抽取信号；同一 (作者, 股票, 信号) 多次命中只保留最早的一抽样证据。"""
    hits: dict[tuple[str, str, str], StockHit] = {}
    cap = max(1, int(max_per_post))
    seen_per_post: dict[str, int] = {}
    for post in posts:
        platform = str(post.get("platform") or "")
        author_id = str(post.get("author_id") or "")
        post_id = str(post.get("post_id") or "")
        published = post.get("published_at")
        if isinstance(published, datetime):
            seen_date = published.astimezone(SHANGHAI).date()
        elif isinstance(published, str):
            try:
                seen_date = (
                    datetime.fromisoformat(published.replace("Z", "+00:00"))
                    .astimezone(SHANGHAI)
                    .date()
                )
            except ValueError:
                continue
        elif isinstance(published, date):
            seen_date = published
        else:
            continue
        if not platform or not author_id or not post_id:
            continue

        def add(
            symbol: str,
            signal: str,
            keyword: str,
            snippet: str,
            *,
            platform: str = platform,
            author_id: str = author_id,
            post_id: str = post_id,
            seen_date: date = seen_date,
        ) -> None:
            key = (platform, author_id, f"{symbol}|{signal}")
            if key in hits or seen_per_post.get(post_id, 0) >= cap:
                return
            seen_per_post[post_id] = seen_per_post.get(post_id, 0) + 1
            hits[key] = StockHit(
                platform=platform,
                author_id=author_id,
                symbol=symbol,
                signal=signal,
                seen_date=seen_date,
                post_id=post_id,
                keyword=keyword,
                snippet=snippet[:160],
            )

        focus = str(post.get("symbol") or "").upper()
        if focus.endswith((".SH", ".SZ", ".BJ")):
            add(focus, "focus", "个股吧", str(post.get("title") or ""))

        text = f"{post.get('title') or ''} {post.get('body') or ''}"
        for pattern, tag in ((HOLDING_PATTERN, "holding"), (EXIT_PATTERN, "exit")):
            for match in pattern.finditer(text):
                lo = max(0, match.start() - _WINDOW)
                hi = min(len(text), match.end() + _WINDOW)
                window = text[lo:hi]
                for _, symbol, _token in _nearby_symbols(window, by_name=by_name, by_code=by_code)[
                    :3
                ]:
                    if tag == "holding":
                        add(symbol, "holding", match.group(0), window)
                    else:
                        add(symbol, "focus", f"减持:{match.group(0)}", window)
    return list(hits.values())


def extract_from_database(
    conn: Connection,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 20000,
) -> list[StockHit]:
    """读库抽取：SQL 层先按 PIT 窗口收窄，再在内存做意图词匹配。"""
    from quant.data.social.store import load_posts

    posts = load_posts(conn, since=since, until=until, limit=limit)
    by_name, by_code = load_stock_lexicon(conn)
    return extract_hits(posts, by_name=by_name, by_code=by_code)


__all__ = [
    "CODE_PATTERN",
    "EXIT_PATTERN",
    "HOLDING_PATTERN",
    "StockHit",
    "extract_from_database",
    "extract_hits",
    "load_stock_lexicon",
]
