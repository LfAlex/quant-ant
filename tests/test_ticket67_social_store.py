"""票 67 回归：落库接缝——幂等、PIT、尝试台账、未知粉丝数口径。

沿用票 62 的 PG 测试方式：独立 schema + `LIKE public.* INCLUDING ALL`，打真实 PG；
PG 或表不可用时整文件 skip。
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import SocialAttempt, SocialPost
from quant.data.social.store import (
    day_window,
    load_attempts,
    load_authors,
    load_known_post_ids,
    load_posts,
    record_attempt,
    store_posts,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket67_test"
TABLES = ("social_post", "social_author", "social_fetch_attempt")
BIZ_DATE = date(2026, 11, 27)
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


def _post(
    post_id: str = "p1",
    *,
    author_id: str = "a1",
    published: datetime | None = None,
    fans: int | None = None,
) -> SocialPost:
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=author_id,
        author_name="作者甲",
        url=f"https://www.tgb.cn/a/{post_id}",
        published_at=published or datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=SYMBOL,
        title="帖子标题",
        author_fans=fans,
    )


def _attempt(status: str, *, target_id: str = SYMBOL, error_kind: str | None = None):
    return SocialAttempt(
        platform="taoguba",
        target_kind="quotes",
        target_id=target_id,
        provider="taoguba",
        biz_date=BIZ_DATE,
        status=status,
        error_kind=error_kind,
    )


def test_day_window_is_left_open_right_closed() -> None:
    start, end = day_window(BIZ_DATE)
    assert start.tzinfo == SHANGHAI
    assert (end - start) == timedelta(days=1)


def test_store_posts_is_idempotent(pg: psycopg.Connection) -> None:
    first = store_posts(pg, [_post("p1"), _post("p2", author_id="a2")])
    second = store_posts(pg, [_post("p1"), _post("p2", author_id="a2")])
    assert first == 2
    assert second == 0
    assert len(load_posts(pg, symbol=SYMBOL)) == 2


def test_unknown_fans_is_null_not_zero(pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("p1", fans=None), _post("p2", author_id="a2", fans=12000)])
    authors = {row["author_id"]: row for row in load_authors(pg)}
    assert authors["a1"]["latest_fans"] is None
    assert authors["a2"]["latest_fans"] == 12000
    # NULL 排在有值作者后面，不能被当成 0 挤到中段
    assert [row["author_id"] for row in load_authors(pg)] == ["a2", "a1"]


def test_load_posts_respects_pit(pg: psycopg.Connection) -> None:
    today = datetime(2026, 11, 27, 15, tzinfo=SHANGHAI)
    store_posts(
        pg,
        [
            _post("old", published=datetime(2026, 11, 20, 9, tzinfo=SHANGHAI)),
            _post("future", published=today + timedelta(days=1)),
        ],
    )
    rows = load_posts(pg, symbol=SYMBOL, until=today)
    assert [row["post_id"] for row in rows] == ["old"]


def test_attempt_ledger_upserts_same_key(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("failed", error_kind="blocked"))
    record_attempt(pg, _attempt("ok"))
    rows = load_attempts(pg, biz_date=BIZ_DATE)
    assert len(rows) == 1
    assert rows[0]["status"] == "ok"
    assert rows[0]["error_kind"] is None


def test_attempt_ledger_keeps_empty_and_failed_separate(pg: psycopg.Connection) -> None:
    record_attempt(pg, _attempt("empty", target_id="111111.SZ"))
    record_attempt(pg, _attempt("failed", target_id="222222.SZ", error_kind="parse"))
    rows = {row["target_id"]: row["status"] for row in load_attempts(pg, biz_date=BIZ_DATE)}
    assert rows == {"111111.SZ": "empty", "222222.SZ": "failed"}


def test_known_post_ids_feeds_incremental_stop(pg: psycopg.Connection) -> None:
    store_posts(pg, [_post("p1"), _post("p2")])
    assert load_known_post_ids(pg, "taoguba", SYMBOL) == frozenset({"p1", "p2"})
    assert load_known_post_ids(pg, "ths", SYMBOL) == frozenset()


def test_strip_nul_cleans_nested_text() -> None:
    """离线：真实站点脏数据在模型层就清掉，递归覆盖 raw。"""
    from quant.data.social.base import sanitize_value, strip_nul

    assert strip_nul("a\x00b") == "ab"
    assert sanitize_value({"k": "x\x00y", "nested": ["a\x00", {"z": "\x00"}]}) == {
        "k": "xy",
        "nested": ["a", {"z": ""}],
    }


def test_nul_bytes_do_not_break_batch_insert(pg: psycopg.Connection) -> None:
    """回归：2026-11-27 首次真实采集因正文 NUL 抛 DataError、整批回滚。"""
    post = SocialPost(
        platform="taoguba",
        post_id="nul-1",
        author_id="a-nul",
        author_name="作者\x00甲",
        url="https://www.tgb.cn/a/nul-1",
        published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=SYMBOL,
        title="标题\x00带 NUL",
        body="正文\x00含空字节",
        raw={
            "subject": "原始\x00标题",
            "nested": {"body": "嵌套\x00正文"},
            "items": ["a\x00", "b"],
        },
    )
    assert "\x00" not in (post.title or "")
    assert "\x00" not in (post.body or "")
    assert "\x00" not in str(post.raw)
    assert store_posts(pg, [post]) == 1

    rows = load_posts(pg, symbol=SYMBOL)
    assert len(rows) == 1
    assert rows[0]["title"] == "标题带 NUL"
    assert rows[0]["body"] == "正文含空字节"
    with pg.cursor() as cur:
        cur.execute("SELECT raw::text FROM social_post WHERE post_id = %s", ("nul-1",))
        raw_text = cur.fetchone()[0]
    assert "\\u0000" not in raw_text
