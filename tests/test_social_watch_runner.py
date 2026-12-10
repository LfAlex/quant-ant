"""票 72 回归：博主监听——首检基线、新帖提醒、未来帖、失败留痕与监听标记。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import FetchOutcome, SocialPost
from quant.data.social.runner import run_social_watch
from quant.data.social.store import (
    load_author_board,
    load_posts,
    load_watches,
    remove_watch,
    upsert_watch,
)
from quant.data.social.transport import TransportError

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "social_watch_runner_test"
TABLES = (
    "social_post",
    "social_author",
    "social_author_score",
    "social_fetch_attempt",
    "social_watch",
)
BIZ_DATE = date(2026, 11, 29)
AUTHOR = "14555170"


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
                    pytest.skip(f"public.{table} 不存在，先跑 migrate_social_watch_20261129.sql")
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


def _post(post_id: str, *, published: datetime, title: str = "标题") -> SocialPost:
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id=AUTHOR,
        author_name="我叫江哥",
        author_profile_url=f"https://www.tgb.cn/blog/{AUTHOR}",
        url=f"https://www.tgb.cn/a/{post_id}",
        published_at=published,
        title=title,
    )


class StubProvider:
    platform = "taoguba"
    name = "taoguba"

    def __init__(self, outcomes: list[FetchOutcome | Exception]) -> None:
        self.outcomes = outcomes
        self.calls: list[dict] = []

    def timeline(self, author_id, **kwargs):
        self.calls.append({"author_id": author_id, **kwargs})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class StubNotify:
    def __init__(self) -> None:
        self.messages: list = []

    def __call__(self, message):
        self.messages.append(message)
        return SimpleNamespace(ok=True, deduped=False)


def _outcome(*posts: SocialPost) -> FetchOutcome:
    return FetchOutcome(status="ok" if posts else "empty", items=posts, pages=1, authors=())


def test_first_check_baselines_then_alerts_only_new(pg: psycopg.Connection) -> None:
    now = datetime.now(SHANGHAI)
    upsert_watch(pg, platform="taoguba", author_id=AUTHOR, author_name="我叫江哥")
    provider = StubProvider(
        [
            _outcome(
                _post("p2", published=now - timedelta(hours=1), title="第二条"),
                _post("p1", published=now - timedelta(hours=2), title="第一条"),
            ),
            _outcome(
                _post("p3", published=now - timedelta(minutes=30), title="新帖"),
                _post("p2", published=now - timedelta(hours=1), title="第二条"),
                _post("p1", published=now - timedelta(hours=2), title="第一条"),
            ),
        ]
    )
    notify = StubNotify()

    first = run_social_watch(pg, [provider], biz_date=BIZ_DATE, lookback_days=3, notify=notify)
    assert first.baseline == 1
    assert first.inserted == 2
    assert first.new_items == 0
    assert notify.messages == []
    watch = load_watches(pg, platforms=["taoguba"])[0]
    assert watch["baseline_at"] is not None
    assert watch["last_new_at"] is None

    second = run_social_watch(pg, [provider], biz_date=BIZ_DATE, lookback_days=3, notify=notify)
    assert second.baseline == 0
    assert second.new_items == 1
    assert second.inserted == 1
    assert second.notified == 1
    assert len(notify.messages) == 1
    message = notify.messages[0]
    assert message.kind == "alert"
    assert "新帖" in message.text
    assert message.dedupe_key == "social_watch:taoguba:14555170:p3"
    assert load_watches(pg, platforms=["taoguba"])[0]["last_new_at"] is not None


def test_future_post_is_ignored(pg: psycopg.Connection) -> None:
    now = datetime.now(SHANGHAI)
    upsert_watch(pg, platform="taoguba", author_id=AUTHOR, author_name="我叫江哥")
    provider = StubProvider(
        [
            _outcome(
                _post("future", published=now + timedelta(days=1)),
                _post("now", published=now - timedelta(minutes=5)),
            )
        ]
    )
    report = run_social_watch(pg, [provider], biz_date=BIZ_DATE, lookback_days=3)
    assert report.inserted == 1
    assert [row["post_id"] for row in load_posts(pg, platform="taoguba")] == ["now"]


def test_board_marks_watching_and_remove(pg: psycopg.Connection) -> None:
    upsert_watch(
        pg,
        platform="taoguba",
        author_id=AUTHOR,
        author_name="我叫江哥",
        profile_url="https://www.tgb.cn/blog/14555170",
    )
    board = load_author_board(pg, platform="taoguba")
    assert [(row["author_id"], row["watching"]) for row in board] == [(AUTHOR, True)]
    assert remove_watch(pg, platform="taoguba", author_id=AUTHOR) is True
    assert load_author_board(pg, platform="taoguba")[0]["watching"] is False
    assert remove_watch(pg, platform="taoguba", author_id=AUTHOR) is False


def test_failure_writes_health(pg: psycopg.Connection) -> None:
    upsert_watch(pg, platform="taoguba", author_id=AUTHOR, author_name="我叫江哥")
    provider = StubProvider([TransportError("HTTP 429", kind="blocked", status=429)])
    report = run_social_watch(pg, [provider], biz_date=BIZ_DATE, lookback_days=3)
    assert report.failed == 1
    assert report.blocked == 1
    assert report.baseline == 0
    watch = load_watches(pg, platforms=["taoguba"])[0]
    assert watch["last_status"] == "failed"
    assert "HTTP 429" in watch["last_error"]
    assert watch["baseline_at"] is None
