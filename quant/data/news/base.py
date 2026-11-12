"""新闻/公告层基础类型与去重口径（票 62）。

两条硬约束从一开始就写进数据结构：

1. **PIT**：只用 `published_at`（数据自身时间）做可见性判断，不用 `fetched_at`。
2. **空 ≠ 没抓**：每次抓取都落 `NewsAttempt`，`empty` 与 `failed` 分开记录（票 59 教训）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

NEWS_KINDS = ("news", "announcement")
NEWS_SCOPES = ("symbol", "market")
NEWS_STATUSES = ("ok", "empty", "failed", "skipped")
PROVIDER_NAMES = ("serpapi", "searxng", "bocha", "tavily")

SHANGHAI = ZoneInfo("Asia/Shanghai")
_TRACKING_KEYS = frozenset({"gclid", "fbclid", "spm", "from", "sourceid"})


@dataclass(frozen=True)
class NewsItem:
    """一条新闻/公告。`published_at` 必须带时区；naive 按 Asia/Shanghai 解释。"""

    symbol: str | None
    kind: str
    provider: str
    title: str
    published_at: datetime
    source: str | None = None
    summary: str | None = None
    url: str | None = None
    raw: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        kind = str(self.kind)
        provider = str(self.provider)
        title = str(self.title).strip()
        if kind not in NEWS_KINDS:
            raise ValueError(f"未知新闻类型：{kind}")
        if provider not in PROVIDER_NAMES:
            raise ValueError(f"未知 provider：{provider}")
        if not title:
            raise ValueError("新闻标题不能为空")
        published = self.published_at
        if published.tzinfo is None:
            published = published.replace(tzinfo=SHANGHAI)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "published_at", published)
        object.__setattr__(self, "raw", dict(self.raw or {}))

    @property
    def dedupe_hash(self) -> str:
        return dedupe_hash(self)

    @property
    def source_ref(self) -> str:
        return f"news_item:{self.dedupe_hash}"


@dataclass(frozen=True)
class FetchOutcome:
    """一次抓取的结果。解析失败 → `failed`，空结果 → `empty`，不向调用方抛异常。"""

    status: str
    items: tuple[NewsItem, ...] = ()
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status not in NEWS_STATUSES:
            raise ValueError(f"未知抓取状态：{self.status}")
        if self.status == "ok" and not self.items:
            object.__setattr__(self, "status", "empty")

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "items": len(self.items),
            "error": self.error,
        }


@dataclass(frozen=True)
class NewsAttempt:
    """一次 (scope, symbol, provider, until) 抓取尝试；返回 0 条也要落这一行。"""

    scope: str
    provider: str
    status: str
    until_ts: datetime | None
    symbol: str | None = None
    item_rows: int = 0
    since_ts: datetime | None = None
    duration_ms: int | None = None
    error: str | None = None
    batch: str | None = None
    code_version: str | None = None

    def __post_init__(self) -> None:
        if self.scope not in NEWS_SCOPES:
            raise ValueError(f"未知抓取范围：{self.scope}")
        if self.status not in NEWS_STATUSES:
            raise ValueError(f"未知抓取状态：{self.status}")
        if self.scope == "market" and self.symbol is not None:
            raise ValueError("market 范围不应带 symbol")
        if self.scope == "symbol" and not self.symbol:
            raise ValueError("symbol 范围必须给 symbol")


def normalize_url(url: str | None) -> str | None:
    """规范化 URL：小写 host、去 utm/点击追踪参数、去 fragment、去尾部斜杠。"""
    if not url:
        return None
    text = url.strip()
    if not text:
        return None
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return text.rstrip("/") or None
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            path,
            urlencode(sorted(query)),
            "",
        )
    )


def dedupe_hash(item: NewsItem) -> str:
    """有 URL 用规范化 URL；没有才退回 `title|published_at`。"""
    normalized = normalize_url(item.url)
    if normalized:
        basis = f"url:{normalized}"
    else:
        basis = f"title:{item.title}|{item.published_at.isoformat()}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()
