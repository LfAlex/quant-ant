"""同花顺社区适配器（票 70）：公开热榜 JSON 优先，浏览器 DOM 兜底。

实测（2026-11-28）：`t.10jqka.com.cn/m/guba/{code}/` 的列表由 Vue 注入，但公开接口可直连：

- `c.10jqka.com.cn/lgt/cache/open/api/forum/v2/index?code=&source=stock`：社区元信息
  （market_id、相关社区话题、社区投票、情绪指标）；
- `.../forum/content/v1/hot_feed?code=&marketId=`：该股热榜（单页最多 15 条，
  每条内嵌 3 条预览评论）；
- `.../content/open/api/comment/v3/list?resourceId=&bizType=1&page&limit=`：
  帖子完整评论（前 N 帖拉取）。

`forum/content/v1/recent` 匿名访问恒返回空数组，因此最新列表仍走浏览器 DOM 兜底；
热榜/评论/话题只走公开接口，失败时整段回落到 DOM。评论接口无结果时用热榜内嵌预览兜底。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date, datetime

from bs4 import BeautifulSoup

from quant.core.logger import logger
from quant.data.social.base import (
    SHANGHAI,
    AuthorMeta,
    FetchOutcome,
    PostDetail,
    PostStockRef,
    SocialComment,
    SocialPost,
    SocialTopic,
    StockRank,
    clean_text,
    derive_title,
    parse_dt,
    posts_in_window,
    ticker_to_symbol,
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

# 同花顺公开热榜（无需登录）：请求需带 eq 页面 Referer，否则 403。
THS_HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
THS_HOT_HEADERS = {
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://eq.10jqka.com.cn/",
}

# 个股吧公开接口（2026-11-28 实测匿名可用）。
THS_API_BASE = "https://c.10jqka.com.cn"
THS_FORUM_INDEX_URL = f"{THS_API_BASE}/lgt/cache/open/api/forum/v2/index"
THS_HOT_FEED_URL = f"{THS_API_BASE}/lgt/post/open/api/forum/content/v1/hot_feed"
THS_COMMENT_LIST_URL = f"{THS_API_BASE}/lgt/content/open/api/comment/v3/list"
# 个人主页动态（票 72）：页面为 Vue 单页应用，但匿名 POST 该接口即可拿到最近 10 条。
THS_TIMELINE_URL = f"{THS_API_BASE}/user_center/open/api/content/v2/get_by_uid"
THS_USER_INFO_URL = f"{THS_API_BASE}/user_center/open/api/user/v1/get_info"
# 帖子详情：带作者 user_code。数字作者 ID 查不了资料/动态，只能借帖子反查。
THS_POST_INFO_URL = f"{THS_API_BASE}/lgt/post/open/api/post/info/get"
THS_API_HEADERS = {
    "Accept": "application/json,text/plain,*/*",
    "Referer": "https://t.10jqka.com.cn/",
}
# 同花顺市场号：接口会返回权威值，这里只做首页失败时的兜底。
_MARKET_FALLBACK = {"SH": "17", "SZ": "33", "BJ": "151"}

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img[^>]*>", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_IMG_TITLE_RE = re.compile(r"""\btitle\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_USER_CODE_RE = re.compile(r"user_code=([0-9A-Za-z]+)")
_CONTENT_ID_RE = re.compile(r"contentId=([0-9A-Za-z]+)", re.IGNORECASE)
# 热榜里 author.jump_url 带的是 user_code；个人主页用 user_code 才能定位到作者。
THS_USER_PAGE = "https://c.10jqka.com.cn/lgt/user_page/?user_code={code}#/"
# 社区个人主页。注意 `t.10jqka.com.cn/{uid}/` 是「同顺号-创作平台」，不是博客主页。
THS_USER_HOME = "https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid={uid}"


def _user_code_of(value: str | None) -> str | None:
    match = _USER_CODE_RE.search(str(value or ""))
    return match.group(1) if match else None


def _looks_like_user_code(value: str) -> bool:
    """作者 ID 是 9 位数字；user_code 是带字母的 21 位短码。"""
    return len(value) >= 16 and any(char.isalpha() for char in value)


