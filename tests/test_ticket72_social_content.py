"""票 72 回归：正文限额补采、一帖多股标注、LLM 观点与两个舆情因子。

离线 fixture 走注入的 Transport，不触网；DB 测试克隆 public 表到独立 schema，
真实 PostgreSQL 不可用时跳过（与票 67-71 同一约定）。
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import (
    PostDetail,
    PostStockRef,
    SocialPost,
    TaogubaProvider,
    ThsProvider,
    store_posts,
)
from quant.data.social.content import (
    annotate_posts,
    backfill_details,
    build_symbol_rows,
    select_detail_targets,
)
from quant.data.social.opinion import (
    OpinionSettings,
    PostOpinionExtractor,
    parse_opinion,
)
from quant.data.social.store import load_post_analyses, load_post_symbols
from quant.factor.engine import FactorData
from quant.factor.factors.social import social_author_mention, social_heat_rank
from quant.llm.client import ChatResult
from quant.pipeline.backend import DefaultBackend

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIXTURES = Path(__file__).parent / "social" / "fixtures"
SCHEMA = "ticket72_test"
TABLES = (
    "social_post",
    "social_post_symbol",
    "social_post_analysis",
    "social_fetch_attempt",
    "social_author",
    "social_author_score",
    "stock",
    "trade_calendar",
)
DAY = date(2026, 11, 27)
BASE = datetime(2026, 11, 26, 10, 0, tzinfo=SHANGHAI)


class FixtureTransport:
    def __init__(self, body: bytes) -> None:
        self.body = body
        self.urls: list[str] = []

    def get(self, url: str, *, headers=None, timeout: float = 10.0) -> bytes:
        self.urls.append(url)
        return self.body


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 migrate_social_content_20261205.sql")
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


def _post(post_id: str, author: str, **kwargs) -> SocialPost:
    defaults = {
        "platform": "taoguba",
        "post_id": post_id,
        "author_id": author,
        "author_name": author,
        "url": f"https://www.tgb.cn/a/{post_id}",
        "published_at": BASE,
        "title": "标题",
        "view_count": 10,
        "reply_count": 0,
        "useful_count": 0,
    }
    defaults.update(kwargs)
    return SocialPost(**defaults)


def _lexicon(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) VALUES (%s,%s,%s,%s,%s)",
            [
                ("600519.SH", "贵州茅台", "SH", "主板", date(2001, 8, 27)),
                ("002685.SZ", "华东重机", "SZ", "主板", date(2012, 6, 12)),
                ("688101.SH", "三达膜", "SH", "科创板", date(2019, 11, 6)),
            ],
        )


def _top_author(conn: psycopg.Connection, author: str, rank: int = 3) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO social_author_score
              (platform, author_id, score_date, score, rank, tier)
            VALUES ('taoguba', %s, %s, 90, %s, 'A')
            """,
            (author, DAY, rank),
        )


class FakeProvider:
    platform = "taoguba"
    name = "taoguba"

    def __init__(self, detail: PostDetail) -> None:
        self.detail = detail
        self.calls: list[str] = []

    def post_detail(self, post_id: str, *, url: str | None = None) -> PostDetail:
        self.calls.append(post_id)
        return self.detail


class FakeClient:
    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.calls = 0

    def chat(self, system: str, user: str, **kwargs) -> ChatResult:
        self.calls += 1
        text = self.texts.pop(0) if self.texts else "{}"
        return ChatResult(text=text, model="fake", latency_ms=1)


# ---------------------------------------------------------------- 详情解析


def test_taoguba_post_detail_parses_body_stocks_images() -> None:
    transport = FixtureTransport((FIXTURES / "taoguba_detail.html").read_bytes())
    provider = TaogubaProvider(transport=transport)
    detail = provider.post_detail("1234567", url="https://www.tgb.cn/a/1234567")

    assert "今日放量突破" in detail.body
    assert detail.title == "三达膜放量突破记录"
    assert {stock.name for stock in detail.stocks} == {"贵州茅台", "华东重机"}
    assert detail.images == ("https://example.com/chart.png",)
    assert transport.urls == ["https://www.tgb.cn/a/1234567"]


def test_ths_post_detail_uses_native_stock_tags() -> None:
    raw = (FIXTURES / "ths_post_info.json").read_bytes()
    provider = ThsProvider(http=FixtureTransport(raw))
    detail = provider.post_detail(
        "900001",
        url="http://t.10jqka.com.cn/post/detail.html?contentId=abc123",
    )

    assert "今天说说贵州茅台" in detail.body
    pairs = {(stock.symbol, stock.source) for stock in detail.stocks}
    assert pairs == {("600519.SH", "attr"), ("688101.SH", "attr")}
    assert detail.images == ("https://example.com/a.png",)


