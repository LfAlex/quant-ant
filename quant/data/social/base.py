"""社区舆情层基础类型与去重口径（票 67）。

三条硬约束从一开始就写进数据结构（沿用票 62/59 的教训）：

1. **PIT**：可见性判断只用 `published_at`（帖子自身时间），不用 `crawled_at`。
2. **空 ≠ 没抓**：每次采集都落 `SocialAttempt`，`empty` 与 `failed` 分开记录。
3. **未知 ≠ 0**：粉丝数拿不到写 `None`，绝不写 0——写 0 会把大 V 当成僵尸号。
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

SOCIAL_PLATFORMS = ("taoguba", "ths")
SOCIAL_STATUSES = ("ok", "empty", "failed", "skipped")
ERROR_KINDS = (
    "blocked",
    "parse",
    "network",
    "auth",
    "browser_unavailable",
    "cookie_stale",
)
TARGET_KINDS = ("quotes", "timeline", "profile", "rank", "comments", "topic", "post")
PROVIDER_NAMES = ("taoguba", "ths")

# 平台公开榜单口径：淘股吧 1 小时 / 24 小时人气榜，同花顺小时 / 日热榜。
STOCK_RANK_BOARDS: dict[str, tuple[str, ...]] = {
    "taoguba": ("popular_1h", "popular_24h"),
    "ths": ("hot_hour", "hot_day"),
}

SHANGHAI = ZoneInfo("Asia/Shanghai")
_TAG_RE = re.compile(r"<[^>]+>")
_NUL_RE = re.compile(r"\x00")
# 平台会在一句话前面挂 `$股票名(600000)$` 标签；这类行不能当标题。
_STOCK_TAG_RE = re.compile(r"\$[^$\n]{1,32}\(\d{6}\)\$")


def strip_nul(value: object) -> str:
    """去掉 NUL 字节。

    PostgreSQL 的 `text` 与 `jsonb` 都拒绝 ``\u0000``：真实站点偶尔在正文/标题里
    带一个 0x00，不清洗会让整批 `executemany` 抛 DataError 并回滚（2026-11-27 实测）。
    """
    if value is None:
        return ""
    return _NUL_RE.sub("", str(value))


def sanitize_value(value: Any) -> Any:
    """递归清理嵌套结构（raw / detail）里的 NUL，容器统一成 dict/list。"""
    if isinstance(value, str):
        return strip_nul(value)
    if isinstance(value, Mapping):
        return {strip_nul(key): sanitize_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_value(item) for item in value]
    return value


def clean_text(value: object) -> str:
    """反转义 HTML 实体、剥标签、归一空格，并去掉 NUL。"""
    if value is None:
        return ""
    text = str(value)
    for _ in range(2):
        text = html.unescape(text)
    text = _TAG_RE.sub("", text)
    return strip_nul(text.replace("\xa0", " ").strip())


def derive_title(body: object, *, max_len: int = 80) -> str:
    """从正文提取可读标题：跳过并剥离 `$股票(代码)$` 标签，取首个有效行。"""
    for line in str(body or "").splitlines():
        text = _STOCK_TAG_RE.sub(" ", line).strip(" \t;；,，")
        if text:
            return text[:max_len]
    return ""


def is_stock_tag_title(title: object) -> bool:
    """标题只有股票标签（`$华东重机(002685)$`）时视为没有标题。"""
    text = str(title or "").strip()
    return bool(text) and not _STOCK_TAG_RE.sub("", text).strip()


def parse_dt(value: object) -> datetime | None:
    """解析帖子时间；naive 一律按 Asia/Shanghai 解释（不能按服务器本地时区）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        stamp = value
    else:
        try:
            stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=SHANGHAI)
    return stamp.astimezone(SHANGHAI)


def symbol_to_ticker(symbol: str) -> str:
    """平台口径 `000001.SZ` → 淘股吧口径 `sz000001`；裸 6 位代码按首位推断市场。"""
    text = str(symbol).strip()
    code = text
    market = ""
    if "." in text:
        code, suffix = text.rsplit(".", 1)
        market = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(suffix.upper(), "")
    if not market:
        if code.startswith(("6", "9")):
            market = "sh"
        elif code.startswith(("8", "4")):
            market = "bj"
        else:
            market = "sz"
    return f"{market}{code}"


