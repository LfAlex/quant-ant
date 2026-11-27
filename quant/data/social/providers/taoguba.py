"""淘股吧个股讨论页适配器（票 67）。

实测（2026-11-27）：`tgb.cn/quotes/{sh|sz}{code}?page=N` 服务端直出
`var coolAttr = [...]`，单页 20 条，无需登录。老域名 `taoguba.com.cn/stock/...` 已 404。

字段映射：`rID→post_id`、`userID→author_id`、`userName→author_name`、
`subject/body→title/body`（反转义 + 剥标签）、`actionDate→published_at`、
`viewNum/replyNum/usefulNum→计数`、`totalFansNum→author_fans`（恒 0 时落 None）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from quant.core.logger import logger
from quant.data.social.base import (
    AuthorMeta,
    FetchOutcome,
    SocialPost,
    clean_text,
    parse_dt,
    posts_in_window,
    symbol_to_ticker,
)
from quant.data.social.transport import (
    ParseError,
    Transport,
    TransportError,
    error_kind_of,
)


def _cool_attr(raw: bytes) -> list[Mapping[str, Any]]:
    """从页面里取 `var coolAttr = [...]`；用 raw_decode 避免嵌套数组被贪婪正则截断。"""
    text = raw.decode("utf-8", errors="replace")
    marker = "var coolAttr"
    at = text.find(marker)
    if at < 0:
        raise ParseError("页面没有 coolAttr 变量（疑似改版或风控页）")
    eq = text.find("=", at + len(marker))
    if eq < 0:
        raise ParseError("coolAttr 变量没有赋值")
    rest = text[eq + 1 :].lstrip()
    if not rest.startswith("["):
        raise ParseError("coolAttr 不是数组（疑似改版）")
    try:
        payload, _ = json.JSONDecoder().raw_decode(rest)
    except json.JSONDecodeError as exc:
        raise ParseError(f"coolAttr JSON 解析失败：{exc}") from exc
    if not isinstance(payload, list):
        raise ParseError("coolAttr 不是数组")
    return [entry for entry in payload if isinstance(entry, Mapping)]


def _int_or_none(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _post_url(record: Mapping[str, Any], ticker: str) -> str:
    post_id = str(record.get("rID") or "")
    if str(record.get("rType") or "") == "W":
        return f"https://shuo.tgb.cn/shuo/toViewShuo?shuoID={post_id}"
    short = record.get("newTopicID")
    if short:
        return f"https://www.tgb.cn/a/{short}"
    return f"https://www.tgb.cn/quotes/{ticker}"


def _post(record: Mapping[str, Any], *, symbol: str, ticker: str) -> SocialPost | None:
    post_id = str(record.get("rID") or "").strip()
    author_id = str(record.get("userID") or "").strip()
    published = parse_dt(record.get("actionDate"))
    if not post_id or not author_id or published is None:
        return None
    fans = _int_or_none(record.get("totalFansNum"))
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=author_id,
        author_name=clean_text(record.get("userName")) or author_id,
        url=_post_url(record, ticker),
        published_at=published,
        symbol=symbol,
        title=clean_text(record.get("subject")),
        body=clean_text(record.get("body")),
        view_count=_int_or_none(record.get("viewNum")),
        reply_count=_int_or_none(record.get("replyNum")),
        useful_count=_int_or_none(record.get("usefulNum")),
        is_pinned=bool(record.get("tops")),
        author_fans=fans if fans and fans > 0 else None,
        raw=dict(record),
    )


class TaogubaProvider:
    """淘股吧个股讨论页采集；纯 HTTP 即可，无需登录。"""

    platform = "taoguba"
    name = "taoguba"

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        base_url: str = "https://www.tgb.cn",
        qps: float = 0.5,
        timeout: float = 10.0,
    ) -> None:
        self.transport: Transport = transport or _default_transport(qps, timeout)
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _quotes_url(self, ticker: str, page: int) -> str:
        suffix = "" if page <= 1 else f"?page={page}"
        return f"{self.base_url}/quotes/{ticker}{suffix}"

    def discover(
        self,
        symbol: str,
        *,
        pages: int = 3,
        since: datetime | None = None,
        until: datetime | None = None,
        known_post_ids: frozenset[str] = frozenset(),
    ) -> FetchOutcome:
        ticker = symbol_to_ticker(symbol)
        collected: list[SocialPost] = []
        seen: set[str] = set()
        fetched_pages = 0
        for page in range(1, max(1, int(pages)) + 1):
            try:
                raw = self.transport.get(self._quotes_url(ticker, page), timeout=self.timeout)
                records = _cool_attr(raw)
            except (TransportError, ParseError) as exc:
                kind = error_kind_of(exc)
                logger.warning("淘股吧 {} 第 {} 页失败（{}）：{}", ticker, page, kind, exc)
                return FetchOutcome(
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                    error_kind=kind,
                    pages=fetched_pages,
                )
            except Exception as exc:  # noqa: BLE001 - provider 缺陷不能打断整批
                return FetchOutcome(
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                    error_kind="network",
                    pages=fetched_pages,
                )
            fetched_pages += 1
            posts: list[SocialPost] = []
            for record in records:
                try:
                    post = _post(record, symbol=symbol, ticker=ticker)
                except (TypeError, ValueError) as exc:
                    logger.debug("淘股吧跳过一条无法解析的帖子：{}", exc)
                    continue
                if post is None or post.post_id in seen:
                    continue
                seen.add(post.post_id)
                posts.append(post)
            posts = posts_in_window(posts, since=since, until=until)
            if not posts:
                break
            new_posts = [p for p in posts if p.post_id not in known_post_ids]
            collected.extend(new_posts)
            # 整页都是已入库旧帖 → 断点停止，不再往下翻（最重要的降载手段）
            if not new_posts:
                break
        collected.sort(key=lambda post: post.published_at, reverse=True)
        if not collected:
            return FetchOutcome(status="empty", pages=fetched_pages)
        return FetchOutcome(status="ok", items=tuple(collected), pages=fetched_pages)

    def rank_authors(self) -> list[AuthorMeta]:
        """榜单页（`/dianzan` 与 `/rank` 同源）服务端渲染了粉丝数与文章数。

        实测 2026-11-27：`blognew.js` 的 `bkFSajax()` 首行即 `return`，粉丝列表接口已停用，
        博主主页拿不到全量粉丝数。榜单因此是**唯一可靠的公开粉丝数来源**，只覆盖头部作者。
        """
        try:
            raw = self.transport.get(f"{self.base_url}/dianzan", timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - 榜单挂了只记空，不打断整批
            logger.warning("淘股吧榜单不可用：{}", exc)
            return []
        text = raw.decode("utf-8", errors="replace")
        pattern = re.compile(
            r'href="/blog/(\d+)[^"]*"[^>]*>.*?weekUp-userName[^>]*>([^<]+)</a>'
            r'.*?weekUp-fensi">(\d+)粉丝.*?(\d+)篇文章',
            re.S,
        )
        authors: list[AuthorMeta] = []
        for author_id, name, fans, posts in pattern.findall(text):
            authors.append(
                AuthorMeta(
                    platform=self.platform,
                    author_id=author_id,
                    name=clean_text(name) or author_id,
                    fans=int(fans),
                    posts=int(posts),
                    source="rank",
                    profile_url=f"{self.base_url}/blog/{author_id}",
                )
            )
        return authors

    def author_meta(self, author_id: str) -> AuthorMeta | None:
        """博主主页补采。拿不到粉丝数返回 None（未知 ≠ 0），由调用方保留已有值。"""
        raw = self.transport.get(f"{self.base_url}/blog/{author_id}", timeout=self.timeout)
        text = raw.decode("utf-8", errors="replace")
        fans_match = re.search(r'"fansNum"\s*:\s*"?(\d+)"?', text) or re.search(
            r">\s*(\d+)\s*粉丝", text
        )
        if fans_match is None:
            return None
        name_match = re.search(r'"userName"\s*:\s*"([^"]+)"', text)
        posts_match = re.search(r"(\d+)\s*篇文章", text)
        return AuthorMeta(
            platform=self.platform,
            author_id=author_id,
            name=clean_text(name_match.group(1)) if name_match else author_id,
            fans=int(fans_match.group(1)),
            posts=int(posts_match.group(1)) if posts_match else None,
            source="profile",
            profile_url=f"{self.base_url}/blog/{author_id}",
        )


def _default_transport(qps: float, timeout: float) -> Transport:
    from quant.data.social.transport import HttpTransport

    return HttpTransport(qps=qps, timeout=timeout)


__all__ = ["TaogubaProvider", "_cool_attr", "_post"]
