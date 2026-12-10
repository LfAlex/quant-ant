"""票 68 回归：作者维度与粉丝快照——榜单解析、未知值语义、幂等、熔断。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import TaogubaProvider
from quant.data.social.base import AuthorMeta, AuthorStat
from quant.data.social.runner import run_social_snapshot
from quant.data.social.store import (
    load_attempts,
    load_author_stats,
    load_authors,
    upsert_author_meta,
    upsert_author_stat,
)

FIXTURES = Path(__file__).parent / "social" / "fixtures"
SCHEMA = "ticket68_test"
TABLES = ("social_author", "social_author_stat", "social_fetch_attempt", "social_post")
STAT_DATE = date(2026, 11, 22)


class FixtureTransport:
    def __init__(self, mapping: dict[str, bytes]) -> None:
        self.mapping = mapping
        self.urls: list[str] = []

    def get(self, url: str, *, headers=None, timeout: float = 10.0) -> bytes:
        self.urls.append(url)
        for needle, body in self.mapping.items():
            if needle in url:
                return body
        return b""


def _fx(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _rank_provider() -> tuple[TaogubaProvider, FixtureTransport]:
    transport = FixtureTransport({"dianzan": _fx("taoguba_rank.html")})
    return TaogubaProvider(transport=transport), transport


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


# ---------------------------------------------------------------- 榜单解析（离线 fixture）


def test_rank_authors_parses_real_fans_and_posts() -> None:
    provider, transport = _rank_provider()
    authors = provider.rank_authors()
    assert len(authors) == 10
    assert authors[0].author_id == "5894557"
    assert authors[0].name == "延边刺客"
    assert authors[0].fans == 130247
    assert authors[0].posts == 1431
    assert authors[0].source == "rank"
    assert "dianzan" in transport.urls[0]
    assert all(a.fans and a.fans > 0 for a in authors)


def test_author_meta_reads_mobile_user_card() -> None:
    body = b'{"status":true,"dto":{"totalFansNum":123,"totalFollowNum":1,"allNum":0}}'
    transport = FixtureTransport({"blogUseMsg": body})
    provider = TaogubaProvider(transport=transport)
    meta = provider.author_meta("14555170")
    assert meta is not None
    assert meta.fans == 123
    assert "blogUseMsg" in transport.urls[0]
    assert "userID=14555170" in transport.urls[0]


def test_author_meta_returns_none_when_fans_unavailable() -> None:
    transport = FixtureTransport({"blogUseMsg": b'{"status":false}'})
    provider = TaogubaProvider(transport=transport)
    assert provider.author_meta("7006389") is None


def test_rank_page_change_returns_empty_not_exception() -> None:
    transport = FixtureTransport({"dianzan": "<html>改版了</html>".encode()})
    provider = TaogubaProvider(transport=transport)
    assert provider.rank_authors() == []


# ---------------------------------------------------------------- 落库语义


def test_author_stat_is_idempotent(pg: psycopg.Connection) -> None:
    stat = AuthorStat("taoguba", "a1", STAT_DATE, 1000, 20, "rank")
    upsert_author_stat(pg, [stat])
    upsert_author_stat(pg, [AuthorStat("taoguba", "a1", STAT_DATE, 2000, 30, "profile")])
    rows = load_author_stats(pg, STAT_DATE)
    assert len(rows) == 1
    assert rows[0]["fans"] == 2000
    assert rows[0]["source"] == "profile"


def test_unknown_fans_never_overwrites_known_value(pg: psycopg.Connection) -> None:
    upsert_author_meta(pg, [_meta("a1", "甲", fans=5000, posts=10, source="rank")])
    upsert_author_meta(pg, [_meta("a1", "甲", fans=None, posts=None, source="profile")])
    rows = load_authors(pg)
    assert rows[0]["latest_fans"] == 5000
    assert rows[0]["latest_posts"] == 10
    assert rows[0]["fans_source"] == "rank"


def test_real_profile_url_wins_and_is_not_downgraded(pg: psycopg.Connection) -> None:
    real = "https://www.tgb.cn/blog/a1-real"
    upsert_author_meta(pg, [_meta("a1", "甲", profile_url=real)])
    assert load_authors(pg)[0]["profile_url"] == real

    upsert_author_meta(pg, [_meta("a1", "甲")])
    assert load_authors(pg)[0]["profile_url"] == real


def test_null_fans_sorts_last(pg: psycopg.Connection) -> None:
    upsert_author_meta(pg, [_meta("a1", "甲", fans=900), _meta("a2", "乙", fans=None)])
    rows = load_authors(pg)
    assert [r["author_id"] for r in rows] == ["a1", "a2"]


def test_ths_creator_url_is_replaced_by_community_home(pg: psycopg.Connection) -> None:
    upsert_author_meta(
        pg,
        [
            _meta(
                "123456789",
                "甲",
                platform="ths",
                profile_url="https://t.10jqka.com.cn/123456789/",
            )
        ],
    )
    assert load_authors(pg, platform="ths")[0]["profile_url"] == (
        "https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid=123456789"
    )


def _meta(
    author_id: str,
    name: str,
    *,
    platform: str = "taoguba",
    fans: int | None = None,
    posts: int | None = None,
    source: str = "rank",
    profile_url: str | None = None,
) -> AuthorMeta:
    return AuthorMeta(
        platform=platform,
        author_id=author_id,
        name=name,
        fans=fans,
        posts=posts,
        source=source,
        profile_url=profile_url,
    )


# ---------------------------------------------------------------- 快照编排


def test_snapshot_writes_rank_and_profile_attempts(pg: psycopg.Connection) -> None:
    transport = FixtureTransport(
        {
            "dianzan": _fx("taoguba_rank.html"),
            "blogUseMsg": b'{"status":false}',
        }
    )
    provider = TaogubaProvider(transport=transport)
    report = run_social_snapshot(pg, provider, stat_date=STAT_DATE, author_ids=["7006389"])
    assert report.rank_authors == 10
    assert report.unknown == 1
    assert report.failed == 0
    rows = load_attempts(pg, biz_date=STAT_DATE)
    kinds = {r["target_kind"] for r in rows}
    assert kinds == {"rank", "profile"}
    assert all(r["status"] in {"ok", "empty"} for r in rows)


def test_snapshot_writes_fans_from_mobile_card(pg: psycopg.Connection) -> None:
    transport = FixtureTransport(
        {
            "dianzan": _fx("taoguba_rank.html"),
            "blogUseMsg": b'{"status":true,"dto":{"totalFansNum":4321}}',
        }
    )
    report = run_social_snapshot(
        pg, TaogubaProvider(transport=transport), stat_date=STAT_DATE, author_ids=["7006389"]
    )
    assert report.known == 1
    profile = [r for r in load_author_stats(pg, STAT_DATE) if r["author_id"] == "7006389"]
    assert profile[0]["fans"] == 4321
    authors = {r["author_id"]: r for r in load_authors(pg, platform="taoguba")}
    assert authors["7006389"]["latest_fans"] == 4321


def test_snapshot_unknown_fans_stays_null(pg: psycopg.Connection) -> None:
    transport = FixtureTransport(
        {"dianzan": _fx("taoguba_rank.html"), "blogUseMsg": b'{"status":false}'}
    )
    run_social_snapshot(
        pg, TaogubaProvider(transport=transport), stat_date=STAT_DATE, author_ids=["7006389"]
    )
    profile = [r for r in load_author_stats(pg, STAT_DATE) if r["author_id"] == "7006389"]
    assert len(profile) == 1
    assert profile[0]["fans"] is None
    assert profile[0]["source"] == "profile"