def ticker_to_symbol(ticker: str) -> str:
    """平台口径 `sh603960` / `600410` → `603960.SH` / `600410.SH`。"""
    text = str(ticker).strip().lower()
    prefix = ""
    code = text
    for candidate in ("sh", "sz", "bj"):
        if text.startswith(candidate) and text[2:].isdigit():
            prefix = candidate
            code = text[2:]
            break
    if not prefix and not code.isdigit():
        return ""
    if not prefix:
        if code.startswith(("6", "9")):
            prefix = "sh"
        elif code.startswith(("8", "4")):
            prefix = "bj"
        else:
            prefix = "sz"
    if len(code) != 6:
        return ""
    return f"{code}.{prefix.upper()}"


def dedupe_hash(post: SocialPost) -> str:
    """帖子唯一性只由 (platform, post_id) 决定：标题被编辑不应产生第二行。"""
    basis = f"{post.platform}:{post.post_id}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SocialPost:
    """一条社区帖子。`author_fans` 为 None 表示「未知」而非 0。"""

    platform: str
    post_id: str
    author_id: str
    author_name: str
    url: str
    published_at: datetime
    symbol: str | None = None
    title: str | None = None
    body: str | None = None
    images: tuple[str, ...] = ()
    view_count: int | None = None
    reply_count: int | None = None
    useful_count: int | None = None
    is_pinned: bool = False
    hot_rank: int | None = None
    author_fans: int | None = None
    author_profile_url: str | None = None
    content_hash: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        platform = str(self.platform)
        post_id = str(self.post_id).strip()
        author_id = str(self.author_id).strip()
        if platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{platform}")
        if not post_id:
            raise ValueError("帖子 ID 不能为空")
        if not author_id:
            raise ValueError("作者 ID 不能为空")
        published = self.published_at
        if published.tzinfo is None:
            published = published.replace(tzinfo=SHANGHAI)
        object.__setattr__(self, "platform", strip_nul(platform))
        object.__setattr__(self, "post_id", strip_nul(post_id))
        object.__setattr__(self, "author_id", strip_nul(author_id))
        object.__setattr__(self, "published_at", published.astimezone(SHANGHAI))
        for field_name in (
            "author_name",
            "author_profile_url",
            "url",
            "symbol",
            "title",
            "body",
            "content_hash",
        ):
            value = getattr(self, field_name)
            if isinstance(value, str):
                object.__setattr__(self, field_name, strip_nul(value))
        object.__setattr__(self, "raw", sanitize_value(dict(self.raw or {})))
        images: list[str] = []
        for url in self.images or ():
            text = strip_nul(str(url)).strip()
            if text and text not in images:
                images.append(text)
        object.__setattr__(self, "images", tuple(images))
        if not self.content_hash:
            object.__setattr__(self, "content_hash", dedupe_hash(self))

    @property
    def dedupe_hash(self) -> str:
        return dedupe_hash(self)


@dataclass(frozen=True)
class StockRank:
    """一条平台人气个股榜记录。`heat` 口径随平台而异，不跨站直接比绝对值。"""

    platform: str
    board: str
    rank_date: date
    symbol: str
    name: str
    rank: int
    heat: float | None = None
    change_pct: float | None = None
    rank_change: int | None = None
    concepts: tuple[str, ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if not str(self.board).strip():
            raise ValueError("榜单口径不能为空")
        symbol = str(self.symbol).strip().upper()
        if (
            len(symbol) != 9
            or symbol[6] != "."
            or not symbol[:6].isdigit()
            or symbol[7:] not in {"SH", "SZ", "BJ"}
        ):
            raise ValueError(f"非法股票代码：{symbol}")
        rank = int(self.rank)
        if rank < 1:
            raise ValueError("排名必须 ≥ 1")
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "rank", rank)
        object.__setattr__(self, "name", strip_nul(str(self.name)))
        object.__setattr__(self, "concepts", tuple(strip_nul(c) for c in self.concepts if c))
        object.__setattr__(self, "extra", sanitize_value(dict(self.extra or {})))


