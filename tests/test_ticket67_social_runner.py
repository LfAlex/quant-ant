"""票 67 回归：编排接缝——三态记录、blocked 熔断、断点续跑。

Provider 用可编排的替身（不是 MagicMock），store 打真实 PG 独立 schema。
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social import FetchOutcome, SocialPost
from quant.data.social.runner import run_social_discover
from quant.data.social.store import day_window, load_attempts, load_posts

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket67_runner_test"
TABLES = (
    "social_post",
    "social_author",
    "social_fetch_attempt",
    "social_post_comment",
    "social_stock_topic",
)
BIZ_DATE = date(2026, 11, 27)
SYMBOLS = ("000001.SZ", "600519.SH", "300750.SZ", "000002.SZ", "601318.SH", "002594.SZ")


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


def _post(symbol: str, post_id: str = "p1") -> SocialPost:
    return SocialPost(
        platform="taoguba",
        post_id=post_id,
        author_id="a1",
        author_name="作者甲",
        url=f"https://www.tgb.cn/a/{post_id}",
        published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
        symbol=symbol,
        title="标题",
    )


class ScriptedProvider:
    """按调用顺序返回预设结果，并记录收到的 known_post_ids。"""

    platform = "taoguba"
    name = "taoguba"

    def __init__(self, outcomes: list[FetchOutcome]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[str] = []
        self.known: list[frozenset[str]] = []

    def discover(self, symbol, *, pages=3, since=None, until=None, known_post_ids=frozenset()):
        self.calls.append(symbol)
        self.known.append(known_post_ids)
        return self.outcomes.pop(0) if self.outcomes else FetchOutcome(status="empty")


def _report(pg, outcomes, **kwargs):
    provider = ScriptedProvider(outcomes)
    report = run_social_discover(
        pg,
        [provider],
        biz_date=BIZ_DATE,
        symbols=list(SYMBOLS),
        **kwargs,
    )
    return provider, report


def test_runner_records_ok_empty_failed_separately(pg: psycopg.Connection) -> None:
    _, report = _report(
        pg,
        [
            FetchOutcome(status="ok", items=(_post(SYMBOLS[0]),)),
            FetchOutcome(status="empty"),
            FetchOutcome(status="failed", error="boom", error_kind="parse"),
        ],
        pages=1,
    )
    # 6 只股：1 ok / 1 empty / 1 failed，其余 3 只走默认 empty
    assert (report.ok, report.empty, report.failed) == (1, 4, 1)
    rows = {row["target_id"]: row["status"] for row in load_attempts(pg, biz_date=BIZ_DATE)}
    assert rows[SYMBOLS[0]] == "ok"
    assert rows[SYMBOLS[1]] == "empty"
    assert rows[SYMBOLS[2]] == "failed"
    assert rows[SYMBOLS[2]] != rows[SYMBOLS[1]]


def test_blocked_streak_trips_circuit_and_marks_skipped(pg: psycopg.Connection) -> None:
    blocked = FetchOutcome(status="failed", error="HTTP 429", error_kind="blocked")
    _, report = _report(pg, [blocked] * 6, pages=1, max_consecutive_failures=5)
    assert report.failed == 5
    assert report.skipped == 1
    # 熔断后不再向站点发请求
    assert len(load_posts(pg)) == 0
    statuses = [r["status"] for r in load_attempts(pg, biz_date=BIZ_DATE)]
    assert statuses.count("skipped") == 1
    assert statuses.count("failed") == 5


def test_parse_failure_does_not_trip_circuit(pg: psycopg.Connection) -> None:
    parse = FetchOutcome(status="failed", error="改版", error_kind="parse")
    _, report = _report(pg, [parse] * 6, pages=1, max_consecutive_failures=5)
    assert report.failed == 6
    assert report.skipped == 0


def test_resume_skips_confirmed_combos(pg: psycopg.Connection) -> None:
    _, first = _report(
        pg,
        [FetchOutcome(status="ok", items=(_post(SYMBOLS[0], "x1"),)), FetchOutcome(status="empty")],
        pages=1,
    )
    assert first.ok == 1
    provider, second = _report(pg, [], pages=1, resume=True)
    assert second.skipped == len(SYMBOLS)
    assert provider.calls == []  # 一个请求都不发


def test_known_post_ids_passed_to_provider(pg: psycopg.Connection) -> None:
    run_social_discover(
        pg,
        [ScriptedProvider([FetchOutcome(status="ok", items=(_post(SYMBOLS[0], "x1"),))])],
        biz_date=BIZ_DATE,
        symbols=[SYMBOLS[0]],
        pages=1,
    )
    provider = ScriptedProvider([FetchOutcome(status="empty")])
    run_social_discover(pg, [provider], biz_date=BIZ_DATE, symbols=[SYMBOLS[0]], pages=1)
    assert provider.known == [frozenset({"x1"})]


def test_dry_run_does_not_write(pg: psycopg.Connection) -> None:
    _, report = _report(
        pg, [FetchOutcome(status="ok", items=(_post(SYMBOLS[0]),))], pages=1, dry_run=True
    )
    assert report.fetched == 1
    assert load_posts(pg) == []
    assert load_attempts(pg, biz_date=BIZ_DATE) == []


def test_progress_reports_completed_symbols(pg: psycopg.Connection) -> None:
    """长批次要能实时上报进度：done 单调递增，最后一只必报。"""
    seen: list[tuple[int, int]] = []
    provider = ScriptedProvider([FetchOutcome(status="empty")] * len(SYMBOLS))

    run_social_discover(
        pg,
        [provider],
        biz_date=BIZ_DATE,
        symbols=list(SYMBOLS),
        pages=1,
        progress=lambda done, total: seen.append((done, total)),
    )

    assert seen[-1] == (len(SYMBOLS), len(SYMBOLS))
    done_values = [done for done, _ in seen]
    assert done_values == sorted(set(done_values))
    assert all(0 < done <= total for done, total in seen)


def test_day_window_right_bound_is_exclusive_until(pg: psycopg.Connection) -> None:
    _, until = day_window(BIZ_DATE)
    provider = ScriptedProvider([FetchOutcome(status="empty")])
    # 编排把 until 传给 provider 的 kwargs，这里通过一次调用间接校验
    captured: list[datetime] = []
    original = provider.discover

    def spy(symbol, *, pages=3, since=None, until=None, known_post_ids=frozenset()):
        if until is not None:
            captured.append(until)
        return original(
            symbol, pages=pages, since=since, until=until, known_post_ids=known_post_ids
        )

    provider.discover = spy  # type: ignore[method-assign]
    run_social_discover(pg, [provider], biz_date=BIZ_DATE, symbols=[SYMBOLS[0]], pages=1)
    assert captured == [until]
