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
from datetime import date, datetime
from typing import Any
from urllib.parse import unquote

from quant.core.logger import logger
from quant.data.social.base import (
    AuthorMeta,
    FetchOutcome,
    PostDetail,
    PostStockRef,
    SocialPost,
    StockRank,
    clean_text,
    derive_title,
    parse_dt,
    posts_in_window,
    symbol_to_ticker,
    ticker_to_symbol,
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


def _float_or_none(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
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


def _image_urls(record: Mapping[str, Any]) -> tuple[str, ...]:
    """帖子图片：`imgurl`（正文图）与 `tops.images`（主帖图），都是相对 image.tgb.cn 的路径。"""
    tops = record.get("tops") if isinstance(record.get("tops"), Mapping) else {}
    urls: list[str] = []
    for raw in (record.get("imgurl"), tops.get("images")):
        if isinstance(raw, str):
            try:
                values = json.loads(raw)
            except json.JSONDecodeError:
                values = []
        elif isinstance(raw, (list, tuple)):
            values = list(raw)
        else:
            values = []
        for value in values:
            text = str(value or "").strip()
            if not text:
                continue
            if text.startswith(("http://", "https://")):
                url = text
            else:
                url = f"https://image.tgb.cn/{text.lstrip('/')}"
            if url.startswith("http://"):
                url = f"https://{url[7:]}"
            if url not in urls:
                urls.append(url)
    return tuple(urls)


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
        images=_image_urls(record),
        view_count=_int_or_none(record.get("viewNum")),
        reply_count=_int_or_none(record.get("replyNum")),
        useful_count=_int_or_none(record.get("usefulNum")),
        is_pinned=bool(record.get("tops")),
        author_fans=fans if fans and fans > 0 else None,
        raw=dict(record),
    )


def _timeline_post(
    record: Mapping[str, Any], *, author_id: str, author_name: str
) -> SocialPost | None:
    """移动端 `listTopic` 记录：帖子正文只有摘要，但 ID/标题/时间都稳定。"""
    short = str(record.get("newTopicID") or "").strip()
    post_id = short or str(record.get("topicID") or "").strip()
    published = parse_dt(record.get("postDate"))
    if not post_id or published is None:
        return None
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=author_id,
        author_name=clean_text(record.get("userName")) or author_name or author_id,
        author_profile_url=f"https://www.tgb.cn/blog/{author_id}",
        url=(f"https://www.tgb.cn/a/{short}" if short else f"https://www.tgb.cn/blog/{author_id}"),
        published_at=published,
        title=clean_text(record.get("subject")),
        body=clean_text(record.get("content")),
        view_count=_int_or_none(record.get("totalViewNum")),
        reply_count=_int_or_none(record.get("totalReplyNum")),
        useful_count=_int_or_none(record.get("usefulNum")),
        raw=dict(record),
    )