def _content_id_of(value: str | None) -> str | None:
    """帖子详情接口要的是 URL 里的 contentId，不是帖子里的数字 id。"""
    text = str(value or "").strip()
    match = _CONTENT_ID_RE.search(text)
    if match:
        return match.group(1)
    return text if text and not text.isdigit() else None


def _author_profile_url(author: Mapping) -> str | None:
    code = _user_code_of(str(author.get("jump_url") or ""))
    if code:
        return THS_USER_PAGE.format(code=code)
    jump = str(author.get("jump_url") or "").strip()
    return jump if jump.startswith("http") else None


def _code_of(symbol: str) -> str:
    return str(symbol).split(".", 1)[0]


def _market_fallback(symbol: str) -> str:
    return _MARKET_FALLBACK.get(str(symbol).rsplit(".", 1)[-1].upper(), "17")


def _epoch_dt(value: object, *, scale: int) -> datetime | None:
    """接口时间戳是毫秒（帖子）或秒（评论）；不猜，按调用点显式给 scale。"""
    try:
        stamp = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp / scale, tz=SHANGHAI)


def _emoji_as_text(match: re.Match[str]) -> str:
    """表情也是 `<img>`，剥标签会丢字；用 title 还原成 `[色]` 这样的文本。"""
    title = _IMG_TITLE_RE.search(match.group(0))
    return f" {title.group(1)} " if title else ""


def _emojis_to_text(text: str) -> str:
    return re.sub(
        r'<img[^>]*class\s*=\s*["\'][^"\']*emojiface[^"\']*["\'][^>]*>',
        _emoji_as_text,
        text,
        flags=re.IGNORECASE,
    )


def _body_and_title(raw: object) -> tuple[str, str]:
    """正文有 `<br />` 分段：先还原表情、换行再剥标签；标题跳过股票标签行。"""
    body = clean_text(_BR_RE.sub("\n", _emojis_to_text(str(raw or ""))))
    return body, derive_title(body)


def _content_images(raw: object) -> tuple[str, ...]:
    """帖子正文里的真实图片；表情图（emojiface）不进图片列表。"""
    urls: list[str] = []
    for tag in _IMG_TAG_RE.findall(str(raw or "")):
        if "emojiface" in tag.lower():
            continue
        found = _IMG_SRC_RE.search(tag)
        if not found:
            continue
        url = found.group(1).strip()
        if url.startswith("//"):
            url = f"https:{url}"
        elif url.startswith("http://"):
            url = f"https://{url[7:]}"
        if url.startswith("https://") and url not in urls:
            urls.append(url)
    return tuple(urls)


