"""票 71 回归：社区只读 API——PIT、榜单、健康度、空状态与开关。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.data.social import (
    SocialAttempt,
    SocialComment,
    SocialPost,
    SocialTopic,
    record_attempt,
    save_stock_topics,
    store_comments,
    store_posts,
)
from quant.data.social.score import score_authors

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket71_test"
TABLES = (
    "stock",
    "trade_calendar",
    "social_post",
    "social_author",
    "social_author_score",
    "social_author_stat",
    "social_fetch_attempt",
    "social_post_comment",
    "social_stock_topic",
    "social_watch",
    "social_universe",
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


def _post(
    post_id: str,
    *,
    published: datetime | None = None,
    author: str = "a1",
    author_fans: int = 5000,
    symbol: str = SYMBOL,
):
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=author,
        author_name=author,
        url=f"https://www.tgb.cn/a/{post_id}",
        published_at=published or datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=symbol,
        title="标题",
        view_count=100,
        author_fans=author_fans,
    )


def test_symbol_coverage_explains_scope(client: TestClient, pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("only")])
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO social_universe (symbol, first_selected, last_selected, sources)"
            " VALUES (%s, %s, %s, %s)",
            ("603960.SH", TODAY, TODAY, Jsonb(["hot_rank"])),
        )
    seen = client.get(f"/api/social/stock/{SYMBOL}/coverage").json()
    assert seen["post_count"] == 1
    assert seen["latest_post_at"].startswith("2026-11-26")
    assert seen["in_universe"] is False
    scoped = client.get("/api/social/stock/603960.SH/coverage").json()
    assert scoped["post_count"] == 0
    assert scoped["latest_post_at"] is None
    assert scoped["in_universe"] is True
    assert scoped["last_selected"] == TODAY.isoformat()
    assert scoped["sources"] == ["hot_rank"]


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
    assert items[0]["profile_url"] == "https://www.tgb.cn/blog/a1"
    filtered = client.get("/api/social/authors", params={"min_score": 0.99}).json()
    assert filtered["items"] == []


def test_authors_board_supports_fans_score_and_breadth_sort(
    client: TestClient, pg: psycopg.Connection
) -> None:
    store_posts(
        pg,
        [_post(f"p{i}", author="a1", author_fans=100) for i in range(5)]
        + [_post(f"q{i}", author="a2", author_fans=9000) for i in range(3)]
        + [_post("q3", author="a2", symbol="600000.SH")],
    )
    score_authors(pg, score_date=TODAY)

    default = client.get("/api/social/authors").json()["items"]
    assert [row["author_id"] for row in default] == ["a2", "a1"]
    assert default[0]["latest_fans"] == 9000

    by_score = client.get("/api/social/authors", params={"sort": "score"}).json()["items"]
    scores = [row["score"] for row in by_score]
    assert scores == sorted(scores, reverse=True)

    by_breadth = client.get(
        "/api/social/authors", params={"sort": "breadth", "order": "asc"}
    ).json()["items"]
    breadth = [row["breadth_score"] for row in by_breadth if row["breadth_score"] is not None]
    assert breadth == sorted(breadth)

    assert client.get("/api/social/authors", params={"sort": "rank"}).status_code == 422
    assert client.get("/api/social/authors", params={"order": "up"}).status_code == 422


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


def test_stock_posts_filters_by_platform(client, pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("p1")])
    assert client.get(f"/api/social/stock/{SYMBOL}/posts").json()["count"] == 1
    taoguba = client.get(f"/api/social/stock/{SYMBOL}/posts", params={"platform": "taoguba"}).json()
    assert taoguba["count"] == 1
    assert (
        client.get(f"/api/social/stock/{SYMBOL}/posts", params={"platform": "ths"}).json()["count"]
        == 0
    )
    assert (
        client.get(f"/api/social/stock/{SYMBOL}/posts", params={"platform": "nope"}).status_code
        == 400
    )


def test_post_comments_are_ordered_newest_first(client, pg: psycopg.Connection) -> None:
    store_comments(
        pg,
        [
            SocialComment(
                platform="ths",
                post_id="P1",
                author_id="u1",
                author_name="甲",
                content="早的评论",
                comment_id="c1",
                published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
            ),
            SocialComment(
                platform="ths",
                post_id="P1",
                author_id="u2",
                author_name="乙",
                content="晚的评论",
                comment_id="c2",
                published_at=datetime(2026, 11, 26, 10, tzinfo=SHANGHAI),
            ),
        ],
    )
    body = client.get(
        f"/api/social/stock/{SYMBOL}/posts/P1/comments", params={"platform": "ths"}
    ).json()
    assert [row["content"] for row in body["items"]] == ["晚的评论", "早的评论"]
    assert body["count"] == 2


def test_stock_topics_support_pit(client, pg: psycopg.Connection) -> None:
    save_stock_topics(
        pg,
        [
            SocialTopic(
                platform="ths",
                symbol=SYMBOL,
                topic_date=date(2026, 11, 25),
                topic_type="scene",
                title="机器人概念",
                talk_num=1000,
            ),
            SocialTopic(
                platform="ths",
                symbol=SYMBOL,
                topic_date=date(2026, 11, 28),
                topic_type="vote",
                title="下周怎么走",
                talk_num=88,
            ),
        ],
    )
    body = client.get(f"/api/social/stock/{SYMBOL}/topics", params={"date": "2026-11-27"}).json()
    assert [row["title"] for row in body["items"]] == ["机器人概念"]
    everything = client.get(f"/api/social/stock/{SYMBOL}/topics").json()
    assert everything["count"] == 2


def test_watch_add_list_and_board_flag(client) -> None:
    created = client.post(
        "/api/social/watch",
        json={
            "platform": "taoguba",
            "author_id": "14555170",
            "author_name": "我叫江哥",
            "profile_url": "https://www.tgb.cn/blog/14555170",
        },
    )
    assert created.status_code == 201
    assert created.json()["item"]["baseline_at"] is None

    listed = client.get("/api/social/watch").json()
    assert listed["count"] == 1
    assert listed["items"][0]["author_name"] == "我叫江哥"

    board = client.get("/api/social/authors").json()["items"]
    row = next(item for item in board if item["author_id"] == "14555170")
    assert row["watching"] is True

    removed = client.delete("/api/social/watch/taoguba/14555170")
    assert removed.status_code == 200
    assert client.get("/api/social/watch").json()["items"] == []
    assert client.delete("/api/social/watch/taoguba/14555170").status_code == 404


def test_watch_rejects_unknown_platform(client) -> None:
    response = client.post("/api/social/watch", json={"platform": "weibo", "author_id": "x"})
    assert response.status_code == 400


def test_hot_posts_rank_by_heat_with_tags_and_mentions(client, pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date)"
            " VALUES (%s, %s, %s, %s, %s)",
            [
                (SYMBOL, "平安银行", "SZ", "主板", date(1991, 4, 3)),
                ("603960.SH", "克来机电", "SH", "主板", date(2017, 3, 14)),
                ("688827.SH", "钶锐锶", "SH", "科创板", date(2026, 11, 10)),
            ],
        )
    store_posts(
        pg,
        [
            SocialPost(
                platform="ths",
                post_id="hot1",
                author_id="a1",
                author_name="a1",
                url="https://t.10jqka.com.cn/post/hot1",
                published_at=datetime(2026, 11, 26, 10, tzinfo=SHANGHAI),
                symbol=SYMBOL,
                title="复盘：机器人方向",
                body="今天 603960.SH 很强，也看 $钶锐锶(688827)$",
                view_count=1000,
                reply_count=10,
                useful_count=5,
            ),
            SocialPost(
                platform="taoguba",
                post_id="hot2",
                author_id="a2",
                author_name="a2",
                url="https://www.tgb.cn/a/hot2",
                published_at=datetime(2026, 11, 26, 20, tzinfo=SHANGHAI),
                symbol="603960.SH",
                title="晚间闲聊",
                body="随便聊聊",
                view_count=10,
            ),
        ],
    )

    window = {"since": "2026-11-26T00:00:00+08:00", "until": "2026-11-27T00:00:00+08:00"}
    payload = client.get("/api/social/posts/hot", params=window).json()
    items = payload["items"]
    assert payload["since"] == window["since"]
    assert payload["until"] == window["until"]
    assert [item["post_id"] for item in items] == ["hot1", "hot2"]
    assert items[0]["heat"] == 1000 + 3 * 10 + 2 * 5
    assert items[0]["tags"] == ["复盘", "实盘讨论"]
    assert items[1]["tags"] == []
    assert items[0]["stocks"][0] == {"symbol": SYMBOL, "name": "平安银行"}
    assert {"symbol": "603960.SH", "name": "克来机电"} in items[0]["stocks"]
    assert {"symbol": "688827.SH", "name": "钶锐锶"} in items[0]["stocks"]

    filtered = client.get("/api/social/posts/hot", params={"platform": "taoguba", **window}).json()
    assert [item["post_id"] for item in filtered["items"]] == ["hot2"]


def test_hot_posts_default_window_covers_previous_trade_day(client, pg: psycopg.Connection) -> None:
    today = datetime.now(SHANGHAI).date()
    prev_day = today - timedelta(days=4)
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(today - timedelta(days=9),), (prev_day,), (today,)],
        )
    store_posts(
        pg,
        [
            _post("prev", published=datetime.combine(prev_day, time(10), SHANGHAI)),
            _post("today", published=datetime.combine(today, time(0, 5), SHANGHAI)),
            _post(
                "stale",
                published=datetime.combine(today - timedelta(days=9), time(10), SHANGHAI),
            ),
        ],
    )

    payload = client.get("/api/social/posts/hot").json()

    expected_since = datetime.combine(prev_day, time.min, SHANGHAI).isoformat()
    assert payload["since"] == expected_since
    assert [item["post_id"] for item in payload["items"]] == ["today", "prev"]


def test_hot_posts_filter_by_tag(client, pg: psycopg.Connection) -> None:
    window = {"since": "2026-11-26T00:00:00+08:00", "until": "2026-11-27T00:00:00+08:00"}

    def post(post_id: str, hour: int, *, title: str = "标题", views: int = 100) -> SocialPost:
        return SocialPost(
            platform="taoguba",
            post_id=post_id,
            author_id="a1",
            author_name="a1",
            url=f"https://www.tgb.cn/a/{post_id}",
            published_at=datetime(2026, 11, 26, hour, tzinfo=SHANGHAI),
            title=title,
            body="正文",
            view_count=views,
        )

    store_posts(
        pg,
        [
            post("review", 10, title="复盘：机器人方向", views=300),
            post("live", 10, views=200),
            post("night", 20, views=100),
        ],
    )

    reviews = client.get("/api/social/posts/hot", params={"tag": "复盘", **window}).json()
    assert [item["post_id"] for item in reviews["items"]] == ["review"]
    assert reviews["tag"] == "复盘"

    lives = client.get("/api/social/posts/hot", params={"tag": "实盘讨论", **window}).json()
    assert [item["post_id"] for item in lives["items"]] == ["review", "live"]

    assert client.get("/api/social/posts/hot", params={"tag": "乱写", **window}).status_code == 400
