"""票 59 回归：抓取尝试台账、批次熔断、进度三态、分片、覆盖分桶、源侧盲区与分歧影响分级。

延续票 58 的约束：打真实 PG（独立 schema，表结构 `LIKE public.* INCLUDING ALL`）与真实函数，
卡死用真实 `SIGALRM`（不是把 `StalledFetch` 造出来喂进去），熔断计数走真实 `SourceHealth`，
整批跑动用真实 `main()` 循环——不用字符串替身代替真行为。PG 或目标表不可用时整文件 skip。
"""

from __future__ import annotations

import contextlib
import json
import signal
import time
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import psycopg
import pytest

import scripts.ingest_events as ingest_cli
import scripts.triage_event_conflicts as triage_cli
from quant.core.config import get_settings
from quant.data.adjust import CorporateEvent
from quant.data.events import (
    ATTEMPT_BANNED,
    ATTEMPT_EMPTY,
    ATTEMPT_FAILED,
    ATTEMPT_NOT_COVERED,
    ATTEMPT_OK,
    COVERAGE_BLIND_SPOT,
    COVERAGE_CONFIRMED_NONE,
    COVERAGE_HAS_EVENTS,
    COVERAGE_NEVER_ATTEMPTED,
    COVERAGE_RULED_NONE,
    COVERAGE_SINGLE_SOURCE,
    COVERAGE_UNCONFIRMED,
    RULING_EFFECTIVE_VALUE,
    RULING_NO_EVENTS,
    RULING_SOURCE_NOT_COVERED,
    TIER_HIGH,
    TIER_LOW,
    EventAttempt,
    EventRuling,
    classify_coverage,
    latest_attempts,
    not_covered_symbols,
    record_attempts,
    store_events,
    store_ruling,
)
from quant.data.ingestion.base import SourceBanned, StalledFetch, call_with_backoff, fetch_budget
from quant.pipeline.freshness import check_event_conflicts, check_event_symbol_coverage

SCHEMA = "ticket59_test"
TABLES = (
    "stock",
    "corporate_event",
    "corporate_event_source",
    "corporate_event_ruling",
    "corporate_event_attempt",
)
START = date(2007, 1, 1)
END = date(2026, 10, 30)
EX_DATE = date(2026, 6, 19)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 就不算通过，也不算失败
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
        yield  # 纯逻辑测试（熔断计数、进度文件、盲区短路）不连库，PG 缺失时也不该被跳过
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


def _conn_ctx(conn: psycopg.Connection):
    @contextlib.contextmanager
    def _get_conn() -> Iterator[psycopg.Connection]:
        yield conn

    return _get_conn


def _frame(
    symbol: str, source: str, rows: list[tuple[date, str, str]] | None = None
) -> pd.DataFrame:
    """适配器输出的标准事件 frame；不传 rows 就是「接口正常返回但这家没分红」。"""
    data = rows or []
    return pd.DataFrame(
        {
            "symbol": [symbol] * len(data),
            "ex_date": [row[0] for row in data],
            "event_type": [row[1] for row in data],
            "cash_per_share": [row[2] for row in data],
            "share_ratio": ["0"] * len(data),
            "announce_date": [None] * len(data),
            "source": [source] * len(data),
        }
    )


def _empty(symbol: str, source: str) -> pd.DataFrame:
    return _frame(symbol, source)


def _dividend(symbol: str, source: str) -> pd.DataFrame:
    return _frame(symbol, source, [(EX_DATE, "cash_div", "0.50")])


def _event(symbol: str, source: str = "akshare") -> CorporateEvent:
    return CorporateEvent(
        symbol=symbol,
        ex_date=EX_DATE,
        event_type="cash_div",
        cash_per_share=Decimal("0.50"),
        share_ratio=Decimal("0"),
        alloc_price=None,
        alloc_ratio=None,
        announce_date=EX_DATE,
        source=source,
    )


def _raises(exc: BaseException):
    def _fetch(*_a: Any, **_k: Any) -> pd.DataFrame:
        raise exc

    return _fetch


class _Counter:
    """记录每只标的被抓了几次的桩源（`--resume` 是否真的重跑，只有计数说得清）。"""

    def __init__(self, fetch) -> None:
        self.calls: list[str] = []
        self.logged_out = 0
        self._fetch = fetch

    def fetch_events(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append(symbol)
        return self._fetch(symbol, start, end)

    def logout(self) -> None:
        self.logged_out += 1


def _attempt_rows(pg: psycopg.Connection, symbol: str) -> list[tuple[str, str, int, str | None]]:
    with pg.cursor() as cur:
        cur.execute(
            "SELECT source, status, event_rows, error FROM corporate_event_attempt "
            "WHERE symbol = %s ORDER BY source, attempted_at",
            (symbol,),
        )
        return [
            (str(row[0]), str(row[1]), int(row[2]), str(row[3]) if row[3] else None)
            for row in cur.fetchall()
        ]


def _seed_stock(pg: psycopg.Connection, rows: list[tuple[str, str, str]]) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, %s, %s, %s, %s)",
            [(symbol, f"名称{symbol}", exchange, board, START) for symbol, exchange, board in rows],
        )


# ---- 验收 1：抓过且返回空必须留痕（含 0 条），否则库里无法区分「没查过」----


