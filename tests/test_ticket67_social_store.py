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
from quant.data.social import SocialAttempt, SocialComment, SocialPost, SocialTopic
from quant.data.social.store import (
    day_window,
    load_attempts,
    load_authors,
    load_known_post_ids,
    load_post_comments,
    load_posts,
    load_stock_topics,
    record_attempt,
    save_stock_topics,
    store_comments,
    store_posts,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket67_test"
TABLES = (
    "social_post",
    "social_author",
    "social_fetch_attempt",
    "social_post_comment",
    "social_stock_topic",
)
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
    profile: str | None = None,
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
        author_profile_url=profile,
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


def test_platform_profile_url_wins_and_is_not_downgraded(pg: psycopg.Connection) -> None:
    """平台带回的真实主页优先；后续没带主页的帖子不能把它降级成按 id 拼的地址。"""
    real = "https://www.tgb.cn/blog/u9"
    store_posts(pg, [_post("p1", author_id="u9", profile=real)])
    assert {row["author_id"]: row for row in load_authors(pg)}["u9"]["profile_url"] == real

    store_posts(pg, [_post("p2", author_id="u9")])
    assert {row["author_id"]: row for row in load_authors(pg)}["u9"]["profile_url"] == real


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


def test_load_posts_joins_author_name_and_derives_tag_title(pg: psycopg.Connection) -> None:
    """作者展示名来自 social_author；标题只有 `$股票(代码)$` 时从正文首行推导。"""
    tagged = SocialPost(
        platform="ths",
        post_id="tag-1",
        author_id="u9",
        author_name="重生之散户一哥",
        url="https://c.10jqka.com.cn/m/post/discussDetail/?contentId=tag-1",
        published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=SYMBOL,
        title="$华东重机(002685)$",
        body="$华东重机(002685)$\n11月27日复盘记录及周一计划\n正文全文",
        images=("https://image.tgb.cn/img/2026/11/26/demo.jpg",),
    )
    store_posts(pg, [tagged])
    row = load_posts(pg, symbol=SYMBOL)[0]

    assert row["author_name"] == "重生之散户一哥"
    assert row["title"] == "11月27日复盘记录及周一计划"
    assert row["body"] == tagged.body
    assert row["images"] == ["https://image.tgb.cn/img/2026/11/26/demo.jpg"]

    # 后续抓取只拿到 ID 当名字时，不能把已有真名覆盖掉。
    retry = SocialPost(
        platform="ths",
        post_id="tag-1",
        author_id="u9",
        author_name="u9",
        url=tagged.url,
        published_at=tagged.published_at,
        symbol=SYMBOL,
        title=tagged.title,
        body=tagged.body,
    )
    store_posts(pg, [retry])
    assert load_posts(pg, symbol=SYMBOL)[0]["author_name"] == "重生之散户一哥"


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


def test_store_posts_refreshes_hot_rank_without_double_counting(pg: psycopg.Connection) -> None:
    hot = SocialPost(
        platform="ths",
        post_id="hot-1",
        author_id="a1",
        author_name="作者甲",
        url="https://t.10jqka.com.cn/post/hot-1",
        published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=SYMBOL,
        title="热榜帖子",
        reply_count=10,
        hot_rank=1,
    )
    assert store_posts(pg, [hot]) == 1
    later = SocialPost(
        platform="ths",
        post_id="hot-1",
        author_id="a1",
        author_name="作者甲",
        url=hot.url,
        published_at=hot.published_at,
        symbol=SYMBOL,
        title=hot.title,
        reply_count=15,
        hot_rank=3,
    )
    assert store_posts(pg, [later]) == 0
    row = load_posts(pg, symbol=SYMBOL)[0]
    assert row["hot_rank"] == 3
    assert row["reply_count"] == 15


def test_store_comments_is_idempotent(pg: psycopg.Connection) -> None:
    comment = SocialComment(
        platform="ths",
        post_id="P1",
        author_id="u1",
        author_name="甲",
        content="看好",
        comment_id="c1",
        published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
    )
    assert store_comments(pg, [comment]) == 1
    assert store_comments(pg, [comment]) == 1
    rows = load_post_comments(pg, platform="ths", post_id="P1")
    assert len(rows) == 1
    assert rows[0]["content"] == "看好"


def test_save_stock_topics_overwrites_same_key(pg: psycopg.Connection) -> None:
    first = SocialTopic(
        platform="ths",
        symbol=SYMBOL,
        topic_date=BIZ_DATE,
        topic_type="scene",
        title="机器人概念",
        talk_num=10,
    )
    later = SocialTopic(
        platform="ths",
        symbol=SYMBOL,
        topic_date=BIZ_DATE,
        topic_type="scene",
        title="机器人概念",
        talk_num=20,
    )
    save_stock_topics(pg, [first])
    save_stock_topics(pg, [later])
    rows = load_stock_topics(pg, SYMBOL)
    assert len(rows) == 1
    assert rows[0]["talk_num"] == 20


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