@dataclass(frozen=True)
class AuthorMeta:
    """作者属性（票 68 使用）；`fans=None` 表示该来源没取到，不覆盖已有值。"""

    platform: str
    author_id: str
    name: str
    fans: int | None = None
    posts: int | None = None
    source: str = "profile"
    profile_url: str | None = None
    auth_level: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthorStat:
    """一次粉丝数快照（票 68）。`fans=None` = 该次没取到，不是 0。"""

    platform: str
    author_id: str
    stat_date: date
    fans: int | None = None
    posts: int | None = None
    source: str = "profile"

    def __post_init__(self) -> None:
        if self.platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if not str(self.author_id).strip():
            raise ValueError("作者 ID 不能为空")


@dataclass(frozen=True)
class PostStockRef:
    """正文详情里平台原生/正文标签命中的个股；`symbol` 可能缺省，由名称词典补齐。"""

    symbol: str | None = None
    name: str = ""
    source: str = "tag"

    def __post_init__(self) -> None:
        if self.source not in ("attr", "tag", "title"):
            raise ValueError(f"未知标注来源：{self.source}")
        symbol = str(self.symbol or "").strip().upper() or None
        if symbol is not None and len(symbol) != 9:
            symbol = None
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "name", clean_text(self.name))


@dataclass(frozen=True)
class PostDetail:
    """帖子正文详情（票 72）。`body` 已剥标签；`stocks` 保留平台原始标注。"""

    platform: str
    post_id: str
    body: str
    title: str | None = None
    images: tuple[str, ...] = ()
    stocks: tuple[PostStockRef, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        platform = str(self.platform)
        post_id = str(self.post_id).strip()
        if platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{platform}")
        if not post_id:
            raise ValueError("帖子 ID 不能为空")
        object.__setattr__(self, "platform", platform)
        object.__setattr__(self, "post_id", post_id)
        object.__setattr__(self, "body", clean_text(self.body))
        if isinstance(self.title, str):
            object.__setattr__(self, "title", clean_text(self.title))
        object.__setattr__(self, "images", tuple(str(url) for url in self.images if url))
        object.__setattr__(self, "stocks", tuple(self.stocks))
        object.__setattr__(self, "raw", sanitize_value(dict(self.raw or {})))


@dataclass(frozen=True)
class SocialComment:
    """一条帖子评论。热榜预览评论没有平台 ID 与时间：`comment_key` 由内容指纹补齐。"""

    platform: str
    post_id: str
    author_id: str
    content: str
    author_name: str = ""
    comment_key: str = ""
    comment_id: str | None = None
    root_id: str | None = None
    published_at: datetime | None = None
    reply_count: int | None = None
    like_count: int | None = None
    is_author_reply: bool = False
    raw: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        platform = str(self.platform)
        post_id = str(self.post_id).strip()
        author_id = str(self.author_id).strip()
        content = clean_text(self.content)
        if platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{platform}")
        if not post_id:
            raise ValueError("帖子 ID 不能为空")
        if not author_id:
            raise ValueError("评论作者 ID 不能为空")
        if not content:
            raise ValueError("评论内容不能为空")
        published = self.published_at
        if published is not None:
            if published.tzinfo is None:
                published = published.replace(tzinfo=SHANGHAI)
            published = published.astimezone(SHANGHAI)
        key = strip_nul(str(self.comment_key or self.comment_id or "")).strip()
        if not key:
            basis = f"{platform}:{post_id}:{author_id}:{content}"
            key = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
        object.__setattr__(self, "platform", platform)
        object.__setattr__(self, "post_id", post_id)
        object.__setattr__(self, "author_id", author_id)
        object.__setattr__(self, "content", content)
        object.__setattr__(self, "comment_key", key)
        object.__setattr__(self, "published_at", published)
        if isinstance(self.author_name, str):
            object.__setattr__(self, "author_name", strip_nul(self.author_name))
        object.__setattr__(self, "raw", sanitize_value(dict(self.raw or {})))


@dataclass(frozen=True)
class SocialTopic:
    """个股热门话题：相关社区（scene）、社区投票（vote）或情绪指标（sentiment）。"""

    platform: str
    symbol: str
    topic_date: date
    topic_type: str
    title: str
    talk_num: int | None = None
    jump_url: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        title = clean_text(self.title)
        if not title:
            raise ValueError("话题标题不能为空")
        object.__setattr__(self, "symbol", str(self.symbol).strip().upper())
        object.__setattr__(self, "topic_type", strip_nul(str(self.topic_type)))
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "extra", sanitize_value(dict(self.extra or {})))