def test_zero_row_result_still_leaves_an_attempt_row(pg: psycopg.Connection, monkeypatch) -> None:
    """两源都正常返回 0 条 ⇒ 台账 2 行 `empty`，`corporate_event` 0 行，且不算降级。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: _empty(s, "akshare"))
    bs = SimpleNamespace(fetch_events=lambda s, _a, _b: _empty(s, "baostock"))

    record = ingest_cli.ingest_symbol("600900.SH", START, END, "auto", ak=ak, bs=bs)

    assert record.attempt_rows == 2
    assert _attempt_rows(pg, "600900.SH") == [
        ("akshare", ATTEMPT_EMPTY, 0, None),
        ("baostock", ATTEMPT_EMPTY, 0, None),
    ]
    assert not record.degraded and record.sources == ["akshare", "baostock"]
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM corporate_event WHERE symbol = '600900.SH'")
        assert cur.fetchone()[0] == 0
    audit = classify_coverage(pg, ["600900.SH"])
    assert audit.count(COVERAGE_CONFIRMED_NONE) == 1
    assert audit.pending == []


def test_nonempty_fetch_records_ok_with_row_count(pg: psycopg.Connection, monkeypatch) -> None:
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: _dividend(s, "akshare"))
    bs = SimpleNamespace(fetch_events=lambda s, _a, _b: _dividend(s, "baostock"))

    ingest_cli.ingest_symbol("600901.SH", START, END, "auto", ak=ak, bs=bs)

    assert _attempt_rows(pg, "600901.SH") == [
        ("akshare", ATTEMPT_OK, 1, None),
        ("baostock", ATTEMPT_OK, 1, None),
    ]


def test_exhausted_retries_still_leave_a_failed_attempt_row(
    pg: psycopg.Connection, monkeypatch
) -> None:
    """全败也要落那行尝试——异常在写台账之后抛。

    实测事故：462 只退市/老代码在 akshare 上重试耗尽，旧码的全败路径在 `raise AllSourcesFailed`
    之前没写台账，门禁于是把它们报成「从未抓取」——正是这张票要禁的误报（未跑 ≠ 查过没分红）。
    错误文本由真实 `call_with_backoff` 生成，不手写字符串。
    """
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))

    def stock_fhps_detail_em(_symbol: str) -> pd.DataFrame:
        raise KeyError("未获取到该标的的分红数据")

    def fail(s: str) -> pd.DataFrame:
        return call_with_backoff(stock_fhps_detail_em, s, attempts=3, base_delay=0.01)

    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: fail(s))
    bs = SimpleNamespace(fetch_events=lambda s, _a, _b: fail(s))

    with pytest.raises(ingest_cli.AllSourcesFailed) as excinfo:
        ingest_cli.ingest_symbol("600903.SH", START, END, "auto", ak=ak, bs=bs)

    record = excinfo.value.record
    assert record.attempt_rows == 2
    rows = _attempt_rows(pg, "600903.SH")
    assert [status for _s, status, _n, _e in rows] == [ATTEMPT_FAILED, ATTEMPT_FAILED]
    assert "stock_fhps_detail_em 重试 3 次仍失败" in rows[0][3]

    audit = classify_coverage(pg, ["600903.SH"])
    shape = audit.shapes["600903.SH"]
    assert shape["akshare"] != COVERAGE_NEVER_ATTEMPTED and "重试" in shape["akshare"]
    assert audit.pending, "两源都没答上的标的必须是待办，且原因在案"


def test_attempt_ledger_is_append_only_history(pg: psycopg.Connection) -> None:
    """同标的同源跑两次留两行：覆盖判定取最新，历史行是审计线索，不 upsert。"""
    record_attempts(
        pg,
        [
            EventAttempt("600902.SH", "akshare", ATTEMPT_FAILED, START, END, error="断网"),
            EventAttempt("600902.SH", "akshare", ATTEMPT_OK, START, END, event_rows=3),
        ],
    )
    rows = _attempt_rows(pg, "600902.SH")
    assert [status for _s, status, _n, _e in rows] == [ATTEMPT_FAILED, ATTEMPT_OK]
    view = latest_attempts(pg, ["600902.SH"])["600902.SH"]["akshare"]
    assert (view.status, view.event_rows) == (ATTEMPT_OK, 3)


# ---- 验收 1：门禁要回答「这 5,250 只里有多少是真的没分红」----


def test_coverage_buckets_separate_evidence_from_silence(pg: psycopg.Connection) -> None:
    """四只票四种覆盖形态：有事件 / 双源确认无 / 单源确认（原因在案）/ 从未抓过。"""
    record_attempts(
        pg,
        [
            EventAttempt("600100.SH", "akshare", ATTEMPT_OK, START, END, event_rows=4),
            EventAttempt("600100.SH", "baostock", ATTEMPT_EMPTY, START, END),
            EventAttempt("600101.SH", "akshare", ATTEMPT_EMPTY, START, END),
            EventAttempt("600101.SH", "baostock", ATTEMPT_EMPTY, START, END),
            EventAttempt("600102.SH", "akshare", ATTEMPT_EMPTY, START, END),
            EventAttempt(
                "600102.SH", "baostock", ATTEMPT_FAILED, START, END, error="10001001 会话过期"
            ),
        ],
    )
    # `has_events` 判的是生效表里有行，不是「某次尝试返回过几条」：观测要真的落成事件
    store_events(pg, [_event("600100.SH")])
    audit = classify_coverage(pg, ["600100.SH", "600101.SH", "600102.SH", "600103.SH"])

    assert audit.count(COVERAGE_HAS_EVENTS) == 1
    assert audit.count(COVERAGE_CONFIRMED_NONE) == 1
    assert audit.count(COVERAGE_SINGLE_SOURCE) == 1
    assert audit.count(COVERAGE_NEVER_ATTEMPTED) == 1
    assert audit.pending == ["600103.SH"]
    # 「单源确认」必须带上另一源为什么没答：只有计数就无法判断该补抓还是该修源
    assert audit.shapes["600102.SH"]["baostock"] == f"{ATTEMPT_FAILED}:10001001 会话过期"


def test_all_sources_failed_is_pending_not_confirmed(pg: psycopg.Connection) -> None:
    """抓过但所有源都没答上来 = 待办。放过去等于让一次封禁把整批伪装成「已核查」。"""
    record_attempts(
        pg,
        [
            EventAttempt("600104.SH", "akshare", ATTEMPT_FAILED, START, END, error="502"),
            EventAttempt("600104.SH", "baostock", ATTEMPT_BANNED, START, END, error="黑名单用户"),
        ],
    )
    audit = classify_coverage(pg, ["600104.SH"])

    assert audit.count(COVERAGE_UNCONFIRMED) == 1
    assert audit.pending == ["600104.SH"]


def test_ruling_rescues_pending_but_never_overrides_evidence(pg: psycopg.Connection) -> None:
    """裁决是证据缺失时的兜底：从没抓过的标的可以裁成「确认不分红」，双源已确认的不需要。"""
    store_ruling(
        pg,
        EventRuling(
            symbol="600105.SH",
            reason="查过巨潮全部公告，这家从未派息",
            action=RULING_NO_EVENTS,
            evidence="cninfo/announcement 2026-10-01",
        ),
    )
    audit = classify_coverage(pg, ["600105.SH"])
    assert audit.count(COVERAGE_RULED_NONE) == 1
    assert audit.pending == []


def test_gate_detail_reports_how_many_zeros_are_really_no_dividend(
    pg: psycopg.Connection,
) -> None:
    universe = ["600100.SH", "600101.SH", "600102.SH", "600103.SH"]
    record_attempts(
        pg,
        [
            EventAttempt("600100.SH", "akshare", ATTEMPT_EMPTY, START, END),
            EventAttempt("600100.SH", "baostock", ATTEMPT_EMPTY, START, END),
            EventAttempt("600101.SH", "akshare", ATTEMPT_EMPTY, START, END),
            EventAttempt(
                "600101.SH", "baostock", ATTEMPT_FAILED, START, END, error="akshare 之外的源挂了"
            ),
        ],
    )
    check = check_event_symbol_coverage(pg, universe, max_zero=1)

    assert check.ok is False
    assert "确认无事件 1" in check.detail
    assert "单源确认 1" in check.detail
    # 待办只剩「从没查过」的两只：单源确认不是待办，补抓才是
    assert "从未抓取 2" in check.detail
    assert "不接受「没数据当没事件」" in check.detail


# ---- 验收 2：批次熔断 —— 封禁必须穿透降级路径 ----


def test_ban_pierces_degradation_and_aborts_the_batch(pg: psycopg.Connection, monkeypatch) -> None:
    """`SourceBanned` 不得被 `except Exception` 摊成「本标的单源降级」：它要整批中止。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: _dividend(s, "akshare"))
    bs = SimpleNamespace(
        fetch_events=_raises(SourceBanned("baostock query_dividend_data: 10001011 黑名单用户")),
        logout=lambda: None,
    )

    record = ingest_cli.ingest_symbol("600110.SH", START, END, "auto", ak=ak, bs=bs)
    summary = ingest_cli.summarize(
        [record],
        record.conflicts,
        universe=1,
        elapsed=1.0,
        health=ingest_cli.SourceHealth(),
        aborted=record.abort,
        progress={"counts": {}},
    )

    assert record.abort is not None and "封禁" in record.abort
    assert ATTEMPT_BANNED in [attempt.status for attempt in record.attempts]
    assert summary["aborted"]
    assert ingest_cli.exit_code(summary, 0) & ingest_cli.EXIT_ABORTED
    # 封禁证据进台账：下一轮门禁能看到「这个源被封了」而不是「这个源没数据」
    assert [status for _s, status, _n, _e in _attempt_rows(pg, "600110.SH")] == [
        ATTEMPT_OK,
        ATTEMPT_BANNED,
    ]