def test_build_symbol_rows_prefers_attr_over_tag_over_title() -> None:
    detail = PostDetail(
        platform="taoguba",
        post_id="1",
        body="$华东重机(002685)$ 正文",
        title="贵州茅台观察",
        stocks=(PostStockRef(symbol="688101.SH", source="attr"),),
    )
    rows = build_symbol_rows(
        detail,
        title=detail.title,
        by_name={"贵州茅台": "600519.SH", "华东重机": "002685.SZ"},
        by_code={"688101": "688101.SH", "002685": "002685.SZ"},
    )
    by_symbol = {row["symbol"]: row for row in rows}
    assert by_symbol["688101.SH"]["source"] == "attr"
    assert by_symbol["002685.SZ"]["source"] == "tag"
    assert by_symbol["600519.SH"]["source"] == "title"
    assert by_symbol["600519.SH"]["confidence"] == pytest.approx(0.5)


# ---------------------------------------------------------------- 白名单/幂等/标注


def test_select_detail_targets_whitelist_limit_and_dedupe(pg: psycopg.Connection) -> None:
    store_posts(
        pg,
        [
            _post("dup-1", "hot", title="重复标题", published_at=BASE, view_count=10),
            _post(
                "dup-2",
                "hot",
                title="重复标题",
                published_at=BASE + timedelta(minutes=30),
                view_count=50,
            ),
            _post("cold", "small", title="冷帖", view_count=1),
            _post("wide", "wide", title="另一个主题", view_count=5000),
        ],
    )
    _top_author(pg, "hot")

    targets, duplicates = select_detail_targets(
        pg,
        since=BASE - timedelta(days=1),
        limit=10,
        author_top_n=50,
        min_views=1000,
        biz_date=DAY,
    )
    assert {item.post_id for item in targets} == {"dup-2", "wide"}
    assert [(item.post_id, rep.post_id) for item, rep in duplicates] == [("dup-1", "dup-2")]


def test_backfill_details_is_idempotent_and_annotates_all_sources(
    pg: psycopg.Connection,
) -> None:
    _lexicon(pg)
    store_posts(
        pg,
        [
            _post(
                "p1",
                "hot",
                title="贵州茅台观察",
                view_count=5000,
                body="列表摘要",
            )
        ],
    )
    _top_author(pg, "hot")
    detail = PostDetail(
        platform="taoguba",
        post_id="p1",
        body="$华东重机(002685)$ 正文全文，继续观察。",
        title="贵州茅台观察",
        stocks=(PostStockRef(symbol="688101.SH", name="三达膜", source="attr"),),
    )
    provider = FakeProvider(detail)

    report = backfill_details(
        pg,
        {"taoguba": provider},
        limit=5,
        since=BASE - timedelta(days=1),
        biz_date=DAY,
    )
    assert report.fetched == 1
    assert report.symbols == 3
    assert provider.calls == ["p1"]

    rows = load_post_symbols(pg, post_id="p1")
    assert {row["symbol"]: row["source"] for row in rows} == {
        "688101.SH": "attr",
        "002685.SZ": "tag",
        "600519.SH": "title",
    }
    with pg.cursor() as cur:
        cur.execute("SELECT body, detail_status FROM social_post WHERE post_id = 'p1'")
        body, status = cur.fetchone()
    assert "正文全文" in body
    assert status == "ok"

    again = backfill_details(
        pg,
        {"taoguba": provider},
        limit=5,
        since=BASE - timedelta(days=1),
        biz_date=DAY,
    )
    assert again.fetched == 0
    assert provider.calls == ["p1"]


def test_annotate_posts_rebuilds_symbols_without_network(pg: psycopg.Connection) -> None:
    _lexicon(pg)
    store_posts(pg, [_post("a1", "hot", title="贵州茅台观察", body="$三达膜(688101)$ 关注")])

    result = annotate_posts(pg, limit=10)
    assert result["posts"] == 1
    rows = load_post_symbols(pg, post_id="a1")
    assert {row["symbol"]: row["source"] for row in rows} == {
        "688101.SH": "tag",
        "600519.SH": "title",
    }


# ---------------------------------------------------------------- PIT 与因子


def _trade_days(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(date(2026, 11, 26),), (date(2026, 11, 27),)],
        )