class TaogubaProvider:
    """淘股吧个股讨论页采集；纯 HTTP 即可，无需登录。"""

    platform = "taoguba"
    name = "taoguba"
    mobile_base = "https://m.tgb.cn"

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

    def post_detail(self, post_id: str, *, url: str | None = None) -> PostDetail:
        """正文详情：`/a/{newTopicID}` 服务端直出正文容器，免登录。

        列表层正文常被截断；这里只补采白名单帖子（票 72 由调用方筛选）。
        """
        target = str(url or "").strip()
        if not target:
            short = str(post_id or "").strip()
            if not short or short.isdigit():
                raise ParseError("淘股吧帖子缺少 /a/ 详情地址，无法补采正文")
            target = f"{self.base_url}/a/{short}"
        if "/a/" not in target:
            raise ParseError(f"淘股吧帖子不是详情页地址：{target[:80]}")
        raw = self.transport.get(target, timeout=self.timeout)
        html = _article_html(raw)
        body = _html_body(html)
        title_match = re.search(r'data-subject="([^"]*)"', raw.decode("utf-8", errors="replace"))
        title = clean_text(title_match.group(1)) if title_match else derive_title(body)
        return PostDetail(
            platform=self.platform,
            post_id=str(post_id),
            body=body,
            title=title,
            images=_detail_images(html),
            stocks=_detail_stocks(html),
            raw={
                "url": target,
                "html": html,
                "title": title,
            },
        )

    def rank_stocks(self, board: str, rank_date: date) -> list[StockRank]:
        """公开人气个股榜：`getNoticeStock?type=H|D`，免登录，50 只。

        `popularValue` 是站内人气分值（非成交额），只用于站内排序；`continuenum`
        连续上榜天数与 `gnList` 题材标签一并保存，供热门题材统计使用。
        """
        board_type = {"popular_1h": "H", "popular_24h": "D"}.get(str(board))
        if board_type is None:
            raise ValueError(f"淘股吧未知榜单口径：{board}")
        url = f"{self.base_url}/new/nrnt/getNoticeStock?type={board_type}"
        raw = self.transport.get(
            url,
            headers={"Referer": f"{self.base_url}/new/nrnt/toPopularityBoard"},
            timeout=self.timeout,
        )
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"淘股吧人气榜不是 JSON：{exc}") from exc
        if payload.get("status") is not True or not isinstance(payload.get("dto"), list):
            raise ParseError(f"淘股吧人气榜返回异常：{str(payload.get('errorMessage'))[:120]}")
        ranks: list[StockRank] = []
        for item in payload["dto"]:
            if not isinstance(item, Mapping):
                continue
            symbol = ticker_to_symbol(str(item.get("fullCode") or ""))
            if not symbol:
                continue
            concepts = tuple(
                str(group.get("gnName") or "")
                for group in (item.get("gnList") or [])
                if isinstance(group, Mapping) and group.get("gnName")
            )
            ranks.append(
                StockRank(
                    platform=self.platform,
                    board=board,
                    rank_date=rank_date,
                    symbol=symbol,
                    name=clean_text(item.get("stockName")) or symbol[:6],
                    rank=int(item.get("ranking") or 0),
                    heat=_float_or_none(item.get("popularValue")),
                    rank_change=_int_or_none(item.get("rankRate")),
                    concepts=concepts,
                    extra={
                        "continuenum": _int_or_none(item.get("continuenum")),
                        "remark": item.get("remark"),
                        "reason": item.get("reason"),
                        "stock_gn": item.get("stockGn"),
                    },
                )
            )
        return ranks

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

    def author_meta(
        self,
        author_id: str,
        *,
        post_id: str | None = None,
        profile_url: str | None = None,
    ) -> AuthorMeta | None:
        """移动端用户卡片：粉丝数/关注数，按作者 ID 直查，覆盖全部作者。

        实测 2026-11-29：网页博客页与 `bkFSajax` 都已不返回粉丝数字；
        `m.tgb.cn/blogUseMsg?userID=` 匿名直出 JSON，是唯一稳定的全量来源。
        拿不到粉丝数返回 None（未知 ≠ 0），由调用方保留已有值。
        """
        del post_id, profile_url  # 按作者 ID 直查，不需要帖子或主页地址
        raw = self.transport.get(
            f"{self.mobile_base}/blogUseMsg?userID={author_id}", timeout=self.timeout
        )
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"淘股吧用户信息不是 JSON：{exc}") from exc
        if not isinstance(payload, Mapping) or payload.get("status") is not True:
            return None
        dto = payload.get("dto")
        if not isinstance(dto, Mapping):
            return None
        fans = _int_or_none(dto.get("totalFansNum"))
        if fans is None:
            return None
        return AuthorMeta(
            platform=self.platform,
            author_id=str(author_id),
            # 名称交给已有维表；返回 ID 不会覆盖真实昵称。
            name=str(author_id),
            fans=fans,
            source="profile",
        )

    def _timeline_url(self, author_id: str, page: int) -> str:
        return (
            f"{self.mobile_base}/mBlogTopicAjax"
            f"?userID={author_id}&sortFlag=W&pageNo={max(1, int(page))}"
        )

    def timeline(
        self,
        author_id: str,
        *,
        pages: int = 1,
        since: datetime | None = None,
        until: datetime | None = None,
        author_name: str = "",
        profile_url: str | None = None,
        post_id: str | None = None,
        post_url: str | None = None,
    ) -> FetchOutcome:
        """博主发言监听：移动端博客 JSON 列表，按发布时间倒序，免登录。"""
        del profile_url, post_id, post_url  # 按 authorID 直查，无需主页或帖子反查。
        author = str(author_id).strip()
        collected: list[SocialPost] = []
        seen: set[str] = set()
        fetched_pages = 0
        total_pages = 1
        for page in range(1, max(1, int(pages)) + 1):
            raw = self.transport.get(self._timeline_url(author, page), timeout=self.timeout)
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                raise ParseError(f"淘股吧博主列表不是 JSON：{exc}") from exc
            if not isinstance(payload, Mapping) or payload.get("status") is not True:
                message = payload.get("errorMessage") if isinstance(payload, Mapping) else ""
                raise ParseError(f"淘股吧博主列表返回异常：{str(message)[:120]}")
            dto = payload.get("dto")
            if not isinstance(dto, Mapping):
                raise ParseError("淘股吧博主列表缺少 dto")
            records = dto.get("listTopic") or []
            if not isinstance(records, list):
                raise ParseError("淘股吧博主列表 listTopic 不是数组")
            fetched_pages += 1
            total_pages = _int_or_none(dto.get("pageNum")) or fetched_pages
            for record in records:
                if not isinstance(record, Mapping):
                    continue
                post = _timeline_post(record, author_id=author, author_name=author_name)
                if post is None or post.post_id in seen:
                    continue
                seen.add(post.post_id)
                collected.append(post)
            if not records or fetched_pages >= total_pages:
                break
        posts = posts_in_window(collected, since=since, until=until)
        posts.sort(key=lambda post: post.published_at, reverse=True)
        return FetchOutcome(
            status="ok" if posts else "empty",
            items=tuple(posts),
            pages=fetched_pages,
            authors=(
                AuthorMeta(
                    platform=self.platform,
                    author_id=author,
                    name=author_name or author,
                    source="profile",
                    profile_url=f"{self.base_url}/blog/{author}",
                ),
            ),
        )