def test_consecutive_failures_trip_breaker_and_success_resets() -> None:
    health = ingest_cli.SourceHealth(limit=3)

    assert health.record("baostock", ATTEMPT_FAILED, "超时1") is None
    assert health.record("baostock", ATTEMPT_FAILED, "超时2") is None
    assert health.record("baostock", ATTEMPT_OK, None) is None  # 恢复一次，连续计数归零
    assert health.record("baostock", ATTEMPT_FAILED, "超时1") is None
    assert health.record("baostock", ATTEMPT_FAILED, "超时2") is None
    reason = health.record("baostock", ATTEMPT_FAILED, "接口 404")

    assert reason is not None and "连续失败 3 次" in reason and "接口变更" in reason
    assert health.to_dict()["total_failures"]["baostock"] == 5
    assert health.to_dict()["consecutive"]["baostock"] == 3


def test_banned_trips_breaker_immediately_without_counting() -> None:
    health = ingest_cli.SourceHealth(limit=25)

    reason = health.record("baostock", ATTEMPT_BANNED, "10001011 黑名单用户")

    assert reason is not None and "限流封禁" in reason
    assert health.to_dict()["consecutive"].get("baostock", 0) == 0


def test_source_not_covered_does_not_feed_the_failure_counter() -> None:
    """源不覆盖该交易所不是失败：否则北交所 352 只能把熔断喂到阈值，报成「接口挂了」。"""
    health = ingest_cli.SourceHealth(limit=2)

    for _ in range(5):
        assert health.record("baostock", ATTEMPT_NOT_COVERED, "不覆盖 BJ") is None
    assert health.to_dict()["total_failures"] == {}


