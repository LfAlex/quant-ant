"""票 71 回归：社区只读 API——PIT、榜单、健康度、空状态与开关。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant.core.config import get_settings
from quant.data.social import (
    SocialAttempt,
    SocialPost,
    record_attempt,
    store_posts,
)
from quant.data.social.score import score_authors

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket71_test"
TABLES = (
    "social_post",
    "social_author",
    "social_author_score",
    "social_author_stat",
    "social_fetch_attempt",
)
TODAY = date(2026, 11, 27)
SYMBOL = "000001.SZ"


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
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def client(request: pytest.FixtureRequest, pg: psycopg.Connection):
    from quant.api.routers.social import router, social_conn, social_gate

    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[social_conn] = lambda: pg
    app.dependency_overrides[social_gate] = lambda: not request.node.get_closest_marker("disabled")
    return TestClient(app)


def _post(post_id: str, *, published: datetime | None = None, author: str = "a1"):
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=author,
        author_name=author,
        url=f"https://www.tgb.cn/a/{post_id}",
        published_at=published or datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=SYMBOL,
        title="标题",
        view_count=100,
        author_fans=5000,
    )


def test_stock_posts_respects_pit(client: TestClient, pg: psycopg.Connection) -> None:
    store_posts(
        pg,
        [
            _post("old", published=datetime(2026, 11, 20, 9, tzinfo=SHANGHAI)),
            _post("future", published=datetime(2026, 11, 28, 9, tzinfo=SHANGHAI)),
        ],
    )
    response = client.get(
        f"/api/social/stock/{SYMBOL}/posts", params={"until": "2026-11-27T23:59:59+08:00"}
    )
    assert response.status_code == 200
    assert [row["post_id"] for row in response.json()["items"]] == ["old"]


def test_authors_board_is_sorted_and_filtered(client, pg: psycopg.Connection) -> None:
    store_posts(
        pg,
        [_post(f"p{i}", author="a1") for i in range(5)]
        + [_post(f"q{i}", author="a2") for i in range(3)],
    )
    score_authors(pg, score_date=TODAY)
    response = client.get("/api/social/authors")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 2
    assert items[0]["score"] >= items[1]["score"]
    assert items[0]["rank"] == 1
    assert items[0]["name"] == "a1"
    filtered = client.get("/api/social/authors", params={"min_score": 0.99}).json()
    assert filtered["items"] == []


def test_author_detail_includes_recent_posts(client, pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("p1"), _post("p2")])
    response = client.get("/api/social/authors/taoguba/a1")
    assert response.status_code == 200
    body = response.json()
    assert body["author"]["author_id"] == "a1"
    assert {p["post_id"] for p in body["posts"]} == {"p1", "p2"}


def test_unknown_author_returns_404(client) -> None:
    assert client.get("/api/social/authors/taoguba/nobody").status_code == 404


def test_heat_aggregates_daily_counts(client, pg: psycopg.Connection) -> None:
    store_posts(
        pg,
        [
            _post("p1", published=datetime(2026, 11, 25, 9, tzinfo=SHANGHAI)),
            _post("p2", published=datetime(2026, 11, 25, 10, tzinfo=SHANGHAI)),
            _post("p3", published=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI)),
        ],
    )
    items = client.get(f"/api/social/stock/{SYMBOL}/heat").json()["items"]
    assert [(row["date"], row["posts"]) for row in items] == [
        ("2026-11-25", 2),
        ("2026-11-26", 1),
    ]


def test_runs_reports_blocked_as_degraded(client, pg: psycopg.Connection) -> None:
    record_attempt(
        pg,
        SocialAttempt(
            platform="taoguba",
            target_kind="quotes",
            target_id=SYMBOL,
            provider="taoguba",
            biz_date=TODAY,
            status="failed",
            error_kind="blocked",
        ),
    )
    for i in range(3):
        record_attempt(
            pg,
            SocialAttempt(
                platform="taoguba",
                target_kind="quotes",
                target_id=f"00001{i}.SZ",
                provider="taoguba",
                biz_date=TODAY,
                status="skipped",
            ),
        )
    body = client.get("/api/social/runs", params={"date": TODAY.isoformat()}).json()
    assert body["status"] == "degraded"
    assert body["blocked"] == 1
    assert body["skipped"] == 3
    assert body["hint"]


def test_no_attempts_is_not_collected_not_no_discussion(client) -> None:
    body = client.get("/api/social/runs", params={"date": TODAY.isoformat()}).json()
    assert body["status"] == "not_collected"


@pytest.mark.disabled
def test_disabled_gate_returns_empty_everywhere(client, pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("p1")])
    assert client.get("/api/social/authors").json()["items"] == []
    assert client.get(f"/api/social/stock/{SYMBOL}/posts").json()["items"] == []
    assert client.get(f"/api/social/stock/{SYMBOL}/heat").json()["items"] == []
    assert client.get("/api/social/runs").json()["status"] == "not_collected"


def test_empty_database_returns_empty_lists_not_500(client) -> None:
    assert client.get("/api/social/authors").json()["items"] == []
    assert client.get(f"/api/social/stock/{SYMBOL}/posts").status_code == 200