_ARTICLE_RE = re.compile(
    r'<div class="article-text p_coten" id="first">(.*?)</div>\s*<!-- 设置播放器容器',
    re.S,
)
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img[^>]*>", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_STOCK_LINK_RE = re.compile(r"stockName=([^&\"'>\s]+)")
_STOCK_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*["']T([^"']+)["']""")


def _article_html(page: bytes) -> str:
    text = page.decode("utf-8", errors="replace")
    match = _ARTICLE_RE.search(text)
    if not match:
        match = re.search(r'<div class="article-text p_coten" id="first">(.*?)</div>', text, re.S)
    if not match:
        raise ParseError("详情页没有正文容器（疑似改版或需登录）")
    return match.group(1)


def _html_body(html: str) -> str:
    """保留段落：`<br/>` 转换行，再剥标签与实体。"""
    text = _BR_RE.sub("\n", html)
    text = clean_text(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _detail_stocks(html: str) -> tuple[PostStockRef, ...]:
    """正文里的个股链接：`stockName=格尔软件` 与 `name='T格尔软件'` 都是标签来源。"""
    names: list[str] = []
    for encoded in _STOCK_LINK_RE.findall(html):
        names.append(unquote(encoded))
    names.extend(_STOCK_NAME_ATTR_RE.findall(html))
    seen: set[str] = set()
    stocks: list[PostStockRef] = []
    for name in names:
        text = name.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        stocks.append(PostStockRef(name=text, source="tag"))
    return tuple(stocks)


def _detail_images(html: str) -> tuple[str, ...]:
    urls: list[str] = []
    for tag in _IMG_TAG_RE.findall(html):
        found = _IMG_SRC_RE.search(tag)
        if not found:
            continue
        url = found.group(1).strip()
        if url.startswith("//"):
            url = f"https:{url}"
        if url.startswith("https://") and url not in urls:
            urls.append(url)
    return tuple(urls)


def _default_transport(qps: float, timeout: float) -> Transport:
    from quant.data.social.transport import HttpTransport

    return HttpTransport(qps=qps, timeout=timeout)


__all__ = ["TaogubaProvider", "_cool_attr", "_post"]