def test_single_source_failures_feed_the_breaker_and_the_report(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """单源模式的全败票必须既喂熔断又计入「全败」桶。

    票 58 的形状是 `ingest_symbol` 抛字符串异常、调用方 `continue` 丢掉记录：实测 akshare
    单源全市场跑 211 次连续失败一次都没熔断，报告里 `all_sources_failed` 也是 0——
    「源整批不可用」被写成了「这批跑得挺干净」。
    """
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    _seed_stock(pg, [(f"60016{i}.SH", "SH", "主板") for i in range(5)])
    ak = _Counter(_raises(RuntimeError("stock_fhps_detail_em 重试 4 次仍失败")))
    monkeypatch.setattr(ingest_cli, "AkShareAdapter", lambda: ak)
    monkeypatch.setattr(ingest_cli, "BaostockAdapter", lambda: _Counter(_raises(AssertionError())))

    code = ingest_cli.main(
        [
            "--all",
            "--source",
            "akshare",
            "--max-consecutive-failures",
            "3",
            "--data-dir",
            str(tmp_path),
            "--label",
            "brk",
        ]
    )
    report = json.loads((tmp_path / "reports" / "events_brk.json").read_text())
    progress = json.loads((tmp_path / "events_brk_progress.json").read_text())

    assert code & ingest_cli.EXIT_ABORTED and code & ingest_cli.EXIT_FETCH_FAILED
    assert report["aborted"] and "连续失败 3 次" in report["aborted"]
    assert len(ak.calls) == 3, "熔断没中止整批，剩下的票还在往同一个死源上撞"
    assert report["all_sources_failed"] == 3
    assert report["single_source_ok"] == 0 and report["not_attempted"] == 2
    assert report["attempt_status_by_source"] == {"akshare": {"failed": 3}}
    # 全败不算完成：done 为空 ⇒ 下一轮 `--resume` 会把这几只真的重抓
    assert progress["counts"]["done"] == 0
    assert not set(progress["done"]) & set(ak.calls)
    assert report["source_health"]["total_failures"]["akshare"] == 3


# ---- 验收 2：卡死的 socket 必须有预算，不能把一夜烧在一只票上 ----


def test_stall_pierces_backoff_and_is_not_retried() -> None:
    """真实 SIGALRM：退避吞掉 `StalledFetch` = 拿没有保护的第二次重试挂在同一条 socket 上。"""
    calls: list[int] = []

    def stalled() -> None:
        calls.append(1)
        time.sleep(10)

    started = time.monotonic()
    with pytest.raises(StalledFetch), fetch_budget(1):
        call_with_backoff(stalled, attempts=4, base_delay=0.01)

    assert len(calls) == 1, "卡死被重试吞掉：退避只把同一个预算再烧一遍"
    assert time.monotonic() - started < 5
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)  # 定时器已撤销，不泄漏给下一个测试


def test_stalled_source_becomes_a_failed_attempt_and_voids_the_session(
    pg: psycopg.Connection, monkeypatch
) -> None:
    """baostock 卡死 ⇒ 该源记 `failed`（进熔断计数）、会话作废、另一源照常落库，整批不停。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: _dividend(s, "akshare"))

    def hang(*_a: Any) -> pd.DataFrame:
        time.sleep(10)
        raise AssertionError("卡死被打断后不该走到这里")

    bs = _Counter(hang)
    record = ingest_cli.ingest_symbol("600120.SH", START, END, "auto", ak=ak, bs=bs, budget=1)

    stalled = [attempt for attempt in record.attempts if attempt.source == "baostock"][0]
    assert stalled.status == ATTEMPT_FAILED
    assert "StalledFetch" in (stalled.error or "")
    assert record.abort is None, "卡死是单源降级，不是封禁"
    assert bs.logged_out == 1, "卡死后必须作废会话，否则下一只票挂在同一条死 socket 上"
    assert record.written == 1 and record.sources == ["akshare"]
    assert [status for _s, status, _n, _e in _attempt_rows(pg, "600120.SH")] == [
        ATTEMPT_OK,
        ATTEMPT_FAILED,
    ]


# ---- 验收 3：降级不算完成，`--resume` 必须重跑 degraded ----


def test_progress_round_trip_keeps_degraded_separate_from_done(tmp_path: Path) -> None:
    path = tmp_path / "events_x_progress.json"
    ingest_cli._save_progress(path, {"600130.SH", "600131.SH"}, {"600131.SH"})
    state = ingest_cli._load_progress(path)

    assert sorted(state["done"]) == ["600130.SH", "600131.SH"]
    assert state["degraded"] == ["600131.SH"]
    assert json.loads(path.read_text())["counts"] == {"done": 2, "degraded": 1}


def test_legacy_progress_list_is_not_honored_as_done(tmp_path: Path) -> None:
    """票 58 的进度文件是纯 list 且把降级也记成完成：不继承这个谎，整片重跑。"""
    path = tmp_path / "events_x_progress.json"
    path.write_text(json.dumps(["600130.SH", "600131.SH"]), encoding="utf-8")

    assert ingest_cli._load_progress(path) == {"done": [], "degraded": []}


def test_resume_refetches_the_symbol_that_degraded_last_round(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """票 58 那 5 只形状：akshare 失败、baostock 成功 ⇒ 单源。第二轮必须真的重抓 akshare。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak_fail = _Counter(_raises(RuntimeError("akshare 502")))
    bs_ok = _Counter(lambda s, _a, _b: _dividend(s, "baostock"))
    monkeypatch.setattr(ingest_cli, "AkShareAdapter", lambda: ak_fail)
    monkeypatch.setattr(ingest_cli, "BaostockAdapter", lambda: bs_ok)
    argv = ["--symbols", "600140.SH", "--data-dir", str(tmp_path), "--label", "t59"]

    assert ingest_cli.main(argv) & ingest_cli.EXIT_FETCH_FAILED
    progress = json.loads((tmp_path / "events_t59_progress.json").read_text())
    assert progress["counts"] == {"done": 0, "degraded": 1}
    assert progress["degraded"] == ["600140.SH"]
    assert ak_fail.calls == ["600140.SH"] and bs_ok.calls == ["600140.SH"]

    # 第二轮：akshare 修好了。跳过 done、重跑 degraded，这只票的两源观测都要补齐
    ak_fixed = _Counter(lambda s, _a, _b: _dividend(s, "akshare"))
    monkeypatch.setattr(ingest_cli, "AkShareAdapter", lambda: ak_fixed)
    ingest_cli.main([*argv, "--resume"])

    assert ak_fixed.calls == ["600140.SH"], "降级标的被当成已完成，单源状态就永久化了"
    assert bs_ok.calls == ["600140.SH", "600140.SH"]
    after = json.loads((tmp_path / "events_t59_progress.json").read_text())
    assert after["counts"] == {"done": 1, "degraded": 0}