def _attached_images(raw: object) -> tuple[str, ...]:
    """时间线接口的 `image.urls` 是独立字段；统一补全协议后去重。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    urls: list[str] = []
    for value in raw:
        text = str(value or "").strip()
        if text.startswith("//"):
            text = f"https:{text}"
        elif text.startswith("http://"):
            text = f"https://{text[7:]}"
        if text.startswith("https://") and text not in urls:
            urls.append(text)
    return tuple(urls)


_HX_STOCK_RE = re.compile(r"<span[^>]*data-hx-tag=\"stock\"[^>]*>", re.IGNORECASE)
_HX_CODE_RE = re.compile(r"""data-code\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_HX_NAME_RE = re.compile(r"""data-name\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_P_RE = re.compile(r"</p\s*>", re.IGNORECASE)


def _th_detail_stocks(content: str) -> tuple[PostStockRef, ...]:
    """正文里的平台原生股票标签 `data-hx-tag="stock"`，属最高置信来源。"""
    stocks: list[PostStockRef] = []
    seen: set[str] = set()
    for tag in _HX_STOCK_RE.findall(content):
        code = _HX_CODE_RE.search(tag)
        name = _HX_NAME_RE.search(tag)
        symbol = ticker_to_symbol(code.group(1)) if code else None
        label = clean_text(name.group(1)) if name else ""
        key = symbol or label
        if not key or key in seen:
            continue
        seen.add(key)
        stocks.append(PostStockRef(symbol=symbol, name=label, source="attr"))
    return tuple(stocks)


def _th_plain_body(content: str) -> str:
    text = _BR_RE.sub("\n", str(content or ""))
    text = _P_RE.sub("\n", text)
    lines = [line.strip() for line in clean_text(text).splitlines()]
    return "\n".join(line for line in lines if line)


def _int_or_none(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(re.sub(r"[^\d]", "", str(value)) or "0")
    except ValueError:
        return None


def _float_or_none(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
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
        comment_posts: int = 3,
        comment_limit: int = 10,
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
        self.comment_posts = max(0, int(comment_posts))
        self.comment_limit = min(50, max(1, int(comment_limit)))
        self._forum_cache: dict[str, dict] = {}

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

    def post_detail(self, post_id: str, *, url: str | None = None) -> PostDetail:
        """正文详情：公开 `post/info/get` 接口直出完整 HTML 正文与股票标签。"""
        content_id = _content_id_of(url) or _content_id_of(post_id)
        if not content_id:
            raise ParseError("同花顺帖子缺少 contentId，无法补采正文")
        referer = str(url or "").strip() or f"{self.base_url}/post/{content_id}"
        payload = self._get_json(
            THS_POST_INFO_URL, referer=referer, params={"content_id": content_id}
        )
        data = payload.get("data")
        post = data.get("post") if isinstance(data, Mapping) else None
        if not isinstance(post, Mapping):
            raise ParseError("同花顺帖子详情缺少 post 对象")
        html = str(post.get("content") or "")
        body = _th_plain_body(html)
        if not body:
            raise ParseError("同花顺帖子详情正文为空")
        return PostDetail(
            platform=self.platform,
            post_id=str(post_id),
            body=body,
            title=derive_title(body),
            images=_content_images(html),
            stocks=_th_detail_stocks(html),
            raw={
                "url": referer,
                "content_id": content_id,
                "post": dict(post),
            },
        )

    def rank_stocks(self, board: str, rank_date: date) -> list[StockRank]:
        """公开热榜：小时榜 / 日榜各 100 只，带热度值、涨跌幅、排名变化与题材标签。"""
        period = {"hot_hour": "hour", "hot_day": "day"}.get(str(board))
        if period is None:
            raise ValueError(f"同花顺未知榜单口径：{board}")
        self.limiter.wait()
        url = f"{THS_HOT_URL}?stock_type=a&type={period}&list_type=normal"
        raw = self.http.get(url, headers=THS_HOT_HEADERS, timeout=self.timeout)
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"同花顺热榜不是 JSON：{exc}") from exc
        # status_code=0 表示成功；不能用 `or`，否则 0 会被当成缺失值。
        if payload.get("status_code") not in (0, "0", None):
            raise ParseError(f"同花顺热榜返回错误：{str(payload.get('status_msg'))[:120]}")
        entries = ((payload.get("data") or {}).get("stock_list")) or []
        if not isinstance(entries, list):
            raise ParseError("同花顺热榜 stock_list 不是数组")
        ranks: list[StockRank] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            symbol = ticker_to_symbol(str(entry.get("code") or ""))
            if not symbol:
                continue
            tag = value if isinstance(value := entry.get("tag"), Mapping) else {}
            concepts = tuple(str(c) for c in (tag.get("concept_tag") or []) if c)
            ranks.append(
                StockRank(
                    platform=self.platform,
                    board=board,
                    rank_date=rank_date,
                    symbol=symbol,
                    name=clean_text(entry.get("name")) or symbol[:6],
                    rank=int(entry.get("order") or 0),
                    heat=_float_or_none(entry.get("rate")),
                    change_pct=_float_or_none(entry.get("rise_and_fall")),
                    rank_change=_int_or_none(entry.get("hot_rank_chg")),
                    concepts=concepts,
                    extra={
                        "market": entry.get("market"),
                        "topic": entry.get("topic"),
                        "popularity_tag": tag.get("popularity_tag"),
                        "analyse": str(entry.get("analyse") or "")[:500],
                    },
                )
            )
        return ranks

    def _get_json(self, url: str, *, referer: str, params: Mapping[str, object] | None = None):
        """公开接口统一走限速 + 专用 Referer；返回解析后的 dict。"""
        self.limiter.wait()
        joiner = "&" if "?" in url else "?"
        query = "&".join(f"{key}={value}" for key, value in (params or {}).items())
        target = f"{url}{joiner}{query}" if query else url
        raw = self.http.get(
            target,
            headers={**THS_API_HEADERS, "Referer": referer},
            timeout=self.timeout,
        )
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"同花顺接口不是 JSON：{exc}") from exc
        if not isinstance(payload, Mapping):
            raise ParseError("同花顺接口返回不是对象")
        return payload

    def _forum_index(self, code: str) -> dict:
        """社区元信息：market_id、相关社区、投票、情绪指标；按股票进程内缓存。"""
        cached = self._forum_cache.get(code)
        if cached is not None:
            return cached
        payload = self._get_json(
            THS_FORUM_INDEX_URL,
            referer=f"{self.base_url}/m/guba/{code}/",
            params={"code": code, "source": "stock"},
        )
        if payload.get("status_code") not in (0, "0", None):
            raise ParseError(f"同花顺社区首页返回错误：{str(payload.get('status_msg'))[:120]}")
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise ParseError("同花顺社区首页缺少 data")
        self._forum_cache[code] = dict(data)
        return dict(data)

    def _hot_posts(
        self, code: str, meta: Mapping, symbol: str
    ) -> tuple[list[SocialPost], dict[str, list[SocialComment]]]:
        market_id = str((meta.get("forum") or {}).get("market_id") or _market_fallback(symbol))
        payload = self._get_json(
            THS_HOT_FEED_URL,
            referer=f"{self.base_url}/m/guba/{code}/",
            params={
                "code": code,
                "marketId": market_id,
                "page": 1,
                "pageSize": 15,
                "sort": "hot",
            },
        )
        if payload.get("status_code") not in (0, "0", None):
            raise ParseError(f"同花顺热榜返回错误：{str(payload.get('status_msg'))[:120]}")
        feed = ((payload.get("data") or {}).get("feed")) or []
        if not isinstance(feed, list):
            raise ParseError("同花顺热榜 feed 不是数组")
        posts: list[SocialPost] = []
        previews: dict[str, list[SocialComment]] = {}
        for position, entry in enumerate(feed, start=1):
            if not isinstance(entry, Mapping):
                continue
            info = value if isinstance(value := entry.get("info"), Mapping) else {}
            author = value if isinstance(value := entry.get("author"), Mapping) else {}
            stat = value if isinstance(value := entry.get("stat"), Mapping) else {}
            abstract = value if isinstance(value := entry.get("abstract"), Mapping) else {}
            post_id = str(info.get("id") or "").strip()
            author_id = str(author.get("id") or "").strip()
            published = _epoch_dt(info.get("ctime"), scale=1000)
            if not post_id or not author_id or published is None:
                continue
            body, fallback_title = _body_and_title(abstract.get("content"))
            explicit = value if isinstance(value := entry.get("title"), Mapping) else {}
            title = clean_text(explicit.get("content")) or fallback_title
            posts.append(
                SocialPost(
                    platform=self.platform,
                    post_id=post_id,
                    author_id=author_id,
                    author_name=clean_text(author.get("name")) or author_id,
                    author_profile_url=_author_profile_url(author),
                    url=str(
                        info.get("jump_url")
                        or info.get("client_url")
                        or f"{self.base_url}/post/{post_id}"
                    ),
                    published_at=published,
                    symbol=symbol,
                    title=title or None,
                    body=body or None,
                    images=_content_images(abstract.get("content")),
                    reply_count=_int_or_none(stat.get("comment_num")),
                    useful_count=_int_or_none(stat.get("like_num")),
                    hot_rank=position,
                    raw={
                        "info": info,
                        "stat": stat,
                        "tag": entry.get("tag"),
                        "author": author,
                        "title": explicit or None,
                        "abstract": abstract,
                    },
                )
            )
            preview = self._preview_comments(post_id, entry.get("comment"))
            if preview:
                previews[post_id] = preview
        return posts, previews

    def _preview_comments(self, post_id: str, raw: object) -> list[SocialComment]:
        """热榜里内嵌的 3 条预览评论：没有平台 ID 与时间，按内容指纹去重。"""
        if not isinstance(raw, Mapping):
            return []
        comments: list[SocialComment] = []
        for entry in raw.get("comments") or []:
            if not isinstance(entry, Mapping):
                continue
            author_id = str(entry.get("uid") or "").strip()
            text = _BR_RE.sub("\n", str(entry.get("content") or ""))
            content = clean_text(text)
            if not author_id or not content:
                continue
            comments.append(
                SocialComment(
                    platform=self.platform,
                    post_id=post_id,
                    author_id=author_id,
                    author_name=clean_text(entry.get("nickname") or ""),
                    content=content,
                    raw={"preview": True, "url": entry.get("url"), "tag": entry.get("tag")},
                )
            )
        return comments

    def _topics(self, meta: Mapping, symbol: str, topic_date: date) -> list[SocialTopic]:
        """社区首页里的相关社区、投票与情绪指标，都落成话题快照。"""
        topics: list[SocialTopic] = []
        configs = meta.get("function_configs") or {}
        scenes = configs.get("related_scenes") if isinstance(configs, Mapping) else None
        for scene in scenes or []:
            if not isinstance(scene, Mapping):
                continue
            topics.append(
                SocialTopic(
                    platform=self.platform,
                    symbol=symbol,
                    topic_date=topic_date,
                    topic_type="scene",
                    title=str(scene.get("scene_name") or ""),
                    talk_num=_int_or_none(scene.get("talk_num")),
                    jump_url=f"{self.base_url}/m/guba/{_code_of(symbol)}/",
                    extra={
                        "scene_code": scene.get("scene_code"),
                        "scene_market": scene.get("scene_market"),
                    },
                )
            )
        components = meta.get("components") or {}
        tab_configs = components.get("tab_configs") if isinstance(components, Mapping) else None
        for tab in tab_configs or []:
            for component in (tab or {}).get("components") or []:
                vote = ((component or {}).get("data") or {}).get("vote_detail")
                if not isinstance(vote, Mapping):
                    continue
                topics.append(
                    SocialTopic(
                        platform=self.platform,
                        symbol=symbol,
                        topic_date=topic_date,
                        topic_type="vote",
                        title=str(vote.get("title") or ""),
                        talk_num=_int_or_none(vote.get("total_count")),
                        extra={
                            "options": [
                                {
                                    "content": option.get("content"),
                                    "votes": option.get("vote_count"),
                                }
                                for option in vote.get("option_list") or []
                                if isinstance(option, Mapping)
                            ]
                        },
                    )
                )
        sentiment = meta.get("sentiment_indicators")
        if isinstance(sentiment, Mapping) and sentiment:
            topics.append(
                SocialTopic(
                    platform=self.platform,
                    symbol=symbol,
                    topic_date=topic_date,
                    topic_type="sentiment",
                    title="社区情绪指标",
                    extra={
                        "bull_strength": sentiment.get("bull_strength"),
                        "rank_delta": sentiment.get("rank_delta"),
                        "rank_change_ratio": sentiment.get("rank_change_ratio"),
                        "jump_url": sentiment.get("jump_url"),
                    },
                )
            )
        return [topic for topic in topics if topic.title]

    def _comments_of(self, post_id: str) -> list[SocialComment]:
        """评论按热度接口取第一页；单帖失败只记日志，不打断整批。"""
        try:
            payload = self._get_json(
                THS_COMMENT_LIST_URL,
                referer=f"{self.base_url}/m/post/discussDetail/?contentId={post_id}",
                params={
                    "resourceId": post_id,
                    "bizType": 1,
                    "page": 1,
                    "limit": self.comment_limit,
                    "queryType": 1,
                    "cid": 0,
                    "originalId": 0,
                },
            )
        except (TransportError, ParseError) as exc:
            logger.warning("同花顺评论 {} 拉取失败（{}）：{}", post_id, error_kind_of(exc), exc)
            return []
        if payload.get("status_code") not in (0, "0", None):
            logger.warning("同花顺评论 {} 返回错误：{}", post_id, payload.get("status_msg"))
            return []
        entries = ((payload.get("data") or {}).get("comments")) or []
        comments: list[SocialComment] = []
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            user = value if isinstance(value := entry.get("from_user"), Mapping) else {}
            author_id = str(user.get("uid") or entry.get("uid") or "").strip()
            content = str(entry.get("content") or "")
            if not author_id or not clean_text(content):
                continue
            comment_id = str(entry.get("id") or "").strip() or None
            comments.append(
                SocialComment(
                    platform=self.platform,
                    post_id=post_id,
                    comment_key=comment_id or "",
                    comment_id=comment_id,
                    root_id=str(entry.get("root_id") or "") or None,
                    author_id=author_id,
                    author_name=clean_text(user.get("nickname") or ""),
                    content=content,
                    published_at=_epoch_dt(entry.get("ctime"), scale=1),
                    reply_count=_int_or_none(entry.get("reply_num")),
                    like_count=_int_or_none(entry.get("like_num")),
                    is_author_reply=bool(user.get("is_article_author")),
                    raw={
                        "in_reply_to_uid": entry.get("in_reply_to_uid"),
                        "comment_tag": entry.get("comment_tag"),
                    },
                )
            )
        return comments

    def _post_json(self, url: str, payload: Mapping[str, object], *, referer: str) -> dict:
        poster = getattr(self.http, "post_json", None)
        if not callable(poster):
            raise TransportError("HTTP 通道不支持 JSON POST", kind="network")
        raw = poster(
            url,
            payload,
            headers={**THS_API_HEADERS, "Referer": referer},
            timeout=self.timeout,
        )
        if not isinstance(raw, (bytes, bytearray)):
            raise ParseError("同花顺接口响应格式异常")
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise ParseError(f"同花顺接口不是 JSON：{exc}") from exc
        if not isinstance(data, Mapping):
            raise ParseError("同花顺接口返回不是对象")
        if data.get("status_code") not in (0, "0", None):
            raise ParseError(f"同花顺接口返回错误：{str(data.get('status_msg'))[:120]}")
        return dict(data)

    def resolve_user_code(
        self,
        author_id: str,
        post_id: str | None = None,
        post_url: str | None = None,
    ) -> str | None:
        """数字作者 ID 查不了资料/动态；借任意一条帖子反查 user_code。

        帖子详情接口的 `post.user.mobile_user_home_page` 同时带数字 uid 与 user_code，
        是唯一公开的映射来源。接口的 `content_id` 参数要帖子 URL 里的短码
        （`contentId=1f9...`），帖子内的数字 id 会返回「帖子不存在」。
        """
        author = str(author_id).strip()
        if _looks_like_user_code(author):
            return author
        content_id = _content_id_of(post_url) or _content_id_of(post_id)
        if not content_id:
            return None
        payload = self._get_json(
            THS_POST_INFO_URL,
            referer=str(post_url or "").strip() or f"{self.base_url}/post/{content_id}",
            params={"content_id": content_id},
        )
        data = payload.get("data")
        post = data.get("post") if isinstance(data, Mapping) else None
        user = post.get("user") if isinstance(post, Mapping) else None
        if not isinstance(user, Mapping):
            return None
        for key in ("mobile_user_home_page", "home_page", "jump_url"):
            code = _user_code_of(str(user.get(key) or ""))
            if code:
                return code
        return None

    def author_meta(
        self,
        author_id: str,
        *,
        profile_url: str | None = None,
    ) -> AuthorMeta | None:
        """主页资料：昵称、粉丝数、文章数。

        数字作者 ID 直接按 `uid` 查资料接口，一个请求覆盖全部作者；
        社区主页用 userid 路径，`t.10jqka.com.cn/{uid}/` 是「同顺号-创作平台」。
        """
        author = str(author_id).strip()
        if author.isdigit():
            payload = self._get_json(
                THS_USER_INFO_URL,
                referer=THS_USER_HOME.format(uid=author),
                params={"is_audit": "true", "uid": author},
            )
            data = payload.get("data")
            if isinstance(data, Mapping):
                fans = _int_or_none(data.get("fans_count"))
                if fans is not None:
                    code = _user_code_of(profile_url)
                    page = (
                        THS_USER_PAGE.format(code=code)
                        if code
                        else THS_USER_HOME.format(uid=author)
                    )
                    return AuthorMeta(
                        platform=self.platform,
                        author_id=author,
                        name=clean_text(data.get("nickname")) or author,
                        fans=fans,
                        posts=_int_or_none(data.get("post_count")),
                        source="profile",
                        profile_url=page,
                    )
        code = _user_code_of(profile_url) or self.resolve_user_code(author)
        if not code:
            return None
        payload = self._get_json(
            THS_USER_INFO_URL,
            referer=THS_USER_PAGE.format(code=code),
            params={"is_audit": "true", "user_code": code},
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return None
        fans = _int_or_none(data.get("fans_count"))
        if fans is None:
            return None
        return AuthorMeta(
            platform=self.platform,
            author_id=author,
            name=clean_text(data.get("nickname")) or author,
            fans=fans,
            posts=_int_or_none(data.get("post_count")),
            source="profile",
            profile_url=THS_USER_PAGE.format(code=code),
        )

    def _timeline_post(
        self, entry: Mapping, *, author_id: str, author_name: str, profile_url: str
    ) -> SocialPost | None:
        info = value if isinstance(value := entry.get("info"), Mapping) else {}
        abstract = value if isinstance(value := entry.get("abstract"), Mapping) else {}
        stat = value if isinstance(value := entry.get("stat"), Mapping) else {}
        image = value if isinstance(value := entry.get("image"), Mapping) else {}
        tag = value if isinstance(value := entry.get("tag"), Mapping) else {}
        post_id = str(info.get("id") or "").strip()
        published = _epoch_dt(info.get("ctime"), scale=1000)
        if not post_id or published is None:
            return None
        body, fallback_title = _body_and_title(abstract.get("content"))
        images = list(_content_images(abstract.get("content")))
        for url in _attached_images(image.get("urls")):
            if url not in images:
                images.append(url)
        symbol = None
        for item in tag.get("tags") or []:
            if not isinstance(item, Mapping) or item.get("type") != "stock":
                continue
            symbol = ticker_to_symbol(str(item.get("code") or "")) or None
            if symbol:
                break
        return SocialPost(
            platform=self.platform,
            post_id=post_id,
            author_id=author_id,
            author_name=author_name,
            author_profile_url=profile_url,
            url=str(
                info.get("pc_jump_url") or info.get("jump_url") or f"{self.base_url}/post/{post_id}"
            ),
            published_at=published,
            symbol=symbol,
            title=fallback_title or None,
            body=body or None,
            images=tuple(images),
            reply_count=_int_or_none(stat.get("comment_num")),
            useful_count=_int_or_none(stat.get("like_num")),
            raw={"info": info, "stat": stat, "tag": tag, "abstract": abstract, "image": image},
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
        """博主发言监听：主页动态接口单次返回最近 10 条，不翻页。

        `author_id` 是帖子里的作者数字 ID；主页接口要 `user_code`，优先从
        `profile_url` 提取，缺失时借帖子的 `post_url`/`post_id` 反查。
        """
        author = str(author_id).strip()
        code = _user_code_of(profile_url) or self.resolve_user_code(author, post_id, post_url)
        if not code:
            raise ParseError("同花顺作者缺少 user_code，且没有可反查的帖子")
        page_url = THS_USER_PAGE.format(code=code)
        # 监听是高频巡检，只打一个动态接口；粉丝数交给周频快照，避免每轮翻倍请求。
        payload = self._post_json(THS_TIMELINE_URL, {"user_code": code}, referer=page_url)
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise ParseError("同花顺动态缺少 data")
        entries = data.get("contents") or []
        if not isinstance(entries, list):
            raise ParseError("同花顺动态 contents 不是数组")
        name = author_name or author
        posts: list[SocialPost] = []
        seen: set[str] = set()
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            post = self._timeline_post(
                entry, author_id=author, author_name=name, profile_url=page_url
            )
            if post is None or post.post_id in seen:
                continue
            seen.add(post.post_id)
            posts.append(post)
        posts = posts_in_window(posts, since=since, until=until)
        posts.sort(key=lambda post: post.published_at, reverse=True)
        authors = (
            AuthorMeta(
                platform=self.platform,
                author_id=author,
                name=name,
                source="profile",
                profile_url=page_url,
            ),
        )
        return FetchOutcome(
            status="ok" if posts else "empty",
            items=tuple(posts),
            pages=1,
            authors=authors,
        )

    def _discover_hot(
        self,
        symbol: str,
        *,
        since: datetime | None,
        until: datetime | None,
        known_post_ids: frozenset[str],
    ) -> FetchOutcome:
        code = _code_of(symbol)
        meta = self._forum_index(code)
        hot, previews = self._hot_posts(code, meta, symbol)
        topic_date = datetime.now(SHANGHAI).date()
        topics = self._topics(meta, symbol, topic_date)
        # 作者资料跟帖子是否已入库无关：即使没有新帖也要刷新主页地址（user_code）。
        author_meta: dict[str, AuthorMeta] = {}
        for post in hot:
            current = author_meta.get(post.author_id)
            if current is not None and (current.profile_url or not post.author_profile_url):
                continue
            author_meta[post.author_id] = AuthorMeta(
                platform=self.platform,
                author_id=post.author_id,
                name=post.author_name,
                profile_url=post.author_profile_url,
                source="feed",
            )
        authors = tuple(author_meta.values())
        fresh = posts_in_window(hot, since=since, until=until)
        collected = [post for post in fresh if post.post_id not in known_post_ids]
        collected.sort(key=lambda post: post.published_at, reverse=True)
        # 前 N 帖拉完整评论页；其它帖（以及评论接口无结果时）用热榜内嵌的预览评论兜底。
        comments: list[SocialComment] = []
        for index, post in enumerate(fresh):
            fetched = self._comments_of(post.post_id) if index < self.comment_posts else []
            for comment in fetched or previews.get(post.post_id, []):
                if comment.published_at is not None and (
                    (since is not None and comment.published_at < since)
                    or (until is not None and comment.published_at > until)
                ):
                    continue
                comments.append(comment)
        if not collected:
            return FetchOutcome(
                status="empty",
                pages=1,
                comments=tuple(comments),
                topics=tuple(topics),
                authors=authors,
            )
        return FetchOutcome(
            status="ok",
            items=tuple(collected),
            pages=1,
            comments=tuple(comments),
            topics=tuple(topics),
            authors=authors,
        )

    def _discover_dom(
        self,
        symbol: str,
        *,
        pages: int,
        since: datetime | None,
        until: datetime | None,
        known_post_ids: frozenset[str],
        last_error: BaseException | None = None,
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
                    cause = error or last_error
                    return FetchOutcome(
                        status="failed",
                        error=f"{type(cause).__name__}: {cause}",
                        error_kind=error_kind_of(cause),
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

    def discover(
        self,
        symbol: str,
        *,
        pages: int = 3,
        since: datetime | None = None,
        until: datetime | None = None,
        known_post_ids: frozenset[str] = frozenset(),
    ) -> FetchOutcome:
        if self.api_url:
            # 自定义快路径（本地录制 XHR 时使用）：保持旧行为，失败回落 DOM。
            return self._discover_dom(
                symbol,
                pages=pages,
                since=since,
                until=until,
                known_post_ids=known_post_ids,
            )
        try:
            return self._discover_hot(
                symbol, since=since, until=until, known_post_ids=known_post_ids
            )
        except (TransportError, ParseError) as exc:
            logger.warning(
                "同花顺 {} 公开热榜失败（{}），回落浏览器：{}",
                symbol,
                error_kind_of(exc),
                exc,
            )
            return self._discover_dom(
                symbol,
                pages=pages,
                since=since,
                until=until,
                known_post_ids=known_post_ids,
                last_error=exc,
            )


__all__ = ["DEFAULT_SELECTORS", "ThsProvider"]
