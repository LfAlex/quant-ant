"""多源新闻/公告抓取（票 62）：SerpAPI / SearXNG / 博查 / Tavily。

原则：
- 默认全关，key/base URL 只读配置，不落库、不进日志。
- HTTP 用 urllib，5s 超时；解析失败返回 `FetchOutcome(status="failed")`，不向调用方抛异常。
- 解析出的条目在本地再按 `[since, until]` 过滤一遍，PIT 不依赖 provider 的 time_range。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

from quant.core.logger import logger
from quant.data.news.base import SHANGHAI, FetchOutcome, NewsItem


class Transport(Protocol):
    def get(
        self, url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 5.0
    ) -> bytes: ...

    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: Mapping[str, str] | None = None,
        timeout: float = 5.0,
    ) -> bytes: ...


class UrllibTransport:
    """最小 HTTP 通道；测试注入录制响应体时替换本类即可（不需要 MagicMock）。"""

    def get(
        self, url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 5.0
    ) -> bytes:
        request = Request(url, headers=dict(headers or {}), method="GET")
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - 仅访问配置的固定域名
            return response.read()

    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: Mapping[str, str] | None = None,
        timeout: float = 5.0,
    ) -> bytes:
        request = Request(url, data=body, headers=dict(headers or {}), method="POST")
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - 仅访问配置的固定域名
            return response.read()


class NewsProvider(Protocol):
    name: str

    @property
    def configured(self) -> bool: ...

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome: ...


def _query(symbol: str | None, name: str | None) -> str:
    if symbol and name:
        return f"{name} 最新消息 公告"
    if symbol:
        return f"{symbol} 最新消息 公告"
    return "A股 市场 最新消息"


def _parse_dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    stamp = pd.to_datetime(str(value), errors="coerce")
    if pd.isna(stamp):
        return None
    result = stamp.to_pydatetime()
    if result.tzinfo is None:
        result = result.replace(tzinfo=SHANGHAI)
    return result.astimezone(SHANGHAI)


def _kind_of(title: str) -> str:
    if any(word in title for word in ("公告", "通知", "决议", "报告", "披露")):
        return "announcement"
    return "news"


class _BaseProvider:
    name = ""

    def __init__(self, transport: Transport | None = None, timeout: float = 5.0) -> None:
        self.transport = transport or UrllibTransport()
        self.timeout = timeout

    def _get_json(self, url: str, headers: Mapping[str, str] | None = None) -> Any:
        raw = self.transport.get(url, headers=headers, timeout=self.timeout)
        return json.loads(raw.decode("utf-8"))

    def _post_json(
        self,
        url: str,
        payload: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged = {"Content-Type": "application/json"}
        merged.update(dict(headers or {}))
        raw = self.transport.post(url, body=body, headers=merged, timeout=self.timeout)
        return json.loads(raw.decode("utf-8"))

    def _finish(
        self,
        entries: Sequence[Mapping[str, Any]],
        *,
        symbol: str | None,
        since: datetime,
        until: datetime,
        limit: int,
    ) -> FetchOutcome:
        items: list[NewsItem] = []
        for entry in entries:
            try:
                item = self._item(entry, symbol=symbol)
            except (KeyError, TypeError, ValueError) as exc:
                logger.debug("{} 跳过一条无法解析的新闻：{}", self.name, exc)
                continue
            if item is None:
                continue
            if item.published_at < since or item.published_at > until:
                continue
            items.append(item)
        if not items:
            return FetchOutcome(status="empty")
        items.sort(key=lambda item: item.published_at, reverse=True)
        return FetchOutcome(status="ok", items=tuple(items[: max(1, int(limit))]))

    def _item(self, entry: Mapping[str, Any], *, symbol: str | None) -> NewsItem | None:
        raise NotImplementedError


class SerpApiProvider(_BaseProvider):
    name = "serpapi"

    def __init__(
        self,
        api_key: str,
        *,
        transport: Transport | None = None,
        timeout: float = 5.0,
        base_url: str = "https://serpapi.com/search.json",
    ) -> None:
        super().__init__(transport, timeout)
        self.api_key = api_key
        self.base_url = base_url

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome:
        query = "A股 市场 最新消息" if not symbol else _query(symbol, name)
        params = {
            "engine": "google_news",
            "q": query,
            "hl": "zh-cn",
            "gl": "cn",
            "api_key": self.api_key,
        }
        try:
            payload = self._get_json(f"{self.base_url}?{urlencode(params)}")
            entries = payload.get("news_results") or []
        except Exception as exc:  # noqa: BLE001 - 单源失败只记 failed
            return FetchOutcome(status="failed", error=f"{type(exc).__name__}: {exc}")
        return self._finish(entries, symbol=symbol, since=since, until=until, limit=limit)

    def _item(self, entry: Mapping[str, Any], *, symbol: str | None) -> NewsItem | None:
        title = entry.get("title")
        published = _parse_dt(entry.get("date"))
        if not title or published is None:
            return None
        source = entry.get("source")
        if isinstance(source, Mapping):
            source = source.get("name")
        return NewsItem(
            symbol=symbol,
            kind=_kind_of(str(title)),
            provider=self.name,
            title=str(title),
            published_at=published,
            source=str(source) if source else None,
            summary=entry.get("snippet"),
            url=entry.get("link"),
            raw=dict(entry),
        )


class SearXngProvider(_BaseProvider):
    name = "searxng"

    def __init__(
        self,
        base_url: str,
        *,
        transport: Transport | None = None,
        timeout: float = 5.0,
    ) -> None:
        super().__init__(transport, timeout)
        self.base_url = base_url.rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome:
        params = {
            "q": _query(symbol, name),
            "format": "json",
            "categories": "news",
            "time_range": "day",
        }
        try:
            payload = self._get_json(f"{self.base_url}/search?{urlencode(params)}")
            entries = payload.get("results") or []
        except Exception as exc:  # noqa: BLE001 - 单源失败只记 failed
            return FetchOutcome(status="failed", error=f"{type(exc).__name__}: {exc}")
        return self._finish(entries, symbol=symbol, since=since, until=until, limit=limit)

    def _item(self, entry: Mapping[str, Any], *, symbol: str | None) -> NewsItem | None:
        title = entry.get("title")
        published = _parse_dt(entry.get("publishedDate") or entry.get("pubdate"))
        if not title or published is None:
            return None
        engines = entry.get("engines") or []
        source = entry.get("source") or (engines[0] if engines else None)
        return NewsItem(
            symbol=symbol,
            kind=_kind_of(str(title)),
            provider=self.name,
            title=str(title),
            published_at=published,
            source=str(source) if source else None,
            summary=entry.get("content"),
            url=entry.get("url"),
            raw=dict(entry),
        )


class BochaProvider(_BaseProvider):
    name = "bocha"

    def __init__(
        self,
        api_key: str,
        *,
        transport: Transport | None = None,
        timeout: float = 5.0,
        base_url: str = "https://api.bochaai.com/v1/web-search",
    ) -> None:
        super().__init__(transport, timeout)
        self.api_key = api_key
        self.base_url = base_url

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome:
        payload = {
            "query": _query(symbol, name),
            "freshness": "oneDay",
            "summary": True,
            "count": max(1, int(limit)),
        }
        try:
            body = self._post_json(
                self.base_url,
                payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            entries = ((body.get("data") or {}).get("webPages") or {}).get("value") or []
        except Exception as exc:  # noqa: BLE001 - 单源失败只记 failed
            return FetchOutcome(status="failed", error=f"{type(exc).__name__}: {exc}")
        return self._finish(entries, symbol=symbol, since=since, until=until, limit=limit)

    def _item(self, entry: Mapping[str, Any], *, symbol: str | None) -> NewsItem | None:
        title = entry.get("name")
        published = _parse_dt(entry.get("datePublished"))
        if not title or published is None:
            return None
        return NewsItem(
            symbol=symbol,
            kind=_kind_of(str(title)),
            provider=self.name,
            title=str(title),
            published_at=published,
            source=entry.get("siteName"),
            summary=entry.get("snippet"),
            url=entry.get("url"),
            raw=dict(entry),
        )


class TavilyProvider(_BaseProvider):
    name = "tavily"

    def __init__(
        self,
        api_key: str,
        *,
        transport: Transport | None = None,
        timeout: float = 5.0,
        base_url: str = "https://api.tavily.com/search",
    ) -> None:
        super().__init__(transport, timeout)
        self.api_key = api_key
        self.base_url = base_url

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome:
        payload = {
            "api_key": self.api_key,
            "query": _query(symbol, name),
            "topic": "news",
            "days": max(1, (until - since).days or 1),
            "max_results": max(1, int(limit)),
        }
        try:
            body = self._post_json(self.base_url, payload)
            entries = body.get("results") or []
        except Exception as exc:  # noqa: BLE001 - 单源失败只记 failed
            return FetchOutcome(status="failed", error=f"{type(exc).__name__}: {exc}")
        return self._finish(entries, symbol=symbol, since=since, until=until, limit=limit)

    def _item(self, entry: Mapping[str, Any], *, symbol: str | None) -> NewsItem | None:
        title = entry.get("title")
        published = _parse_dt(entry.get("published_date"))
        if not title or published is None:
            return None
        return NewsItem(
            symbol=symbol,
            kind=_kind_of(str(title)),
            provider=self.name,
            title=str(title),
            published_at=published,
            source=entry.get("source"),
            summary=entry.get("content"),
            url=entry.get("url"),
            raw=dict(entry),
        )


_PROVIDER_BUILDERS = {
    "serpapi": lambda settings, transport: SerpApiProvider(
        str(getattr(settings, "serpapi_key", "") or ""), transport=transport
    ),
    "searxng": lambda settings, transport: SearXngProvider(
        str(getattr(settings, "searxng_base_url", "") or ""), transport=transport
    ),
    "bocha": lambda settings, transport: BochaProvider(
        str(getattr(settings, "bocha_key", "") or ""), transport=transport
    ),
    "tavily": lambda settings, transport: TavilyProvider(
        str(getattr(settings, "tavily_key", "") or ""), transport=transport
    ),
}


def build_providers(
    settings: Any,
    *,
    transport: Transport | None = None,
    names: Sequence[str] | None = None,
) -> list[NewsProvider]:
    """按配置（或显式 `names`）顺序装配已配置的 provider；未配置的显式跳过（不占故障率）。"""
    configured = getattr(settings, "news_providers", None) or []
    wanted = list(names if names is not None else configured)
    providers: list[NewsProvider] = []
    for name in wanted:
        key = str(name).strip().lower()
        builder = _PROVIDER_BUILDERS.get(key)
        if builder is None:
            logger.warning("未知新闻 provider：{}", name)
            continue
        provider = builder(settings, transport)
        if not provider.configured:
            logger.warning("新闻 provider {} 已启用但缺少 key/base URL，跳过", name)
            continue
        providers.append(provider)
    return providers


__all__ = [
    "BochaProvider",
    "NewsProvider",
    "SearXngProvider",
    "SerpApiProvider",
    "TavilyProvider",
    "Transport",
    "UrllibTransport",
    "build_providers",
]