# ---- 验收 4：全市场分片 —— 每片独立进度与报告，分桶计数要能核对 ----


def test_split_shards_are_disjoint_and_cover_the_universe(
    pg: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    _seed_stock(
        pg,
        [(f"60000{i}.SH", "SH", "主板") for i in range(6)]
        + [(f"30000{i}.SZ", "SZ", "创业板") for i in range(3)]
        + [("920000.BJ", "BJ", "北交所")],
    )
    args = SimpleNamespace(all=True, symbols=None, exchange=None, board=None, split=None, limit=0)
    whole = ingest_cli.select_universe(args)

    shards = [
        ingest_cli.select_universe(SimpleNamespace(**{**vars(args), "split": f"{i}/3"}))
        for i in (1, 2, 3)
    ]
    assert sum(len(shard) for shard in shards) == len(whole)
    assert len({symbol for shard in shards for symbol in shard}) == len(whole)
    assert not (set(shards[0]) & set(shards[1]))

    bj = ingest_cli.select_universe(
        SimpleNamespace(**{**vars(args), "exchange": "BJ", "split": None})
    )
    assert bj == ["920000.BJ"]
    gem = ingest_cli.select_universe(
        SimpleNamespace(**{**vars(args), "board": "创业板", "split": None})
    )
    assert len(gem) == 3


def test_report_json_carries_the_bucket_counts(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    _seed_stock(
        pg,
        [("600150.SH", "SH", "主板"), ("600151.SH", "SH", "主板"), ("920001.BJ", "BJ", "北交所")],
    )
    ak = _Counter(
        lambda s, _a, _b: _empty(s, "akshare") if s.endswith(".SH") else _dividend(s, "akshare")
    )
    bs = _Counter(_raises(RuntimeError("连接失败")))
    monkeypatch.setattr(ingest_cli, "AkShareAdapter", lambda: ak)
    monkeypatch.setattr(ingest_cli, "BaostockAdapter", lambda: bs)

    code = ingest_cli.main(["--all", "--data-dir", str(tmp_path), "--label", "shard"])

    report = json.loads((tmp_path / "reports" / "events_shard.json").read_text())
    assert code & ingest_cli.EXIT_FETCH_FAILED
    assert report["universe"] == 3 and report["not_attempted"] == 0
    assert report["dual_source_ok"] == 0
    assert report["single_source_ok"] == 3
    assert report["single_source_by_source"] == {"akshare": 3}
    assert report["both_empty"] == 0  # 单源空的不能冒充「双源皆空」
    assert report["with_events"] == 1
    # 北交所那只对 baostock 是「不覆盖」，不是第 3 次失败——它不该喂熔断计数
    assert report["attempt_status_by_source"] == {
        "akshare": {"empty": 2, "ok": 1},
        "baostock": {"failed": 2, "not_covered": 1},
    }
    assert report["attempt_rows"] == 6
    assert report["source_not_covered"] == 0
    # 两只 SH 是单源降级（待重跑），BJ 那只已无更多可问的源，算完成
    assert report["progress_counts"] == {"done": 1, "degraded": 2}
    assert report["elapsed_seconds"] >= 0 and report["seconds_per_symbol"] is not None


def test_resume_round_separates_skipped_from_never_attempted(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """`--resume` 轮的「本轮没跑」不含上轮已完成的标的：混成一个数，
    一份 25 只的熔断残局会被读成上千只从没抓过。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    _seed_stock(
        pg,
        [("600152.SH", "SH", "主板"), ("600153.SH", "SH", "主板"), ("920002.BJ", "BJ", "北交所")],
    )
    ak = _Counter(
        lambda s, _a, _b: _empty(s, "akshare") if s.endswith(".SH") else _dividend(s, "akshare")
    )
    bs = _Counter(_raises(RuntimeError("连接失败")))
    monkeypatch.setattr(ingest_cli, "AkShareAdapter", lambda: ak)
    monkeypatch.setattr(ingest_cli, "BaostockAdapter", lambda: bs)

    ingest_cli.main(["--all", "--data-dir", str(tmp_path), "--label", "shard"])
    first = json.loads((tmp_path / "reports" / "events_shard.json").read_text())
    ingest_cli.main(["--all", "--data-dir", str(tmp_path), "--label", "shard", "--resume"])
    resumed = json.loads((tmp_path / "reports" / "events_shard.json").read_text())

    # 首轮：三只全跑，没有跳过
    assert first["skipped_done"] == 0 and first["not_attempted"] == 0
    # 次轮：BJ 那只首轮已 done ⇒ 跳过；两只降级标的重跑 ⇒ 本轮真没跑的只有 0 只
    assert resumed["symbols"] == 2
    assert resumed["skipped_done"] == 1
    assert resumed["not_attempted"] == 0


# ---- 验收 6：北交所显式盲区 —— 禁止把「接口不返回」写成「这家公司从不分红」----


def test_beijing_is_short_circuited_for_the_source_that_does_not_cover_it() -> None:
    assert ingest_cli._out_of_scope("baostock", "920000.BJ") == "baostock 不覆盖 BJ（仅 SH/SZ）"
    assert ingest_cli._out_of_scope("baostock", "600000.SH") is None
    assert ingest_cli._out_of_scope("baostock", "300750.SZ") is None
    assert ingest_cli._out_of_scope("akshare", "920000.BJ") is None, "akshare 实测覆盖北交所"


def test_not_covered_attempt_costs_no_request_and_is_not_a_no_event_ruling(
    pg: psycopg.Connection, monkeypatch
) -> None:
    """北交所标的走双源：baostock 一次请求都不发，落 `not_covered` 尝试，裁决表保持空。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    bs_calls: list[str] = []
    ak = SimpleNamespace(fetch_events=lambda s, _a, _b: _empty(s, "akshare"))
    bs = SimpleNamespace(
        fetch_events=lambda s, _a, _b: bs_calls.append(s) or _empty(s, "baostock"),
        logout=lambda: None,
    )

    record = ingest_cli.ingest_symbol("920002.BJ", START, END, "auto", ak=ak, bs=bs)

    assert bs_calls == [], "明知不覆盖还要逐只查，352 次失败会把熔断喂成「接口挂了」"
    assert not record.degraded and record.sources == ["akshare"]
    assert _attempt_rows(pg, "920002.BJ") == [
        ("akshare", ATTEMPT_EMPTY, 0, None),
        ("baostock", ATTEMPT_NOT_COVERED, 0, "baostock 不覆盖 BJ（仅 SH/SZ）"),
    ]
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM corporate_event_ruling")
        assert cur.fetchone()[0] == 0, "源不覆盖不得写成「确认这家公司从不分红」"

    audit = classify_coverage(pg, ["920002.BJ"])
    assert audit.count(COVERAGE_CONFIRMED_NONE) == 1
    # 但「只有一个源适用」必须单列：它只有一层证据，不能冒充双源一致
    assert audit.single_applicable_confirmed == 1
    assert audit.out_of_scope_by_source == {"baostock": ["920002.BJ"]}


def test_all_requested_sources_out_of_scope_is_a_blind_spot_not_a_failure(
    pg: psycopg.Connection, monkeypatch
) -> None:
    """只问 baostock 的北交所标的：不抛「全部失败」，记盲区尝试，事件表不留行。"""
    monkeypatch.setattr(ingest_cli, "get_conn", _conn_ctx(pg))
    ak = SimpleNamespace(fetch_events=_raises(AssertionError("akshare 不该被抓")))
    bs = SimpleNamespace(
        fetch_events=_raises(AssertionError("baostock 不该被抓")), logout=lambda: None
    )

    record = ingest_cli.ingest_symbol("920003.BJ", START, END, "baostock", ak=ak, bs=bs)

    assert record.blind_spot and not record.degraded and record.sources == []
    assert record.attempt_rows == 1

    audit = classify_coverage(pg, ["920003.BJ"])
    # 只有一个源声明不覆盖、另一个还没问过 ⇒ 仍是待办：有一行台账不等于覆盖完成
    assert audit.pending == ["920003.BJ"]
    assert audit.shapes["920003.BJ"]["akshare"] == COVERAGE_NEVER_ATTEMPTED

    record_attempts(
        pg,
        [EventAttempt("920003.BJ", "akshare", ATTEMPT_NOT_COVERED, START, END, error="无该所口径")],
    )
    both = classify_coverage(pg, ["920003.BJ"])
    assert both.count(COVERAGE_BLIND_SPOT) == 1 and both.pending == []


def test_not_covered_ruling_is_a_blind_spot_and_rejects_event_level_fields(
    pg: psycopg.Connection,
) -> None:
    store_ruling(
        pg,
        EventRuling(
            symbol="920004.BJ",
            reason="两源均无北交所派息口径",
            action=RULING_SOURCE_NOT_COVERED,
            evidence="probe_bj_coverage 实测",
        ),
    )
    assert not_covered_symbols(pg) == {"920004.BJ"}
    audit = classify_coverage(pg, ["920004.BJ"])
    assert audit.count(COVERAGE_BLIND_SPOT) == 1, "裁决盲区不得和「从未抓过」混成一堆待办"

    with pytest.raises(ValueError, match="不得给 ex_date"):
        EventRuling(
            symbol="920004.BJ",
            reason="误填",
            action=RULING_SOURCE_NOT_COVERED,
            ex_date=EX_DATE,
        )
    with pytest.raises(ValueError, match="未知裁决动作"):
        EventRuling(symbol="920004.BJ", reason="误填", action="probably_no_events")


# ---- 验收 5：分歧按影响分级；高影响的必须第三源裁决，低影响的留档不阻塞 ----


def _cash_event(symbol: str, source: str, cash: str) -> CorporateEvent:
    return CorporateEvent(
        symbol=symbol,
        ex_date=EX_DATE,
        event_type="cash_div",
        cash_per_share=Decimal(cash),
        share_ratio=Decimal("0"),
        announce_date=EX_DATE,
        source=source,
    )


def _allotment_event(symbol: str, source: str, price: str) -> CorporateEvent:
    return CorporateEvent(
        symbol=symbol,
        ex_date=EX_DATE,
        event_type="allotment",
        cash_per_share=Decimal("0"),
        share_ratio=Decimal("0"),
        alloc_price=Decimal(price),
        alloc_ratio=Decimal("0.3"),
        announce_date=EX_DATE,
        source=source,
    )


def _write_daily(root: Path, symbol: str, closes: list[tuple[date, float]]) -> None:
    """真 parquet 年分区：影响分级的分母只能来自真实日线读取路径，不能是塞进去的浮点数。"""
    first = closes[0][0]
    part = root / "daily" / f"year={first.year}"
    part.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": pd.to_datetime([day for day, _ in closes]),
            "close": [float(value) for _, value in closes],
        }
    ).to_parquet(part / f"symbol={symbol}.parquet", index=False)


def _cninfo(rows: list[dict[str, object]]) -> pd.DataFrame:
    """巨潮 `stock_dividend_cninfo` 的真实列名与「每 10 股」口径。"""
    return pd.DataFrame(
        [
            {
                "分红类型": item.get("分红类型", "年度分红"),
                "除权日": item["除权日"],
                "派息比例": item.get("派息比例"),
                "送股比例": item.get("送股比例"),
                "转增比例": item.get("转增比例"),
                "报告时间": "2025年报",
            }
            for item in rows
        ]
    )


def test_impact_tier_splits_blocking_from_visible(pg: psycopg.Connection, tmp_path: Path) -> None:
    """断点 ≥1% 前收盘的卡，<1% 的只报数：几百条分歧逐条人肉裁决不现实。"""
    store_events(
        pg,
        [
            _cash_event("600100.SH", "akshare", "0.50"),
            _cash_event("600100.SH", "baostock", "0.30"),
            _cash_event("600101.SH", "akshare", "0.05"),
            _cash_event("600101.SH", "baostock", "0.03"),
        ],
    )
    days = [date(2026, 6, EX_DATE.day - 2), EX_DATE]
    for symbol in ("600100.SH", "600101.SH"):
        _write_daily(tmp_path, symbol, [(days[0], 10.0), (days[1], 9.6)])

    graded = triage_cli.grade_conflicts(pg, tmp_path, symbols=["600100.SH", "600101.SH"])

    by_symbol = {item.conflict.symbol: item for item in graded}
    # 0.50/0.30 在 10 元前收盘上是 2.1% 断点；0.05/0.03 只有 0.2%
    assert by_symbol["600100.SH"].impact == pytest.approx((0.97 - 0.95) / 0.95)
    assert by_symbol["600100.SH"].tier == TIER_HIGH
    assert by_symbol["600101.SH"].impact == pytest.approx((0.997 - 0.995) / 0.995)
    assert by_symbol["600101.SH"].tier == TIER_LOW

    scope = ["600100.SH", "600101.SH"]
    check = check_event_conflicts(pg, data_dir=tmp_path, symbols=scope)
    assert check.ok is False
    assert "需第三源裁决 1 条、留档不阻塞 1 条" in check.detail
    assert "600100.SH" in check.detail and "600101.SH" not in check.detail

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE corporate_event_source SET cash_per_share = 0.50 "
            "WHERE symbol = '600100.SH' AND source = 'baostock'"
        )

    passed = check_event_conflicts(pg, data_dir=tmp_path, symbols=scope)
    assert passed.ok is True, "只剩低影响分歧时门禁不得再卡"
    assert "留档不阻塞 1 条" in passed.detail


