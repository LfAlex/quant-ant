"""社区舆情扩展回归：人气个股榜、高人气帖子、作者持仓抽取与胜率。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta

import pandas as pd
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.core.config import get_settings
from quant.data.social.base import SHANGHAI, SocialPost, StockRank, ticker_to_symbol
from quant.data.social.holdings import StockHit, extract_hits
from quant.data.social.performance import returns_for
from quant.data.social.store import (
    load_author_stocks,
    load_posts,
    load_rank_concept_heat,
    load_stock_ranks,
    save_author_stocks,
    save_stock_ranks,
    store_posts,
)

SCHEMA = "social_ext_test"
TABLES = (
    "social_post",
    "social_author",
    "social_author_score",
    "social_author_stat",
    "social_fetch_attempt",
    "social_stock_rank",
    "social_author_stock",
)
SYMBOL = "000001.SZ"
TODAY = date(2026, 11, 27)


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
                    pytest.skip(f"public.{table} 不存在")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def schema(pg: psycopg.Connection) -> Iterator[psycopg.Connection]:
    with pg.cursor() as cur:
        cur.execute(f"SET search_path TO {SCHEMA}")
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield pg
    with pg.cursor() as cur:
        cur.execute("SET search_path TO public")


@pytest.fixture
def client(schema: psycopg.Connection):
    from quant.api.routers.social import router, social_conn, social_gate

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[social_conn] = lambda: schema
    app.dependency_overrides[social_gate] = lambda: True
    return TestClient(app)


def _rank(board: str, rank: int, symbol: str, name: str, concepts=()) -> StockRank:
    return StockRank(
        platform="ths",
        board=board,
        rank_date=TODAY,
        symbol=symbol,
        name=name,
        rank=rank,
        heat=1000 - rank,
        change_pct=1.5,
        rank_change=1,
        concepts=concepts,
    )


def test_ticker_to_symbol_handles_platform_and_bare_codes() -> None:
    assert ticker_to_symbol("sh603960") == "603960.SH"
    assert ticker_to_symbol("sz000001") == "000001.SZ"
    assert ticker_to_symbol("bj430047") == "430047.BJ"
    assert ticker_to_symbol("600410") == "600410.SH"
    assert ticker_to_symbol("002242") == "002242.SZ"
    assert ticker_to_symbol("bad") == ""


def test_stock_rank_rejects_bad_symbol() -> None:
    with pytest.raises(ValueError):
        StockRank("ths", "hot_day", TODAY, "000001", "x", 1)


def test_extract_hits_separates_focus_and_holding() -> None:
    posts = [
        {
            "platform": "taoguba",
            "author_id": "u1",
            "post_id": "p1",
            "published_at": datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
            "symbol": "000001.SZ",
            "title": "谈谈银行股",
            "body": "今天买入贵州茅台，长期持有",
        }
    ]
    hits = extract_hits(
        posts,
        by_name={"贵州茅台": "600519.SH"},
        by_code={"000001": "000001.SZ", "600519": "600519.SH"},
    )
    signals = {(hit.symbol, hit.signal) for hit in hits}
    assert ("000001.SZ", "focus") in signals
    assert ("600519.SH", "holding") in signals
    assert all(isinstance(hit, StockHit) for hit in hits)


def test_returns_for_uses_only_available_future_bars() -> None:
    index = pd.to_datetime(["2026-11-20", "2026-11-23", "2026-11-24"])
    series = pd.Series([10.0, 11.0, 12.0], index=index)
    assert returns_for(series, (1, 5)) == {1: pytest.approx(0.1), 5: None}


def test_rank_store_upsert_and_concept_heat(schema: psycopg.Connection) -> None:
    save_stock_ranks(
        schema,
        [
            _rank("hot_day", 1, "600519.SH", "贵州茅台", ("白酒", "消费")),
            _rank("hot_day", 2, "000001.SZ", "平安银行", ("白酒",)),
        ],
    )
    save_stock_ranks(schema, [_rank("hot_day", 1, "600519.SH", "贵州茅台", ("白酒",))])

    rows = load_stock_ranks(schema, platform="ths", board="hot_day")
    assert len(rows) == 2
    assert next(row for row in rows if row["symbol"] == "600519.SH")["rank"] == 1
    concepts = {item["concept"]: item["stocks"] for item in load_rank_concept_heat(schema)}
    # 重跑覆盖同一行，旧标签不残留。
    assert concepts == {"白酒": 2}


def test_hot_posts_sorted_by_engagement(schema: psycopg.Connection) -> None:
    def post(post_id: str, views: int, replies: int, day: int) -> SocialPost:
        return SocialPost(
            platform="taoguba",
            post_id=post_id,
            author_id="u1",
            author_name="u1",
            url=f"https://tgb.cn/a/{post_id}",
            published_at=datetime(2026, 11, 25 + day, 9, tzinfo=SHANGHAI),
            symbol=SYMBOL,
            title=post_id,
            view_count=views,
            reply_count=replies,
        )

    store_posts(schema, [post("loud", 10, 100, 1), post("quiet", 100, 0, 2)])
    recent = load_posts(schema, symbol=SYMBOL, sort="recent")
    hot = load_posts(schema, symbol=SYMBOL, sort="hot")
    assert [row["post_id"] for row in recent] == ["quiet", "loud"]
    assert [row["post_id"] for row in hot] == ["loud", "quiet"]
    with pytest.raises(ValueError):
        load_posts(schema, sort="unknown")


def test_author_stock_store_upserts(schema: psycopg.Connection) -> None:
    hit = StockHit("taoguba", "u1", "600519.SH", "holding", TODAY, "p1", "买入", "今天买入贵州茅台")
    save_author_stocks(schema, [hit])
    save_author_stocks(
        schema,
        [
            StockHit(
                "taoguba",
                "u1",
                "600519.SH",
                "holding",
                TODAY + timedelta(days=1),
                "p2",
                "持有",
                "继续持有",
            )
        ],
    )
    rows = load_author_stocks(schema, platform="taoguba", author_id="u1")
    assert len(rows) == 1
    assert rows[0]["hits"] == 2
    assert rows[0]["first_seen"] == TODAY.isoformat()
    assert rows[0]["last_seen"] == (TODAY + timedelta(days=1)).isoformat()
    assert len(rows[0]["evidence"]) == 2


def test_hot_stocks_api(schema: psycopg.Connection, client: TestClient) -> None:
    save_stock_ranks(schema, [_rank("hot_day", 1, "600519.SH", "贵州茅台", ("白酒",))])
    response = client.get("/api/social/hot-stocks", params={"platform": "ths", "board": "hot_day"})
    assert response.status_code == 200
    assert response.json()["items"][0]["symbol"] == "600519.SH"
    assert client.get("/api/social/hot-stocks", params={"board": "bogus"}).status_code == 400


class _FakeTransport:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def get(self, url: str, *, headers=None, timeout: float = 10.0) -> bytes:
        return self.body


def test_taoguba_rank_parser_maps_symbol_and_concepts() -> None:
    from quant.data.social.providers.taoguba import TaogubaProvider

    body = (
        b'{"status":true,"dto":[{"fullCode":"sz002579","stockName":"\xe4\xb8\xad\xe4\xba\xac\xe7\x94\xb5\xe5\xad\x90",'
        b'"ranking":1,"popularValue":50,"continuenum":8,'
        b'"gnList":[{"gnName":"AI\xe7\xa1\xac\xe4\xbb\xb6"}]}]}'
    )
    provider = TaogubaProvider(transport=_FakeTransport(body))  # type: ignore[arg-type]
    rows = provider.rank_stocks("popular_24h", TODAY)
    assert rows[0].symbol == "002579.SZ"
    assert rows[0].rank == 1
    assert rows[0].heat == 50
    assert rows[0].concepts == ("AI硬件",)
    assert rows[0].extra["continuenum"] == 8


def test_ths_rank_parser_accepts_zero_status() -> None:
    from quant.data.social.providers.ths import ThsProvider

    body = (
        b'{"status_code":0,"data":{"stock_list":[{"code":"600410","name":"\xe5\x8d\x8e\xe8\x83\xb1\xe5\xa4\xa9\xe6\x88\x90",'
        b'"order":2,"rate":"985763.0","rise_and_fall":10.0,"hot_rank_chg":3,'
        b'"tag":{"concept_tag":["\xe4\xba\x91\xe8\xae\xa1\xe7\xae\x97"],"popularity_tag":"\xe6\x8c\x81\xe7\xbb\xad\xe4\xb8\x8a\xe6\xa6\x9c"}}]}}'
    )
    provider = ThsProvider(http=_FakeTransport(body), api_url="http://example.invalid")  # type: ignore[arg-type]
    rows = provider.rank_stocks("hot_day", TODAY)
    assert rows[0].symbol == "600410.SH"
    assert rows[0].rank == 2
    assert rows[0].change_pct == pytest.approx(10.0)
    assert rows[0].rank_change == 3
    assert rows[0].concepts == ("云计算",)


def test_rank_runner_marks_failed_board_without_stopping_others() -> None:
    from quant.data.social.runner import run_social_stock_rank

    class _Provider:
        platform = "taoguba"
        name = "taoguba"

        def rank_stocks(self, board: str, rank_date: date):
            if board == "popular_1h":
                raise RuntimeError("boom")
            return [_rank(board, 1, "600519.SH", "贵州茅台")]

    report = run_social_stock_rank(None, [_Provider()], rank_date=TODAY, dry_run=True)  # type: ignore[list-item]
    assert report.boards == 2
    assert report.ok == 1
    assert report.failed == 1
    assert report.failures[0]["board"] == "popular_1h"
