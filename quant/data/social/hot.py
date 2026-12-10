"""热门帖子的热度、标签与提及个股（只读装饰层）。

热度与 `load_posts(sort="hot")` 的排序口径保持一致：阅读 + 3×回复 + 2×点赞。
标签按内容与发布时间判定；提及个股优先取帖子里明确写出的代码/`$名称(代码)$`，
再用股票名称补足。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, time
from typing import Any

from psycopg.connection import Connection

REVIEW_KEYWORDS = ("复盘",)
TAG_REVIEW = "复盘"
TAG_LIVE = "实盘讨论"
_SESSIONS = ((time(9, 15), time(11, 30)), (time(13, 0), time(15, 0)))

_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?:\.(SH|SZ|BJ))?(?!\d)")
_TAGGED_CODE_RE = re.compile(r"\$([^$\n]{1,32})\((\d{6})\)\$")


def post_heat(post: Mapping[str, Any]) -> int:
    """与 SQL `sort="hot"` 相同的热度：阅读 + 3×回复 + 2×点赞。"""
    views = int(post.get("view_count") or 0)
    replies = int(post.get("reply_count") or 0)
    useful = int(post.get("useful_count") or 0)
    return views + 3 * replies + 2 * useful


def _published(post: Mapping[str, Any]) -> datetime | None:
    value = post.get("published_at")
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _in_session(moment: datetime) -> bool:
    if moment.weekday() >= 5:
        return False
    clock = moment.time()
    return any(start <= clock <= end for start, end in _SESSIONS)


def post_tags(post: Mapping[str, Any]) -> list[str]:
    """复盘看正文关键词；盘中看发布时间是否落在 A 股交易时段。"""
    text = f"{post.get('title') or ''}\n{post.get('body') or ''}"
    tags: list[str] = []
    if any(keyword in text for keyword in REVIEW_KEYWORDS):
        tags.append(TAG_REVIEW)
    published = _published(post)
    if published is not None and _in_session(published):
        tags.append(TAG_LIVE)
    return tags


def normalize_stock_name(name: str) -> str:
    """去掉次新股前缀与特殊标识，便于在正文里按简称匹配。"""
    text = str(name or "").strip()
    for prefix in ("N", "C", "*ST", "ST"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break
    for suffix in ("-U", "-W", "-UW", "-WD"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    return text.strip()


def load_stock_names(conn: Connection) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock")
        return {str(row[0]): str(row[1] or "") for row in cur.fetchall()}


def extract_mentions(
    text: str,
    symbol_to_name: Mapping[str, str],
) -> list[dict[str, str | None]]:
    """从正文提取个股：`$名称(代码)$`、裸代码、股票简称（≥3 字）。"""
    if not text:
        return []
    code_to_symbol = {symbol[:6]: symbol for symbol in symbol_to_name}
    found: list[tuple[int, str]] = []

    for match in _TAGGED_CODE_RE.finditer(text):
        symbol = code_to_symbol.get(match.group(2))
        if symbol is not None:
            found.append((match.start(), symbol))
    for match in _CODE_RE.finditer(text):
        symbol = code_to_symbol.get(match.group(1))
        if symbol is not None:
            found.append((match.start(), symbol))

    names = sorted(
        (
            (normalize_stock_name(name), symbol)
            for symbol, name in symbol_to_name.items()
            if len(normalize_stock_name(name)) >= 3
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    for name, symbol in names:
        index = text.find(name)
        if index >= 0:
            found.append((index, symbol))

    ordered: list[dict[str, str | None]] = []
    seen: set[str] = set()
    for _, symbol in sorted(found, key=lambda item: item[0]):
        if symbol in seen:
            continue
        seen.add(symbol)
        ordered.append({"symbol": symbol, "name": symbol_to_name.get(symbol) or None})
    return ordered


def decorate_posts(
    conn: Connection,
    items: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """补齐 heat / tags / stocks 三个前端展示字段。"""
    symbol_to_name = load_stock_names(conn)
    decorated: list[dict[str, Any]] = []
    for item in items:
        text = f"{item.get('title') or ''}\n{item.get('body') or ''}"
        stocks = extract_mentions(text, symbol_to_name)
        primary = item.get("symbol")
        if primary and primary not in {stock["symbol"] for stock in stocks}:
            stocks.insert(0, {"symbol": primary, "name": symbol_to_name.get(primary) or None})
        item = dict(item)
        item["heat"] = post_heat(item)
        item["tags"] = post_tags(item)
        item["stocks"] = stocks
        decorated.append(item)
    return decorated


__all__ = [
    "TAG_LIVE",
    "TAG_REVIEW",
    "decorate_posts",
    "extract_mentions",
    "load_stock_names",
    "normalize_stock_name",
    "post_heat",
    "post_tags",
]