def test_gate_without_daily_fails_closed(pg: psycopg.Connection) -> None:
    """没给日线（或读不到前收盘）时不得放行：判不出影响不等于影响小。"""
    store_events(
        pg,
        [
            _cash_event("600102.SH", "akshare", "0.05"),
            _cash_event("600102.SH", "baostock", "0.03"),
        ],
    )

    assert check_event_conflicts(pg, symbols=["600102.SH"]).ok is False
    no_bars = check_event_conflicts(pg, symbols=["600102.SH"], data_dir=Path("/nonexistent"))
    assert no_bars.ok is False
    assert "影响判不出来" in no_bars.detail


def test_allotment_conflict_has_no_measurable_impact_and_blocks(
    pg: psycopg.Connection, tmp_path: Path
) -> None:
    """配股单看 alloc_price 算不出系数：分级必须落到高风险，而不是当成 0。"""
    store_events(
        pg,
        [
            _allotment_event("600103.SH", "akshare", "8.00"),
            _allotment_event("600103.SH", "baostock", "7.50"),
        ],
    )
    _write_daily(tmp_path, "600103.SH", [(date(2026, 6, 17), 10.0), (EX_DATE, 9.6)])

    graded = triage_cli.grade_conflicts(pg, tmp_path, symbols=["600103.SH"])

    assert [item.impact for item in graded] == [None]
    assert graded[0].tier == TIER_HIGH
    assert check_event_conflicts(pg, data_dir=tmp_path, symbols=["600103.SH"]).ok is False


