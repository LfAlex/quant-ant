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
TARGET_KINDS = ("quotes", "timeline", "profile", "rank")
PROVIDER_NAMES = ("taoguba", "ths")

SHANGHAI = ZoneInfo("Asia/Shanghai")
_TAG_RE = re.compile(r"<[^>]+>")
_NUL_RE = re.compile(r"\x00")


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
    view_count: int | None = None
    reply_count: int | None = None
    useful_count: int | None = None
    is_pinned: bool = False
    author_fans: int | None = None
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
        if not self.content_hash:
            object.__setattr__(self, "content_hash", dedupe_hash(self))

    @property
    def dedupe_hash(self) -> str:
        return dedupe_hash(self)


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
class FetchOutcome:
    """一次抓取结果。解析失败 → `failed`；合法空结果 → `empty`；不向调用方抛异常。"""

    status: str
    items: tuple[SocialPost, ...] = ()
    error: str | None = None
    error_kind: str | None = None
    pages: int = 0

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
        if isinstance(self.error, str):
            object.__setattr__(self, "error", strip_nul(self.error))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "items": len(self.items),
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
    "PROVIDER_NAMES",
    "SHANGHAI",
    "SOCIAL_PLATFORMS",
    "SOCIAL_STATUSES",
    "SocialAttempt",
    "SocialPost",
    "TARGET_KINDS",
    "clean_text",
    "dedupe_hash",
    "parse_dt",
    "posts_in_window",
    "sanitize_value",
    "strip_nul",
    "symbol_to_ticker",
]
