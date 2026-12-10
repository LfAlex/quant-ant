"""舆情信号化（P1-6）：个股日度热度聚合、异动判定与只读 API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.core.config import get_settings
from quant.data.social.base import SHANGHAI
from quant.data.social.signals import compute_stock_signals, load_stock_signals

SCHEMA = "social_signal_test"
TABLES = ("social_post", "social_author_score", "social_stock_daily", "stock")
DAY1 = date(2026, 11, 25)
DAY2 = date(2026, 11, 26)
AAA = "000001.SZ"
BBB = "600000.SH"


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
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, %s, %s, '主板', '2000-01-01')",
            [(AAA, "平安银行", "SZ"), (BBB, "浦发银行", "SH"), ("000002.SZ", "万科A", "SZ")],
        )
        cur.executemany(
            "INSERT INTO social_author_score "
            "(platform, author_id, score_date, score, tier) VALUES (%s, %s, %s, %s, 'A')",
            [("ths", "u1", DAY2, 0.8), ("ths", "u2", DAY2, 0.2)],
        )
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


def _at(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=SHANGHAI)


def _seed_posts(
    conn: psycopg.Connection,
    *,
    day: date,
    symbol: str,
    post_ids: list[str],
    author_id: str,
    views: int,
    replies: int = 0,
) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO social_post "
            "(platform, post_id, author_id, symbol, title, url, published_at, "
            "view_count, reply_count, content_hash) "
            "VALUES ('ths', %s, %s, %s, 't', 'https://example.com', %s, %s, %s, 'x')",
            [((post_id), author_id, symbol, _at(day), views, replies) for post_id in post_ids],
        )


def _seed_history(conn: psycopg.Connection, *, symbol: str, heats: list[float]) -> None:
    """按天倒序写入历史热度（heat_z 用），日期从 DAY2 往前推。"""
    with conn.cursor() as cur:
        for offset, heat in enumerate(heats, start=1):
            cur.execute(
                "INSERT INTO social_stock_daily "
                "(trade_date, symbol, posts, authors, heat) "
                "VALUES (%s, %s, 5, 2, %s)",
                (date.fromordinal(DAY2.toordinal() - offset), symbol, heat),
            )


def test_compute_ranks_and_heat_change(schema: psycopg.Connection) -> None:
    _seed_posts(schema, day=DAY1, symbol=AAA, post_ids=["a1", "a2"], author_id="u1", views=20)
    _seed_posts(
        schema, day=DAY1, symbol=BBB, post_ids=[f"b{i}" for i in range(6)], author_id="u2", views=3
    )
    _seed_posts(
        schema,
        day=DAY2,
        symbol=AAA,
        post_ids=[f"a{i}" for i in range(3, 9)],
        author_id="u1",
        views=500,
        replies=5,
    )
    _seed_posts(
        schema,
        day=DAY2,
        symbol=BBB,
        post_ids=[f"b{i}" for i in range(6, 12)],
        author_id="u2",
        views=3,
    )

    summary = compute_stock_signals(schema, trade_date=DAY1)
    assert summary["symbols"] == 2
    summary = compute_stock_signals(schema, trade_date=DAY2)
    assert summary["symbols"] == 2
    assert summary["surges"] == [AAA]

    data = load_stock_signals(schema, day=DAY2)
    first, second = data["items"]
    assert first["symbol"] == AAA
    assert first["name"] == "平安银行"
    assert first["posts"] == 6
    assert first["heat"] > second["heat"]
    assert first["pct_rank"] == 1.0 and second["pct_rank"] == 0.5
    assert first["heat_change"] > 1.5
    assert first["surge"] is True
    assert first["heat_z"] is None  # 历史仅 1 天，不给 z
    assert second["surge"] is False
    # 作者评分权重进热度：u1=0.8 → 每帖乘 1.8，author_weight 按去重作者求和。
    assert first["author_weight"] == pytest.approx(0.8)


def test_surge_requires_min_posts(schema: psycopg.Connection) -> None:
    _seed_posts(schema, day=DAY1, symbol=AAA, post_ids=["x1"], author_id="u1", views=1)
    _seed_posts(
        schema, day=DAY2, symbol=AAA, post_ids=["x2", "x3", "x4"], author_id="u1", views=500
    )

    compute_stock_signals(schema, trade_date=DAY1)
    compute_stock_signals(schema, trade_date=DAY2)
    item = load_stock_signals(schema, day=DAY2)["items"][0]

    assert item["heat_change"] > 1.5
    assert item["surge"] is False  # 不足 min_posts，环比再大也不报异动


def test_heat_z_detects_historical_outlier(schema: psycopg.Connection) -> None:
    _seed_history(schema, symbol=AAA, heats=[8, 9, 10, 11, 12, 10, 9, 11, 10, 9])
    _seed_posts(
        schema,
        day=DAY2,
        symbol=AAA,
        post_ids=[f"z{i}" for i in range(6)],
        author_id="u1",
        views=2000,
        replies=20,
    )

    compute_stock_signals(schema, trade_date=DAY2)
    item = load_stock_signals(schema, day=DAY2)["items"][0]

    assert item["heat_z"] is not None and item["heat_z"] > 2
    assert item["surge"] is True


def test_signals_api_and_symbol_history(schema: psycopg.Connection, client: TestClient) -> None:
    _seed_posts(schema, day=DAY1, symbol=AAA, post_ids=["a1"], author_id="u1", views=10)
    _seed_posts(
        schema,
        day=DAY2,
        symbol=AAA,
        post_ids=[f"a{i}" for i in range(2, 7)],
        author_id="u1",
        views=300,
    )
    compute_stock_signals(schema, trade_date=DAY1)
    compute_stock_signals(schema, trade_date=DAY2)

    payload = client.get("/api/social/signals").json()
    assert payload["date"] == "2026-11-26"
    assert payload["count"] == 1
    assert payload["items"][0]["symbol"] == AAA

    surge_only = client.get("/api/social/signals", params={"surge": "true"}).json()
    assert [item["symbol"] for item in surge_only["items"]] == [AAA]
    assert surge_only["items"][0]["surge"] is True

    history = client.get(f"/api/social/stock/{AAA}/signal").json()
    assert [row["trade_date"] for row in history["items"]] == ["2026-11-25", "2026-11-26"]
    assert history["latest"]["posts"] == 5