def test_triage_rules_only_when_third_source_agrees(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """巨潮与 akshare 一致（每 10 股 5 元 = 每股 0.5）⇒ 按 akshare 整行落裁决并结案。"""
    store_events(
        pg,
        [
            _cash_event("600104.SH", "akshare", "0.50"),
            _cash_event("600104.SH", "baostock", "0.30"),
        ],
    )
    _write_daily(tmp_path, "600104.SH", [(date(2026, 6, 17), 10.0), (EX_DATE, 9.6)])
    frames = {"600104.SH": _cninfo([{"除权日": EX_DATE.isoformat(), "派息比例": 5.0}])}
    monkeypatch.setattr(triage_cli, "get_conn", _conn_ctx(pg))
    monkeypatch.setattr(triage_cli, "cninfo_frame", lambda symbol, **_k: frames[symbol])

    code = triage_cli.main(
        [
            "--data-dir",
            str(tmp_path),
            "--symbols",
            "600104.SH",
            "--apply",
            "--json",
            str(tmp_path / "triage.json"),
        ]
    )
    report = json.loads((tmp_path / "triage.json").read_text())

    assert code == 0, report["decisions"]
    assert report["high_tier"]["keys"] == 1
    assert report["third_source"]["states"] == {"agree": 1}
    assert report["persisted"]["rulings"] == 1
    with pg.cursor() as cur:
        cur.execute(
            "SELECT action, evidence FROM corporate_event_ruling "
            "WHERE symbol = '600104.SH' AND ex_date = %s",
            (EX_DATE,),
        )
        action, evidence = cur.fetchone()
        cur.execute(
            "SELECT source, cash_per_share FROM corporate_event "
            "WHERE symbol = '600104.SH' AND ex_date = %s",
            (EX_DATE,),
        )
        source, cash = cur.fetchone()
    assert action == RULING_EFFECTIVE_VALUE
    assert "cninfo" in evidence and "akshare" in evidence
    assert (source, float(cash)) == ("ruling", 0.50), "裁决后生效值出处必须是 ruling"
    assert check_event_conflicts(pg, symbols=["600104.SH"], data_dir=tmp_path).ok is True
    # 金额分布是验收 5 要求的报告项：两级的条数与差价量级都要看得见
    dist = report["distribution"]["cash_per_share"]
    assert dist["conflicts"] == 1 and dist["abs_diff_min"] == pytest.approx(0.20)
    assert dist["impact_p50"] == pytest.approx((0.97 - 0.95) / 0.95)


def test_triage_leaves_third_source_disagreement_for_humans(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """巨潮与两源都不同 ⇒ 三个口径互斥，不得由脚本挑一个数字写进库。"""
    store_events(
        pg,
        [
            _cash_event("600105.SH", "akshare", "0.50"),
            _cash_event("600105.SH", "baostock", "0.30"),
        ],
    )
    _write_daily(tmp_path, "600105.SH", [(date(2026, 6, 17), 10.0), (EX_DATE, 9.6)])
    monkeypatch.setattr(triage_cli, "get_conn", _conn_ctx(pg))
    monkeypatch.setattr(
        triage_cli,
        "cninfo_frame",
        lambda symbol, **_k: _cninfo([{"除权日": EX_DATE.isoformat(), "派息比例": 8.0}]),
    )

    code = triage_cli.main(
        [
            "--data-dir",
            str(tmp_path),
            "--symbols",
            "600105.SH",
            "--apply",
            "--json",
            str(tmp_path / "triage2.json"),
        ]
    )
    report = json.loads((tmp_path / "triage2.json").read_text())

    assert code == 1
    assert report["decisions"][0]["state"] == "third_disagrees"
    assert report["pending_high_tier_keys"] == 1
    with pg.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM corporate_event_ruling "
            "WHERE symbol = '600105.SH' AND ex_date = %s",
            (EX_DATE,),
        )
        assert int(cur.fetchone()[0]) == 0, "第三源没站住任何一方时不得落裁决"
    assert check_event_conflicts(pg, symbols=["600105.SH"], data_dir=tmp_path).ok is False


def test_third_source_agreeing_with_both_suppliers_has_no_winner(
    pg: psycopg.Connection, monkeypatch, tmp_path: Path
) -> None:
    """两源差 1.5e-4、巨潮落在正中：容差内两个都对得上，挑哪个都是脚本替市场挑的。

    每 10 股四位小数的舍入差正好造得出这个半区，所以它不是假设。影响读不到日线 ⇒ 按高风险
    走第三源，第三源给不出单一胜出源时必须留在 pending，不能因为"差得很小"就放行。
    """
    store_events(
        pg,
        [
            _cash_event("600106.SH", "akshare", "0.50"),
            _cash_event("600106.SH", "baostock", "0.50015"),
        ],
    )
    monkeypatch.setattr(triage_cli, "get_conn", _conn_ctx(pg))
    monkeypatch.setattr(
        triage_cli,
        "cninfo_frame",
        lambda symbol, **_k: _cninfo([{"除权日": EX_DATE.isoformat(), "派息比例": 5.00075}]),
    )

    code = triage_cli.main(
        [
            "--data-dir",
            str(tmp_path / "no-bars"),
            "--symbols",
            "600106.SH",
            "--apply",
            "--json",
            str(tmp_path / "triage3.json"),
        ]
    )
    report = json.loads((tmp_path / "triage3.json").read_text())

    assert code == 1, report["decisions"]
    assert report["third_source"]["states"] == {"third_agrees_both": 1}
    assert report["pending_high_tier_keys"] == 1
    assert report["persisted"]["rulings"] == 0, "没有单一胜出源时一条裁决都不许落库"
    with pg.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM corporate_event_ruling "
            "WHERE symbol = '600106.SH' AND ex_date = %s",
            (EX_DATE,),
        )
        assert int(cur.fetchone()[0]) == 0


