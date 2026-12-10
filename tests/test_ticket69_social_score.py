"""票 69 回归：博主评分——三档降级、命中广度冷启动、样本量护栏、确定性。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import SocialPost, store_posts
from quant.data.social.base import AuthorStat
from quant.data.social.score import score_authors
from quant.data.social.store import load_scores, upsert_author_stat

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket69_test"
TABLES = (
    "social_post",
    "social_author",
    "social_author_stat",
    "social_author_score",
    "social_post_comment",
    "social_stock_topic",
)
SCORE_DATE = date(2026, 11, 27)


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


def _posts(author_id: str, symbols: int, *, views: int = 100, fans: int | None = None):
    base = datetime(2026, 11, 26, 9, tzinfo=SHANGHAI)
    return [
        SocialPost(
            platform="taoguba",
            post_id=f"{author_id}-{i}",
            author_id=author_id,
            author_name=author_id,
            url=f"https://www.tgb.cn/a/{author_id}-{i}",
            published_at=base - timedelta(hours=i),
            symbol=f"{600000 + i:06d}.SH",
            title="标题",
            view_count=views,
            author_fans=fans,
        )
        for i in range(symbols)
    ]


def test_c_tier_promotes_breadth_author_without_fans(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("wide", 8, views=500))
    store_posts(pg, _posts("narrow", 3, views=500))
    score_authors(pg, score_date=SCORE_DATE)
    rows = {r["author_id"]: r for r in load_scores(pg, SCORE_DATE)}
    assert rows["wide"]["tier"] == "C"
    assert rows["wide"]["score"] > rows["narrow"]["score"]
    assert rows["wide"]["rank"] < rows["narrow"]["rank"]
    assert rows["wide"]["breadth_score"] > rows["narrow"]["breadth_score"]


def test_single_post_author_is_excluded(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("one", 1, views=999999))
    score_authors(pg, score_date=SCORE_DATE)
    assert load_scores(pg, SCORE_DATE) == []


def test_a_tier_uses_fans(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("big", 3, fans=100000))
    store_posts(pg, _posts("small", 3, fans=10))
    score_authors(pg, score_date=SCORE_DATE)
    rows = {r["author_id"]: r for r in load_scores(pg, SCORE_DATE)}
    assert rows["big"]["tier"] == "A"
    assert rows["big"]["score"] > rows["small"]["score"]
    assert rows["big"]["fans_score"] > rows["small"]["fans_score"]


def test_b_tier_uses_rank_snapshot_when_latest_fans_missing(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("ranked", 3))
    # 维表 latest_fans 仍为 NULL，但历史榜单快照有粉丝数
    upsert_author_stat(
        pg, [AuthorStat("taoguba", "ranked", date(2026, 11, 22), 50000, 100, "rank")]
    )
    score_authors(pg, score_date=SCORE_DATE)
    rows = {r["author_id"]: r for r in load_scores(pg, SCORE_DATE)}
    assert rows["ranked"]["tier"] == "B"
    assert rows["ranked"]["fans_score"] is not None


def test_score_is_deterministic_and_idempotent(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("a", 5, views=200) + _posts("b", 4, views=50))
    score_authors(pg, score_date=SCORE_DATE)
    first = load_scores(pg, SCORE_DATE)
    score_authors(pg, score_date=SCORE_DATE)
    assert load_scores(pg, SCORE_DATE) == first


def test_detail_explains_score(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("a", 5))
    score_authors(pg, score_date=SCORE_DATE)
    detail = load_scores(pg, SCORE_DATE)[0]["detail"]
    assert detail["tier"] in {"A", "B", "C"}
    assert detail["sample_posts"] == 5
    assert detail["sample_symbols"] == 5
    assert {"fans", "activity", "engage", "breadth"} <= set(detail["raw"])


def test_ranks_are_per_platform(pg: psycopg.Connection) -> None:
    store_posts(pg, _posts("a", 4))
    ths = [
        SocialPost(
            platform="ths",
            post_id=f"ths-{i}",
            author_id="t1",
            author_name="t1",
            url=f"https://t.10jqka.com.cn/a/{i}",
            published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
            symbol=f"00000{i}.SZ",
            title="标题",
        )
        for i in range(4)
    ]
    store_posts(pg, ths)
    score_authors(pg, score_date=SCORE_DATE)
    rows = load_scores(pg, SCORE_DATE)
    assert {r["platform"] for r in rows} == {"taoguba", "ths"}
    assert {r["rank"] for r in rows} == {1}


def test_track_skeleton_reports_unimplemented_without_requests(pg: psycopg.Connection) -> None:
    from quant.data.social.runner import run_social_track

    class NoTimeline:
        platform = "taoguba"
        name = "taoguba"

    report = run_social_track(pg, NoTimeline(), score_date=SCORE_DATE)
    assert report.unimplemented is True
    assert report.authors == 0
