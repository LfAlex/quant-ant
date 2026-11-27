"""同花顺社区适配器（票 70）：快路径 JSON + 浏览器 DOM 兜底，运行时自动降级。

实测（2026-11-27）：`t.10jqka.com.cn/guba/{code}/` 返回 200 但 HTML 里只有
「暂时还没有帖子 / 帖子列表 start..end」占位，列表由 Vue+axios 注入；
`newcircle/post/getPostList/` 带 `fid=6` 返回 `errorCode:-1 未登录`，
不带 fid 返回 `-10001 无权限访问`。因此**公开不登录**场景下没有可直接复用的列表接口：

- 快路径：本地有头浏览器录制到 XHR 后，把接口路径写进 `QUANT_SOCIAL_THS_API_URL` 启用；
- 兜底路径：浏览器渲染后用选择器抽 DOM，选择器集中在 `DEFAULT_SELECTORS`，改版只改这里；
- cookie 预热：403/302 时用浏览器正常访问首页导出 cookie 注入 HTTP 会话，**不逆向 hexin-v**。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime

from bs4 import BeautifulSoup

from quant.core.logger import logger
from quant.data.social.base import (
    FetchOutcome,
    SocialPost,
    clean_text,
    parse_dt,
    posts_in_window,
)
from quant.data.social.transport import (
    BrowserTransport,
    HttpTransport,
    ParseError,
    RateLimiter,
    Transport,
    TransportError,
    error_kind_of,
)

DEFAULT_SELECTORS: dict[str, str] = {
    "item": "div.gb-post-item",
    "title": "a.gb-post-title",
    "author": "span.gb-post-author",
    "time": "span.gb-post-time",
    "view": "span.gb-post-view",
    "reply": "span.gb-post-reply",
}

_PREWARM_KINDS = frozenset({"blocked", "auth", "cookie_stale"})


def _code_of(symbol: str) -> str:
    return str(symbol).split(".", 1)[0]


def _int_or_none(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(re.sub(r"[^\d]", "", str(value)) or "0")
    except ValueError:
        return None


class ThsProvider:
    """同花顺个股吧采集。单域名 0.2 QPS，浏览器与 HTTP 共享同一限速。"""

    platform = "ths"
    name = "ths"

    def __init__(
        self,
        *,
        http: Transport | None = None,
        browser: Transport | None = None,
        api_url: str | None = None,
        qps: float = 0.2,
        timeout: float = 20.0,
        headless: bool = True,
        wait_selector: str | None = None,
        selectors: Mapping[str, str] | None = None,
        limiter: RateLimiter | None = None,
        base_url: str = "http://t.10jqka.com.cn",
        channel: str | None = "chrome",
    ) -> None:
        self.limiter = limiter or RateLimiter(qps)
        self.http: Transport = http or HttpTransport(qps=qps, timeout=timeout, limiter=self.limiter)
        self.browser: Transport = browser or BrowserTransport(
            headless=headless,
            qps=qps,
            timeout=timeout,
            wait_selector=wait_selector,
            limiter=self.limiter,
            channel=channel,
        )
        self.api_url = api_url
        self.selectors = {**DEFAULT_SELECTORS, **dict(selectors or {})}
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _guba_url(self, code: str, page: int) -> str:
        suffix = "" if page <= 1 else f"?page={page}"
        return f"{self.base_url}/guba/{code}/{suffix}"

    def _api_url(self, code: str, page: int) -> str:
        assert self.api_url is not None
        joiner = "&" if "?" in self.api_url else "?"
        return f"{self.api_url}{joiner}code={code}&page={page}"

    def _prewarm(self) -> None:
        """403 时用真实浏览器刷新 cookie，注入 HTTP 会话；失败只记日志，继续走兜底。"""
        try:
            prewarm = getattr(self.browser, "prewarm", None)
            cookies = (
                prewarm()
                if callable(prewarm)
                else getattr(self.browser, "session_cookies", lambda: {})()
            )
            setter = getattr(self.http, "set_cookies", None)
            if callable(setter) and isinstance(cookies, Mapping):
                setter(dict(cookies))
        except Exception as exc:  # noqa: BLE001 - 预热失败不能打断整批
            logger.warning("同花顺 cookie 预热失败：{}", exc)

    def _parse_json(self, raw: bytes, symbol: str) -> list[SocialPost]:
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"同花顺快路径不是 JSON：{exc}") from exc
        if payload.get("errorCode") not in (0, "0", None):
            raise ParseError(f"同花顺快路径返回错误：{payload.get('errorMsg')}")
        entries = ((payload.get("result") or {}).get("list")) or []
        posts: list[SocialPost] = []
        for entry in entries:
            post_id = str(entry.get("postId") or entry.get("id") or "").strip()
            author_id = str(entry.get("userId") or entry.get("uid") or "").strip()
            published = parse_dt(entry.get("createTime") or entry.get("time"))
            if not post_id or not author_id or published is None:
                continue
            posts.append(
                SocialPost(
                    platform=self.platform,
                    post_id=post_id,
                    author_id=author_id,
                    author_name=clean_text(entry.get("userName")) or author_id,
                    url=f"{self.base_url}/post/{post_id}",
                    published_at=published,
                    symbol=symbol,
                    title=clean_text(entry.get("title")),
                    view_count=_int_or_none(entry.get("viewNum")),
                    reply_count=_int_or_none(entry.get("replyNum")),
                    raw=dict(entry),
                )
            )
        return posts

    def _parse_dom(self, raw: bytes, symbol: str) -> list[SocialPost]:
        text = raw.decode("utf-8", errors="replace")
        soup = BeautifulSoup(text, "html.parser")
        nodes = soup.select(self.selectors["item"])
        if not nodes:
            # 合法的空吧会保留列表容器/占位文案；两者都没有说明页面结构变了，
            # 不能静默记 empty（否则日报会显示「无人讨论」，实际是被改版挡了）。
            if any(marker in text for marker in ("帖子列表", "暂时还没有帖子", "gb-post-list")):
                return []
            raise ParseError("帖子列表容器不存在（疑似改版或风控页）")
        posts: list[SocialPost] = []
        for node in nodes:
            post_id = str(node.get("data-post-id") or "").strip()
            author_id = str(node.get("data-author-id") or "").strip()
            title_node = node.select_one(self.selectors["title"])
            time_node = node.select_one(self.selectors["time"])
            published = parse_dt(time_node.get_text(strip=True) if time_node else None)
            if not post_id or not author_id or published is None or title_node is None:
                continue

            def text_of(key: str, current=node) -> str:
                found = current.select_one(self.selectors[key])
                return found.get_text(strip=True) if found else ""

            posts.append(
                SocialPost(
                    platform=self.platform,
                    post_id=post_id,
                    author_id=author_id,
                    author_name=clean_text(text_of("author")) or author_id,
                    url=str(title_node.get("href") or f"{self.base_url}/post/{post_id}"),
                    published_at=published,
                    symbol=symbol,
                    title=clean_text(title_node.get_text()),
                    view_count=_int_or_none(text_of("view")),
                    reply_count=_int_or_none(text_of("reply")),
                    raw={"html": str(node)[:2000]},
                )
            )
        return posts

    def _fetch_page(
        self, code: str, page: int, symbol: str
    ) -> tuple[list[SocialPost] | None, BaseException | None]:
        last: BaseException | None = None
        if self.api_url:
            for attempt in range(2):
                try:
                    return self._parse_json(self.http.get(self._api_url(code, page)), symbol), None
                except TransportError as exc:
                    last = exc
                    if exc.kind in _PREWARM_KINDS and attempt == 0:
                        self._prewarm()
                        continue
                    break
                except ParseError as exc:
                    last = exc
                    break
        try:
            raw = self.browser.get(self._guba_url(code, page), timeout=self.timeout)
            return self._parse_dom(raw, symbol), None
        except (TransportError, ParseError) as exc:
            logger.warning("同花顺 {} 第 {} 页失败（{}）：{}", code, page, error_kind_of(exc), exc)
            return None, last or exc

    def discover(
        self,
        symbol: str,
        *,
        pages: int = 3,
        since: datetime | None = None,
        until: datetime | None = None,
        known_post_ids: frozenset[str] = frozenset(),
    ) -> FetchOutcome:
        code = _code_of(symbol)
        collected: list[SocialPost] = []
        seen: set[str] = set()
        fetched_pages = 0
        for page in range(1, max(1, int(pages)) + 1):
            self.limiter.wait()
            posts, error = self._fetch_page(code, page, symbol)
            if error is not None:
                if not collected:
                    return FetchOutcome(
                        status="failed",
                        error=f"{type(error).__name__}: {error}",
                        error_kind=error_kind_of(error),
                        pages=fetched_pages,
                    )
                break
            assert posts is not None
            fetched_pages += 1
            fresh = [p for p in posts if p.post_id not in seen]
            for post in fresh:
                seen.add(post.post_id)
            fresh = posts_in_window(fresh, since=since, until=until)
            if not fresh:
                break
            new_posts = [p for p in fresh if p.post_id not in known_post_ids]
            collected.extend(new_posts)
            if not new_posts:
                break
        collected.sort(key=lambda post: post.published_at, reverse=True)
        if not collected:
            return FetchOutcome(status="empty", pages=fetched_pages)
        return FetchOutcome(status="ok", items=tuple(collected), pages=fetched_pages)


__all__ = ["DEFAULT_SELECTORS", "ThsProvider"]