def test_unresolved_third_source_states_are_counted_as_pending(
    pg: psycopg.Connection,
) -> None:
    """`no_ledger_row` 也是没结案：不数进 pending，报告就敢宣布清零而门禁还卡着。"""
    store_events(
        pg,
        [
            _cash_event("600107.SH", "akshare", "0.50"),
            _cash_event("600107.SH", "baostock", "0.30"),
        ],
    )
    graded = triage_cli.grade_conflicts(pg, Path("/nonexistent"), symbols=["600107.SH"])
    key = graded[0].key
    assert graded[0].tier == TIER_HIGH, "读不到前收盘就该按高风险找第三源"
    decision = triage_cli.ThirdSourceDecision(
        *key, state="no_ledger_row", winner="akshare", evidence="台账缺 akshare 的该事件行"
    )

    report = triage_cli.build_report(
        graded, [decision], threshold=0.01, probed_keys=[key], high_keys=[key]
    )

    assert report["third_source"]["states"] == {"no_ledger_row": 1}
    assert report["pending_high_tier_keys"] == 1
    assert report["third_source"]["agree_keys"] == 0


def test_third_source_unit_and_transfer_split(pg: psycopg.Connection) -> None:
    """每 10 股换算成每股；送股看「送股比例」、转增看「转增比例」，两者都是 share_ratio。"""
    frame = _cninfo(
        [
            {"除权日": EX_DATE.isoformat(), "派息比例": 5.0, "送股比例": 2.0},
            {"除权日": "2026-09-18", "转增比例": 4.0},
        ]
    )

    assert triage_cli.third_value(frame, EX_DATE, "cash_per_share", "cash_div") == 0.5
    assert triage_cli.third_value(frame, EX_DATE, "share_ratio", "share_div") == 0.2
    assert triage_cli.third_value(frame, date(2026, 9, 18), "share_ratio", "transfer") == 0.4
    assert triage_cli.third_value(frame, EX_DATE, "share_ratio", "transfer") is None
    assert triage_cli.third_value(frame, EX_DATE, "alloc_price", "allotment") is None
    assert triage_cli.third_value(frame, date(2020, 1, 2), "cash_per_share", "cash_div") is None