@dataclass(frozen=True)
class FetchOutcome:
    """一次抓取结果。解析失败 → `failed`；合法空结果 → `empty`；不向调用方抛异常。

    `comments` / `topics` 是热榜抓取的附属产物：帖子为空时它们通常也为空，
    不参与 `ok`/`empty` 判定（判定只看帖子）。
    """

    status: str
    items: tuple[SocialPost, ...] = ()
    error: str | None = None
    error_kind: str | None = None
    pages: int = 0
    comments: tuple[SocialComment, ...] = ()
    topics: tuple[SocialTopic, ...] = ()
    authors: tuple[AuthorMeta, ...] = ()

    def __post_init__(self) -> None:
        status = str(self.status)
        if status not in SOCIAL_STATUSES:
            raise ValueError(f"未知抓取状态：{status}")
        if self.error_kind is not None and self.error_kind not in ERROR_KINDS:
            raise ValueError(f"未知失败类型：{self.error_kind}")
        if status == "ok" and not self.items:
            status = "empty"
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "comments", tuple(self.comments))
        object.__setattr__(self, "topics", tuple(self.topics))
        object.__setattr__(self, "authors", tuple(self.authors))
        if isinstance(self.error, str):
            object.__setattr__(self, "error", strip_nul(self.error))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "items": len(self.items),
            "comments": len(self.comments),
            "topics": len(self.topics),
            "error": self.error,
            "error_kind": self.error_kind,
            "pages": self.pages,
        }


@dataclass(frozen=True)
class SocialAttempt:
    """一次 (platform, target_kind, target_id, biz_date) 采集尝试；0 条也要落这一行。"""

    platform: str
    target_kind: str
    target_id: str
    provider: str
    biz_date: date
    status: str
    error_kind: str | None = None
    http_status: int | None = None
    items: int = 0
    duration_ms: int | None = None
    code_version: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.platform not in SOCIAL_PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if self.target_kind not in TARGET_KINDS:
            raise ValueError(f"未知目标类型：{self.target_kind}")
        if self.status not in SOCIAL_STATUSES:
            raise ValueError(f"未知抓取状态：{self.status}")
        if self.error_kind is not None and self.error_kind not in ERROR_KINDS:
            raise ValueError(f"未知失败类型：{self.error_kind}")
        if not str(self.target_id).strip():
            raise ValueError("目标 ID 不能为空")
        object.__setattr__(self, "detail", sanitize_value(dict(self.detail or {})))


def posts_in_window(
    posts: Sequence[SocialPost], *, since: datetime | None, until: datetime | None
) -> list[SocialPost]:
    """本地再按 [since, until] 过滤一遍，PIT 不依赖站点返回顺序。"""
    result: list[SocialPost] = []
    for post in posts:
        if since is not None and post.published_at < since:
            continue
        if until is not None and post.published_at > until:
            continue
        result.append(post)
    return result


__all__ = [
    "AuthorMeta",
    "AuthorStat",
    "ERROR_KINDS",
    "FetchOutcome",
    "PostDetail",
    "PostStockRef",
    "PROVIDER_NAMES",
    "SHANGHAI",
    "SOCIAL_PLATFORMS",
    "SOCIAL_STATUSES",
    "SocialAttempt",
    "SocialComment",
    "SocialPost",
    "SocialTopic",
    "STOCK_RANK_BOARDS",
    "StockRank",
    "TARGET_KINDS",
    "clean_text",
    "dedupe_hash",
    "parse_dt",
    "posts_in_window",
    "sanitize_value",
    "strip_nul",
    "symbol_to_ticker",
    "ticker_to_symbol",
]