def test_social_panels_use_pit_and_exclude_title(pg: psycopg.Connection) -> None:
    _trade_days(pg)
    store_posts(
        pg,
        [
            _post(
                "early",
                "early",
                published_at=datetime(2026, 11, 26, 8, 0, tzinfo=SHANGHAI),
                title="",
            ),
            _post(
                "after-close",
                "hot",
                published_at=datetime(2026, 11, 26, 20, 0, tzinfo=SHANGHAI),
                title="",
            ),
            _post(
                "title-only",
                "early",
                published_at=datetime(2026, 11, 26, 9, 0, tzinfo=SHANGHAI),
                title="",
            ),
        ],
    )
    _top_author(pg, "hot", rank=1)
    with pg.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO social_post_symbol (platform, post_id, symbol, confidence, source)
            VALUES ('taoguba', %s, '600519.SH', %s, %s)
            """,
            [
                ("early", 1.0, "attr"),
                ("after-close", 0.9, "tag"),
                ("title-only", 0.5, "title"),
            ],
        )

    backend = DefaultBackend.__new__(DefaultBackend)
    backend.conn = pg
    panels = backend._social_panels(  # noqa: SLF001
        ["600519.SH"], date(2026, 11, 26), date(2026, 11, 27)
    )
    counts = panels["social_heat_counts"]
    mentions = panels["social_author_mentions"]

    assert counts.loc[pd.Timestamp("2026-11-26"), "600519.SH"] == 1.0
    assert counts.loc[pd.Timestamp("2026-11-27"), "600519.SH"] == 1.0
    assert mentions.loc[pd.Timestamp("2026-11-26"), "600519.SH"] == 0.0
    assert mentions.loc[pd.Timestamp("2026-11-27"), "600519.SH"] == 1.0

    price = pd.DataFrame(
        {"600519.SH": [10.0, 10.5]},
        index=pd.DatetimeIndex(["2026-11-26", "2026-11-27"]),
    )
    data = FactorData(qfq_close=price, extra=panels)
    heat = social_heat_rank(data, {"window": 5})
    flag = social_author_mention(data, {})
    assert heat.loc[pd.Timestamp("2026-11-27"), "600519.SH"] == pytest.approx(1.0)
    assert flag.loc[pd.Timestamp("2026-11-27"), "600519.SH"] == 1.0
    assert flag.loc[pd.Timestamp("2026-11-26"), "600519.SH"] == 0.0


# ---------------------------------------------------------------- LLM 观点


def _detail_post(pg: psycopg.Connection, post_id: str, body: str) -> None:
    store_posts(pg, [_post(post_id, "hot", body=body, title="观点帖")])
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE social_post SET detail_status = 'ok' WHERE post_id = %s",
            (post_id,),
        )


def test_opinion_disabled_makes_zero_calls(pg: psycopg.Connection) -> None:
    _detail_post(pg, "o1", "三达膜放量突破，后市看多，目标价25元，注意节奏。")
    client = FakeClient()
    extractor = PostOpinionExtractor(
        settings=OpinionSettings(enabled=False, min_chars=5), client=client
    )
    report = extractor.run(pg, platforms=["taoguba"])

    assert report.status == "disabled"
    assert report.candidates == 0
    assert client.calls == 0
    assert load_post_analyses(pg) == []


def test_opinion_quote_must_match_body_and_is_cached(pg: psycopg.Connection) -> None:
    _detail_post(pg, "o1", "三达膜放量突破，后市看多，目标价25元，注意节奏。")
    client = FakeClient('{"stance":"看多","horizon":"短线","theme":"放量突破","quote":"后市看多"}')
    extractor = PostOpinionExtractor(
        settings=OpinionSettings(enabled=True, min_chars=5), client=client
    )
    first = extractor.run(pg, platforms=["taoguba"])
    assert first.analyzed == 1
    rows = load_post_analyses(pg)
    assert rows[0]["status"] == "ok"
    assert rows[0]["quote"] == "后市看多"
    assert rows[0]["stance"] == "看多"

    second = extractor.run(pg, platforms=["taoguba"])
    assert second.skipped == 1
    assert client.calls == 1


def test_opinion_rejects_fabricated_quote(pg: psycopg.Connection) -> None:
    _detail_post(pg, "o2", "三达膜放量突破，后市看多，目标价25元，注意节奏。")
    client = FakeClient(
        '{"stance":"看多","horizon":"短线","theme":"突破","quote":"根本不存在的原话"}'
    )
    extractor = PostOpinionExtractor(
        settings=OpinionSettings(enabled=True, min_chars=5), client=client
    )
    report = extractor.run(pg, platforms=["taoguba"])

    assert report.invalid == 1
    rows = load_post_analyses(pg)
    assert rows[0]["status"] == "quote_mismatch"
    assert rows[0]["quote"] == "根本不存在的原话"


def test_parse_opinion_accepts_fenced_json() -> None:
    opinion = parse_opinion(
        '```json\n{"stance":"看空","horizon":"波段","theme":"高位","quote":"减仓"}\n```'
    )
    assert opinion.stance == "看空"
    assert opinion.horizon == "波段"


def test_cli_module_imports() -> None:
    from scripts import social_content

    assert callable(social_content.main)
