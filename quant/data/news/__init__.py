"""新闻/公告层（票 62）：多源抓取、去重、PIT 读取与三态门禁。"""

from quant.data.news.base import (
    NEWS_KINDS,
    NEWS_SCOPES,
    NEWS_STATUSES,
    PROVIDER_NAMES,
    FetchOutcome,
    NewsAttempt,
    NewsItem,
    dedupe_hash,
    normalize_url,
)
from quant.data.news.gate import NewsGate, news_freshness
from quant.data.news.providers import (
    BochaProvider,
    NewsProvider,
    SearXngProvider,
    SerpApiProvider,
    TavilyProvider,
    Transport,
    UrllibTransport,
    build_providers,
)
from quant.data.news.runner import NewsRunReport, run_news_ingest
from quant.data.news.store import (
    day_window,
    load_attempts,
    load_news,
    load_news_by_symbols,
    record_attempt,
    store_items,
)

__all__ = [
    "BochaProvider",
    "FetchOutcome",
    "NEWS_KINDS",
    "NEWS_SCOPES",
    "NEWS_STATUSES",
    "NewsAttempt",
    "NewsGate",
    "NewsItem",
    "NewsProvider",
    "NewsRunReport",
    "PROVIDER_NAMES",
    "SerpApiProvider",
    "SearXngProvider",
    "TavilyProvider",
    "Transport",
    "UrllibTransport",
    "build_providers",
    "day_window",
    "dedupe_hash",
    "load_attempts",
    "load_news",
    "load_news_by_symbols",
    "news_freshness",
    "normalize_url",
    "record_attempt",
    "run_news_ingest",
    "store_items",
]
