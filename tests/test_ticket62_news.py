"""票 62 回归：新闻/公告层——去重口径、PIT 读取、尝试台账三态、provider 解析、熔断/续跑、三态门禁。

延续票 58/59 的约束：打真实 PG（独立 schema，表结构 `LIKE public.* INCLUDING ALL`）、
真实 store/runner/gate，provider 用**录制下来的真实响应体**经 `Transport` 注入，
不用 MagicMock 伪造 jsonb 或返回形状。PG 或目标表不可用时整文件 skip。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

import scripts.ingest_news as news_cli
from quant.api.app import create_app
from quant.core.config import get_settings
from quant.data.news import (
    BochaProvider,
    FetchOutcome,
    NewsAttempt,
    NewsItem,
    SearXngProvider,
    SerpApiProvider,
    TavilyProvider,
    build_providers,
    day_window,
    dedupe_hash,
    load_attempts,
    load_news,
    load_news_by_symbols,
    news_freshness,
    normalize_url,
    record_attempt,
    run_news_ingest,
    store_items,
)
from quant.data.news.base import SHANGHAI
from quant.data.news.gate import GATE_FAIL, GATE_PASS, GATE_WARN

SCHEMA = "ticket62_test"
TABLES = ("stock", "trade_calendar", "news_item", "news_fetch_attempt")
T = date(2026, 11, 11)
WINDOW_START, WINDOW_END = day_window(T)
SYMBOL = "600000.SH"
OTHER = "000001.SZ"


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过，也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


def _conn_ctx(conn: psycopg.Connection):
    @contextlib.contextmanager
    def _get_conn() -> Iterator[psycopg.Connection]:
        yield conn

    return _get_conn


def _published(hour: int, *, day: date = T) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=SHANGHAI) + timedelta(hours=hour)


def _item(
    provider: str = "serpapi",
    *,
    symbol: str | None = SYMBOL,
    title: str = "600000 发布三季度报告",
    published: datetime | None = None,
    url: str | None = None,
    kind: str = "news",
) -> NewsItem:
    return NewsItem(
        symbol=symbol,
        kind=kind,
        provider=provider,
        title=title,
        published_at=published or _published(9),
        url=url,
    )


def _attempt(
    provider: str,
    status: str,
    *,
    scope: str = "symbol",
    symbol: str | None = SYMBOL,
    until: datetime | None = None,
) -> NewsAttempt:
    return NewsAttempt(
        scope=scope,
        symbol=None if scope == "market" else symbol,
        provider=provider,
        status=status,
        until_ts=until or WINDOW_END,
    )


# ---------------------------------------------------------------- 去重口径（纯函数）


def test_url_normalization_merges_tracking_and_slash_variants() -> None:
    left = normalize_url("HTTPS://Finance.Example.com/news/123/?utm_source=wechat&b=2&a=1#top")
    right = normalize_url("https://finance.example.com/news/123?a=1&b=2")
    assert left == right


def test_dedupe_hash_prefers_normalized_url_over_title_and_provider() -> None:
    first = _item(provider="serpapi", title="标题甲", url="https://news.example.com/a?utm_medium=x")
    second = _item(provider="tavily", title="标题乙", url="https://news.example.com/a/")
    assert dedupe_hash(first) == dedupe_hash(second)


def test_dedupe_hash_falls_back_to_title_and_published_at() -> None:
    first = _item(title="无链接新闻", url=None)
    second = _item(title="无链接新闻", url=None)
    other = _item(title="无链接新闻", published=_published(10), url=None)
    assert dedupe_hash(first) == dedupe_hash(second)
    assert dedupe_hash(first) != dedupe_hash(other)


def test_naive_published_at_is_interpreted_as_shanghai() -> None:
    item = NewsItem(
        symbol=None,
        kind="news",
        provider="serpapi",
        title="无时区时间",
        published_at=datetime(2026, 11, 11, 9, 30),
    )
    assert item.published_at.tzinfo is not None
    assert item.published_at.utcoffset() == timedelta(hours=8)


def test_fetch_outcome_ok_without_items_becomes_empty() -> None:
    outcome = FetchOutcome(status="ok")
    assert outcome.status == "empty"


# ---------------------------------------------------------------- provider 解析（录制响应体）


class _FakeTransport:
    """按 URL 子串返回录制字节；记录调用，绝不真实联网。"""

    def __init__(self, responses: dict[str, bytes] | Exception) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def _pick(self, url: str) -> bytes:
        if isinstance(self.responses, Exception):
            raise self.responses
        for fragment, payload in self.responses.items():
            if fragment in url:
                return payload
        raise KeyError(url)

    def get(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float = 5.0
    ) -> bytes:
        self.calls.append(("GET", url))
        return self._pick(url)

    def post(
        self,
        url: str,
        *,
        body: bytes,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> bytes:
        self.calls.append(("POST", url))
        return self._pick(url)


def _body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


SINCE = datetime.combine(T - timedelta(days=1), datetime.min.time(), tzinfo=SHANGHAI)


def test_serpapi_parses_recorded_response_and_drops_out_of_window() -> None:
    payload = {
        "news_results": [
            {
                "title": "贵州茅台发布2025年三季度报告",
                "date": "2026-11-11 08:30:00",
                "link": "https://finance.example.com/a?utm_source=wechat",
                "source": {"name": "证券时报"},
                "snippet": "净利润同比增长",
            },
            {
                "title": "一周前的旧闻",
                "date": "2026-11-01 10:00:00",
                "link": "https://finance.example.com/old",
            },
        ]
    }
    provider = SerpApiProvider("key", transport=_FakeTransport({"serpapi.com": _body(payload)}))
    outcome = provider.fetch(SYMBOL, "浦发银行", SINCE, WINDOW_END)

    assert outcome.status == "ok"
    assert len(outcome.items) == 1
    item = outcome.items[0]
    assert item.kind == "announcement"
    assert item.source == "证券时报"
    assert item.symbol == SYMBOL
    assert item.published_at.tzinfo is not None


def test_searxng_parses_recorded_response() -> None:
    payload = {
        "results": [
            {
                "title": "公司公告：2026年半年度权益分派实施",
                "publishedDate": "2026-11-11T09:00:00+08:00",
                "url": "https://news.example.com/s1",
                "content": "每10股派现",
                "engines": ["bing"],
            }
        ]
    }
    provider = SearXngProvider(
        "https://searx.example.com", transport=_FakeTransport({"search": _body(payload)})
    )
    outcome = provider.fetch(SYMBOL, None, SINCE, WINDOW_END)

    assert outcome.status == "ok"
    assert outcome.items[0].source == "bing"
    assert outcome.items[0].url == "https://news.example.com/s1"


def test_bocha_parses_recorded_response() -> None:
    payload = {
        "data": {
            "webPages": {
                "value": [
                    {
                        "name": "600000 浦发银行最新消息",
                        "datePublished": "2026-11-11 09:10:00",
                        "url": "https://news.example.com/b1",
                        "siteName": "新浪财经",
                        "snippet": "董事会决议",
                    }
                ]
            }
        }
    }
    provider = BochaProvider("key", transport=_FakeTransport({"bochaai.com": _body(payload)}))
    outcome = provider.fetch(SYMBOL, None, SINCE, WINDOW_END)

    assert outcome.status == "ok"
    assert outcome.items[0].source == "新浪财经"


def test_tavily_parses_recorded_response() -> None:
    payload = {
        "results": [
            {
                "title": "某公司公告回购进展",
                "published_date": "2026-11-11",
                "url": "https://news.example.com/t1",
                "content": "回购金额",
                "source": "中国证券报",
            }
        ]
    }
    provider = TavilyProvider("key", transport=_FakeTransport({"tavily.com": _body(payload)}))
    outcome = provider.fetch(SYMBOL, None, SINCE, WINDOW_END)

    assert outcome.status == "ok"
    assert outcome.items[0].kind == "announcement"
    assert outcome.items[0].published_at.hour == 0


def test_empty_payload_is_empty_not_failed() -> None:
    transport = _FakeTransport({"serpapi.com": _body({"news_results": []})})
    outcome = SerpApiProvider("key", transport=transport).fetch(SYMBOL, None, SINCE, WINDOW_END)
    assert outcome.status == "empty"


def test_network_error_is_failed_and_never_raises() -> None:
    transport = _FakeTransport(OSError("connection reset"))
    outcome = SerpApiProvider("key", transport=transport).fetch(SYMBOL, None, SINCE, WINDOW_END)
    assert outcome.status == "failed"
    assert "OSError" in (outcome.error or "")


def test_invalid_json_is_failed_not_raised() -> None:
    transport = _FakeTransport({"serpapi.com": b"<html>502</html>"})
    outcome = SerpApiProvider("key", transport=transport).fetch(SYMBOL, None, SINCE, WINDOW_END)
    assert outcome.status == "failed"


def test_build_providers_skips_unconfigured_and_unknown() -> None:
    settings = SimpleNamespace(
        news_providers=["serpapi", "tavily", "searxng", "nope"],
        serpapi_key="key",
        tavily_key="",
        searxng_base_url="",
        bocha_key=None,
    )
    assert [provider.name for provider in build_providers(settings)] == ["serpapi"]
    assert [provider.name for provider in build_providers(settings, names=["tavily"])] == []


# ---------------------------------------------------------------- 落库与 PIT（真实 PG）


def test_store_items_dedupes_cross_provider_variants(pg: psycopg.Connection) -> None:
    first = _item(provider="serpapi", url="https://news.example.com/a?utm_source=x")
    second = _item(provider="tavily", title="同一条不同标题", url="https://news.example.com/a/")

    assert store_items(pg, [first, second]) == 1
    assert store_items(pg, [second]) == 0
    with pg.cursor() as cur:
        cur.execute("SELECT provider, url FROM news_item")
        rows = cur.fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "serpapi"
    assert rows[0][1] == "https://news.example.com/a"


def test_load_news_respects_pit_and_includes_market_rows(pg: psycopg.Connection) -> None:
    store_items(
        pg,
        [
            _item(title="昨日盘后", published=_published(23, day=T - timedelta(days=1))),
            _item(title="当日盘中", published=_published(14)),
            _item(title="次日凌晨", published=_published(1, day=T + timedelta(days=1))),
            _item(title="大盘消息", symbol=None, published=_published(8)),
        ],
    )

    until = _published(23, day=T) + timedelta(minutes=59, seconds=59)
    same_day = load_news(pg, symbol=SYMBOL, until=until)
    # PIT 只有上界：昨日盘后仍可见，次日凌晨必须被挡在外面
    assert [row["title"] for row in same_day] == ["当日盘中", "大盘消息", "昨日盘后"]

    next_day = load_news(pg, symbol=SYMBOL, until=_published(1, day=T + timedelta(days=1)))
    assert any(row["title"] == "次日凌晨" for row in next_day)
    assert all(row["symbol"] in {SYMBOL, None} for row in next_day)


def test_load_news_by_symbols_caps_per_symbol_and_keeps_market_bucket(
    pg: psycopg.Connection,
) -> None:
    items = [_item(title=f"甲{i}", published=_published(9 + i)) for i in range(7)]
    items += [_item(symbol=OTHER, title=f"乙{i}", published=_published(9 + i)) for i in range(2)]
    items += [_item(symbol=None, title="市场级", published=_published(8))]
    store_items(pg, items)

    grouped = load_news_by_symbols(pg, [SYMBOL, OTHER], since=None, until=WINDOW_END, per_symbol=5)
    assert len(grouped[SYMBOL]) == 5
    assert len(grouped[OTHER]) == 2
    assert len(grouped[None]) == 1
    assert grouped[SYMBOL][0]["title"] == "甲6"


def test_attempt_ledger_upserts_same_key_and_keeps_market_row(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "failed"))
    record_attempt(pg, _attempt("serpapi", "ok"))
    record_attempt(pg, _attempt("serpapi", "ok", scope="market", symbol=None))

    rows = load_attempts(pg, trade_date=T)
    assert len(rows) == 2
    by_scope = {row["scope"]: row for row in rows}
    assert by_scope["symbol"]["status"] == "ok"
    assert by_scope["market"]["symbol"] is None


def test_load_attempts_day_window_uses_right_open_boundary(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "ok"))
    record_attempt(pg, _attempt("serpapi", "ok", until=WINDOW_START))

    rows = load_attempts(pg, trade_date=T)
    assert len(rows) == 1
    assert rows[0]["until_ts"] == WINDOW_END.isoformat()


# ---------------------------------------------------------------- runner：熔断、续跑、dry-run


class _StaticProvider:
    """按顺序吐出预置结果；结果用尽后回答 `empty`。抛出的异常走 runner 的真实兜底。"""

    configured = True

    def __init__(self, name: str, outcomes: list[FetchOutcome | Exception]) -> None:
        self.name = name
        self.outcomes = list(outcomes)
        self.calls: list[str | None] = []

    def fetch(
        self,
        symbol: str | None,
        name: str | None,
        since: datetime,
        until: datetime,
        limit: int = 20,
    ) -> FetchOutcome:
        self.calls.append(symbol)
        value = self.outcomes.pop(0) if self.outcomes else FetchOutcome(status="empty")
        if isinstance(value, Exception):
            raise value
        return value


def test_circuit_breaker_marks_remaining_combos_skipped(pg: psycopg.Connection) -> None:
    provider = _StaticProvider(
        "serpapi", [FetchOutcome(status="failed", error="boom") for _ in range(10)]
    )
    report = run_news_ingest(
        pg,
        [provider],
        trade_date=T,
        symbols=[SYMBOL, OTHER, "600519.SH"],
        max_consecutive_failures=2,
    )

    assert report.failed == 2
    assert report.skipped == 2
    assert len(provider.calls) == 2
    statuses = [
        (row["scope"], row["symbol"], row["status"]) for row in load_attempts(pg, trade_date=T)
    ]
    assert ("market", None, "failed") in statuses
    assert ("symbol", "600519.SH", "skipped") in statuses


def test_resume_skips_confirmed_and_retries_failed(pg: psycopg.Connection) -> None:
    ok = FetchOutcome(status="ok", items=(_item(),))
    provider = _StaticProvider(
        "serpapi", [ok, FetchOutcome(status="empty"), FetchOutcome(status="failed", error="boom")]
    )
    first = run_news_ingest(pg, [provider], trade_date=T, symbols=[SYMBOL])
    assert (first.ok, first.empty, first.failed) == (1, 1, 0)

    resumed = run_news_ingest(pg, [provider], trade_date=T, symbols=[SYMBOL], resume=True)
    assert resumed.skipped == 2
    assert len(provider.calls) == 2

    failed_provider = _StaticProvider("serpapi", [FetchOutcome(status="failed", error="boom")])
    run_news_ingest(pg, [failed_provider], trade_date=T + timedelta(days=1))
    retried = _StaticProvider("serpapi", [ok])
    report = run_news_ingest(
        pg, [retried], trade_date=T + timedelta(days=1), symbols=[], resume=True
    )
    assert report.ok == 1
    assert len(retried.calls) == 1


def test_runner_wraps_provider_exception_as_failed(pg: psycopg.Connection) -> None:
    provider = _StaticProvider("serpapi", [RuntimeError("解析崩了")])
    report = run_news_ingest(pg, [provider], trade_date=T, symbols=[])
    assert report.failed == 1
    assert report.failures[0]["provider"] == "serpapi"


def test_dry_run_does_not_touch_ledger_or_items(pg: psycopg.Connection) -> None:
    provider = _StaticProvider("serpapi", [FetchOutcome(status="ok", items=(_item(),))])
    report = run_news_ingest(pg, [provider], trade_date=T, symbols=[SYMBOL], dry_run=True)

    assert report.ok == 1 and report.inserted == 0
    assert load_attempts(pg, trade_date=T) == []
    assert load_news(pg) == []


# ---------------------------------------------------------------- 三态门禁


def test_gate_fails_when_nothing_was_attempted(pg: psycopg.Connection) -> None:
    gate = news_freshness(pg, T)
    assert gate.status == GATE_FAIL
    assert "没有任何抓取尝试" in gate.detail


def test_gate_fails_when_all_providers_failed(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "failed"))
    record_attempt(pg, _attempt("tavily", "failed"))
    gate = news_freshness(pg, T)
    assert gate.status == GATE_FAIL
    assert gate.to_dict()["name"] == "news"


def test_gate_passes_with_news_and_tolerable_ratio(pg: psycopg.Connection) -> None:
    # 尝试键是 (scope, symbol, provider, until)，同标的重试会覆盖同一行；这里用不同标的构造多行
    for symbol in ("600000.SH", "000001.SZ", "600519.SH"):
        record_attempt(pg, _attempt("serpapi", "ok", symbol=symbol))
    record_attempt(pg, _attempt("serpapi", "empty", symbol="000002.SZ"))
    store_items(pg, [_item()])

    gate = news_freshness(pg, T)
    assert gate.status == GATE_PASS
    assert gate.ok_count == 3


def test_gate_warns_when_every_evaluated_attempt_is_empty(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "empty"))
    gate = news_freshness(pg, T)
    assert gate.status == GATE_WARN
    assert "零条新闻" in gate.detail


def test_gate_warns_when_all_attempts_were_tripped(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "skipped"))
    gate = news_freshness(pg, T)
    assert gate.status == GATE_WARN
    assert "熔断" in gate.detail


def test_gate_warns_when_failure_ratio_exceeds_threshold(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("serpapi", "ok", symbol="600000.SH"))
    record_attempt(pg, _attempt("serpapi", "failed", symbol="000001.SZ"))
    record_attempt(pg, _attempt("serpapi", "failed", symbol="600519.SH"))
    gate = news_freshness(pg, T, max_failure_ratio=0.5)
    assert gate.status == GATE_WARN
    assert gate.failure_ratio > 0.5


# ---------------------------------------------------------------- CLI


def test_cli_without_configured_provider_exits_3_without_touching_db(monkeypatch) -> None:
    settings = SimpleNamespace(
        news_providers=[],
        serpapi_key=None,
        searxng_base_url=None,
        bocha_key=None,
        tavily_key=None,
    )
    monkeypatch.setattr(news_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(news_cli, "get_conn", lambda: pytest.fail("未配置 provider 时不应连库"))
    assert news_cli.main(["--providers", "serpapi"]) == news_cli.EXIT_NO_PROVIDERS


def test_cli_rejects_unknown_provider(monkeypatch) -> None:
    settings = SimpleNamespace(
        news_providers=["serpapi"],
        serpapi_key="key",
        searxng_base_url=None,
        bocha_key=None,
        tavily_key=None,
    )
    monkeypatch.setattr(news_cli, "get_settings", lambda: settings)
    assert news_cli.main(["--providers", "serpapi,weibo"]) == news_cli.EXIT_DEGRADED


def test_cli_runs_ingest_and_writes_report(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    payload = {
        "news_results": [
            {
                "title": "600000 发布公告",
                "date": "2026-11-11 09:00:00",
                "link": "https://news.example.com/cli1",
                "source": {"name": "证券时报"},
            }
        ]
    }
    transport = _FakeTransport({"serpapi.com": _body(payload)})
    settings = SimpleNamespace(
        data_dir=str(tmp_path),
        news_max_items=20,
        news_providers=["serpapi"],
        serpapi_key="key",
        searxng_base_url=None,
        bocha_key=None,
        tavily_key=None,
    )
    monkeypatch.setattr(news_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(news_cli, "get_conn", _conn_ctx(pg))
    monkeypatch.setattr(
        news_cli,
        "build_providers",
        lambda settings, names=None: [SerpApiProvider("key", transport=transport)],
    )
    out = tmp_path / "reports" / "news.json"

    code = news_cli.main(
        [
            "--date",
            T.isoformat(),
            "--symbols",
            SYMBOL,
            "--json",
            str(out),
            "--max-failure-ratio",
            "1.0",
        ]
    )

    assert code == news_cli.EXIT_OK
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["fetched"] == 2  # 市场级 + 个股各一次
    assert summary["inserted"] == 1  # 同一 URL 只入库一行
    assert summary["gate"]["status"] == GATE_PASS
    assert {row["scope"] for row in load_attempts(pg, trade_date=T)} == {"market", "symbol"}

    resumed = news_cli.main(
        ["--date", T.isoformat(), "--symbols", SYMBOL, "--json", str(out), "--resume"]
    )
    assert resumed == news_cli.EXIT_OK
    assert json.loads(out.read_text(encoding="utf-8"))["skipped"] == 2


# ---------------------------------------------------------------- API


class _NewsRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def news(
        self,
        symbol: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        self.calls.append((symbol, since, until, limit))
        return {
            "items": [
                {
                    "news_id": 1,
                    "symbol": symbol,
                    "kind": "news",
                    "provider": "serpapi",
                    "source": "证券时报",
                    "title": "测试新闻",
                    "summary": None,
                    "url": "https://news.example.com/a",
                    "published_at": _published(9).isoformat(),
                    "fetched_at": _published(10).isoformat(),
                    "dedupe_hash": "abc",
                }
            ],
            "count": 1,
        }


def test_api_news_route_and_validation() -> None:
    repo = _NewsRepository()
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))

    response = client.get("/api/news", params={"symbol": SYMBOL, "limit": 10})
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["items"][0]["title"] == "测试新闻"
    assert repo.calls[-1][0] == SYMBOL

    bad = client.get(
        "/api/news", params={"since": "2026-11-12T00:00:00", "until": "2026-11-11T00:00:00"}
    )
    assert bad.status_code == 422
    assert repo.calls[-1][0] == SYMBOL  # 校验失败不应下探仓储
