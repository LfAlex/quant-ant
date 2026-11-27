"""票 63 回归：工作台——运行监控（advisory lock + 后台线程 + 状态回读）、代码补全、报告索引。

延续票 58/59/62 的约束：打真实 PG（独立 schema，表结构 `LIKE public.* INCLUDING ALL`），
运行链路用**真实 `PipelineRunService` + 注入 fake runner**（不真的抓数据），
不伪造 jsonb/请求形状。PG 或目标表不可用时整文件 skip。
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import Conflict, NotFound, PgRepository
from quant.core.config import get_settings
from quant.data.symbol_search import SymbolIndex, SymbolRow, load_alias_file
from quant.pipeline.daily import (
    STATUS_DEGRADED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_RUNNING,
    PipelineResult,
    StepResult,
)
from quant.pipeline.service import (
    LOCK_KEY,
    NonTradingDay,
    PipelineRunService,
    RunInProgress,
)

SCHEMA = "ticket63_test"
TABLES = ("stock", "trade_calendar", "pipeline_run", "decision_report")
T = date(2026, 11, 10)
CLOSED = date(2026, 11, 15)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过，也不算失败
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
        cur.execute(f"TRUNCATE {SCHEMA}.{', '.join(TABLES)}")
    yield


def _connect_factory() -> Callable[[], psycopg.Connection]:
    def _connect() -> psycopg.Connection:
        return psycopg.connect(
            get_settings().database_url,
            autocommit=True,
            options=f"-c search_path={SCHEMA}",
            connect_timeout=5,
        )

    return _connect


@pytest.fixture
def connect() -> Callable[[], psycopg.Connection]:
    return _connect_factory()


@pytest.fixture
def repo(connect: Callable[[], psycopg.Connection], tmp_path: Path) -> PgRepository:
    return PgRepository(data_dir=tmp_path, connect_fn=connect)


def _calendar(conn: psycopg.Connection, day: date, *, is_open: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, %s) "
            "ON CONFLICT (cal_date) DO UPDATE SET is_open = EXCLUDED.is_open",
            (day, is_open),
        )


def _run_row(
    conn: psycopg.Connection,
    *,
    trade_date: date,
    status: str = STATUS_RUNNING,
    steps: list[dict[str, str]] | None = None,
    error: str | None = None,
    finished: bool = False,
) -> int:
    import json

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pipeline_run
              (trade_date, data_snapshot_date, mode, status, steps, error,
               started_at, finished_at)
            VALUES (%s, %s, 'manual', %s, %s, %s, now(), %s)
            RETURNING run_id
            """,
            (
                trade_date,
                trade_date,
                status,
                json.dumps(steps or [], ensure_ascii=False),
                error,
                date.today() if finished else None,
            ),
        )
        row = cur.fetchone()
    return int(row[0])


def _steps(names: tuple[str, ...] = ("ingest", "cross_check", "factors")) -> list[dict[str, str]]:
    return [
        {
            "name": name,
            "status": STATUS_DONE,
            "attempts": 1,
            "started_at": "2026-11-10T09:00:00",
            "finished_at": "2026-11-10T09:00:01",
            "detail": {"rows": 1},
            "error": None,
        }
        for name in names
    ]


def _result(
    trade_date: date,
    mode: str = "manual",
    *,
    status: str = STATUS_DONE,
    error: str | None = None,
) -> PipelineResult:
    return PipelineResult(
        run_id=0,
        trade_date=trade_date,
        data_snapshot_date=trade_date,
        mode=mode,
        status=status,
        steps=[
            StepResult(
                name="ingest",
                status="done",
                attempts=1,
                started_at="2026-11-10T09:00:00",
                finished_at="2026-11-10T09:00:01",
                detail={"rows": 10},
            ),
            StepResult(
                name="factors",
                status="done" if status == STATUS_DONE else "skipped",
                attempts=1,
                started_at="2026-11-10T09:00:01",
                finished_at="2026-11-10T09:00:02",
                detail={},
            ),
        ],
        signal_counts={},
        error=error,
    )


def _service(
    connect: Callable[[], psycopg.Connection],
    runner: Callable[[date, str], PipelineResult | None],
    *,
    lock_key: int = LOCK_KEY + 100,
) -> PipelineRunService:
    return PipelineRunService(connect_fn=connect, runner=runner, lock_key=lock_key)


# ---- 仓储序列化 ----


class _RepositoryConnection:
    def __init__(self) -> None:
        self.closed = False

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def test_repository_latest_trade_date_delegates_to_unified_calendar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = _RepositoryConnection()
    expected = date(2026, 11, 13)
    monkeypatch.setattr(
        "quant.api.repository._calendar_latest_trade_date", lambda received: expected
    )
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)

    assert repo.latest_trade_date() == expected
    assert conn.closed


def test_repository_latest_trade_date_does_not_fallback_without_calendar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_calendar(conn) -> date:
        raise ValueError("交易日历缺失")

    monkeypatch.setattr("quant.api.repository._calendar_latest_trade_date", missing_calendar)
    repo = PgRepository(tmp_path, connect_fn=_RepositoryConnection)

    with pytest.raises(ValueError, match="交易日历缺失"):
        repo.latest_trade_date()


def test_pipeline_runs_lists_real_rows_with_step_summary(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    run_id = _run_row(pg, trade_date=T, status=STATUS_DONE, steps=_steps(), finished=True)
    failed_id = _run_row(
        pg, trade_date=T - timedelta(days=1), status=STATUS_FAILED, error="boom", finished=True
    )

    rows = repo.pipeline_runs(limit=10)
    assert {row["run_id"] for row in rows} == {run_id, failed_id}
    by_id = {row["run_id"]: row for row in rows}
    first = by_id[run_id]
    assert first["trade_date"] == T.isoformat()
    assert first["status"] == STATUS_DONE
    assert first["steps_summary"] == {"ingest": "done", "cross_check": "done", "factors": "done"}
    assert "steps" not in first
    assert isinstance(first["started_at"], str)
    assert isinstance(first["finished_at"], str)
    assert by_id[failed_id]["error"] == "boom"
    assert by_id[failed_id]["steps_summary"] == {}


def test_pipeline_run_detail_returns_full_steps_and_404(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    run_id = _run_row(pg, trade_date=T, status=STATUS_DONE, steps=_steps(), finished=True)
    detail = repo.pipeline_run(run_id)
    assert detail["run_id"] == run_id
    assert [step["name"] for step in detail["steps"]] == ["ingest", "cross_check", "factors"]
    assert detail["steps"][0]["detail"] == {"rows": 1}
    assert detail["steps_summary"]["factors"] == "done"

    with pytest.raises(NotFound):
        repo.pipeline_run(999_999)


def test_abandon_only_marks_running_row(pg: psycopg.Connection, repo: PgRepository) -> None:
    running = _run_row(pg, trade_date=T, status=STATUS_RUNNING, error="stale")
    other = _run_row(pg, trade_date=T - timedelta(days=1), status=STATUS_RUNNING)

    updated = repo.abandon_pipeline_run(running)
    assert updated["status"] == STATUS_FAILED
    assert "abandoned" in updated["error"]
    assert updated["finished_at"] is not None

    with pg.cursor() as cur:
        cur.execute("SELECT status, error FROM pipeline_run WHERE run_id = %s", (other,))
        assert cur.fetchone() == (STATUS_RUNNING, None)

    with pytest.raises(Conflict):
        repo.abandon_pipeline_run(running)
    with pytest.raises(NotFound):
        repo.abandon_pipeline_run(999_999)


# ---- 运行服务 ----


def test_service_rejects_non_trading_day_and_force_passes(
    pg: psycopg.Connection, connect: Callable[[], psycopg.Connection]
) -> None:
    _calendar(pg, CLOSED, is_open=False)
    service = _service(connect, lambda day, mode: _result(day, mode))

    with pytest.raises(NonTradingDay):
        service.start(CLOSED)

    payload = service.start(CLOSED, force=True)
    assert payload["status"] == STATUS_RUNNING
    assert service.wait_for(payload["run_id"], timeout=10)
    detail = PgRepository(connect_fn=connect).pipeline_run(payload["run_id"])
    assert detail["status"] == STATUS_DONE
    assert detail["steps_summary"] == {"ingest": "done", "factors": "done"}


def test_service_enforces_single_run_and_releases_lock(
    pg: psycopg.Connection, connect: Callable[[], psycopg.Connection]
) -> None:
    _calendar(pg, T, is_open=True)

    def slow(day: date, mode: str) -> PipelineResult:
        time.sleep(0.4)
        return _result(day, mode)

    service = _service(connect, slow, lock_key=LOCK_KEY + 1)
    first = service.start(T)
    with pytest.raises(RunInProgress):
        service.start(T)
    assert service.wait_for(first["run_id"], timeout=10)

    second = service.start(T)
    assert second["run_id"] == first["run_id"]  # 同日覆盖同一行
    assert service.wait_for(second["run_id"], timeout=10)


def test_service_marks_failed_when_runner_raises(
    pg: psycopg.Connection, connect: Callable[[], psycopg.Connection]
) -> None:
    _calendar(pg, T, is_open=True)

    def boom(day: date, mode: str) -> PipelineResult:
        raise RuntimeError("runner 崩了")

    service = _service(connect, boom, lock_key=LOCK_KEY + 2)
    payload = service.start(T)
    assert service.wait_for(payload["run_id"], timeout=10)

    detail = PgRepository(connect_fn=connect).pipeline_run(payload["run_id"])
    assert detail["status"] == STATUS_FAILED
    assert "RuntimeError" in detail["error"]
    assert detail["finished_at"] is not None

    # 异常路径也必须释放 advisory lock，下一次触发可成功
    service2 = _service(connect, lambda day, mode: _result(day, mode), lock_key=LOCK_KEY + 2)
    again = service2.start(T)
    assert service2.wait_for(again["run_id"], timeout=10)


def test_service_runner_can_report_degraded(
    pg: psycopg.Connection, connect: Callable[[], psycopg.Connection]
) -> None:
    _calendar(pg, T, is_open=True)
    service = _service(
        connect,
        lambda day, mode: _result(day, mode, status=STATUS_DEGRADED, error="部分步骤降级"),
        lock_key=LOCK_KEY + 3,
    )
    payload = service.start(T)
    assert service.wait_for(payload["run_id"], timeout=10)

    detail = PgRepository(connect_fn=connect).pipeline_run(payload["run_id"])
    assert detail["status"] == STATUS_DEGRADED
    assert detail["error"] == "部分步骤降级"
    assert detail["steps"][1]["status"] == "skipped"


# ---- 代码补全 ----


def _seed_stock(pg: psycopg.Connection) -> None:
    rows = [
        ("600519.SH", "贵州茅台", "SH", "主板"),
        ("600036.SH", "招商银行", "SH", "主板"),
        ("000001.SZ", "平安银行", "SZ", "主板"),
        ("300750.SZ", "宁德时代", "SZ", "创业板"),
    ]
    with pg.cursor() as cur:
        for symbol, name, exchange, board in rows:
            cur.execute(
                "INSERT INTO stock (symbol, name, exchange, board, list_date) "
                "VALUES (%s, %s, %s, %s, '2010-01-01')",
                (symbol, name, exchange, board),
            )


def test_search_symbols_matches_code_name_alias_and_order(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    _seed_stock(pg)
    (repo.data_dir / "symbol_alias.csv").write_text(
        "symbol,alias\n600519.SH,茅台\n600519.SH,白酒龙头\n",
        encoding="utf-8",
    )

    code_hits = repo.search_symbols("600")
    assert [hit["symbol"] for hit in code_hits] == ["600036.SH", "600519.SH"]
    assert {hit["matched_by"] for hit in code_hits} == {"code_prefix"}

    alias_hits = repo.search_symbols("茅台")
    assert [hit["symbol"] for hit in alias_hits] == ["600519.SH"]
    assert alias_hits[0]["matched_by"] == "alias_exact"
    assert alias_hits[0]["name"] == "贵州茅台"

    prefix_hits = repo.search_symbols("白酒")
    assert prefix_hits[0]["matched_by"] == "alias_prefix"

    name_hits = repo.search_symbols("贵州")
    assert name_hits[0]["matched_by"] == "name_prefix"

    board_hits = repo.search_symbols("银行", board="主板")
    assert [hit["symbol"] for hit in board_hits] == ["000001.SZ", "600036.SH"]
    assert repo.search_symbols("银行", board="创业板") == []

    assert repo.search_symbols("   ") == []


def test_search_symbols_falls_back_when_alias_file_missing(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    _seed_stock(pg)
    assert not (repo.data_dir / "symbol_alias.csv").exists()
    assert repo.search_symbols("宁德")[0]["symbol"] == "300750.SZ"


def test_symbol_index_cache_refreshes_after_ttl(pg: psycopg.Connection, repo: PgRepository) -> None:
    _seed_stock(pg)
    assert repo.search_symbols("600519")
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES ('600000.SH', '浦发银行', 'SH', '主板', '1999-11-10')"
        )
    assert repo.search_symbols("600000") == []
    repo.symbol_index_ttl = -1
    assert repo.search_symbols("600000")[0]["symbol"] == "600000.SH"


def test_symbol_index_and_alias_loader_edges(tmp_path: Path) -> None:
    aliases = tmp_path / "symbol_alias.csv"
    aliases.write_text(
        "symbol,alias\n\n600519.SH,\n600519.SH, 茅台 \n600519.SH,茅台\n", encoding="utf-8"
    )
    assert load_alias_file(aliases) == {"600519.SH": ("茅台",)}
    assert load_alias_file(tmp_path / "missing.csv") == {}

    index = SymbolIndex([SymbolRow("600519.SH", "贵州茅台", "主板", ("茅台",))])
    assert index.search("") == []
    assert index.search("519")[0].matched_by == "code_contains"
    assert index.search("茅台")[0].matched_by == "alias_exact"

    no_alias = SymbolIndex([SymbolRow("600519.SH", "贵州茅台", "主板")])
    assert no_alias.search("茅台")[0].matched_by == "name_contains"


# ---- 报告索引 ----


def _seed_june_calendar(pg: psycopg.Connection) -> list[date]:
    days: list[date] = []
    day = date(2026, 6, 1)
    while day <= date(2026, 6, 30):
        if day.weekday() < 5:
            _calendar(pg, day, is_open=True)
            days.append(day)
        day += timedelta(days=1)
    return days


def test_reports_index_marks_decision_week_end_month_end(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    days = _seed_june_calendar(pg)
    with pg.cursor() as cur:
        for decision_day in (date(2026, 6, 26), date(2026, 6, 30)):
            cur.execute(
                "INSERT INTO decision_report (trade_date, payload, content_hash) "
                "VALUES (%s, '{}'::jsonb, 'hash')",
                (decision_day,),
            )

    rows = repo.reports_index(limit=12)
    assert len(rows) == 12
    assert [row["trade_date"] for row in rows] == sorted(
        (day.isoformat() for day in days), reverse=True
    )[:12]

    by_day = {row["trade_date"]: row for row in rows}
    assert by_day["2026-06-30"] == {
        "trade_date": "2026-06-30",
        "has_decision": True,
        "has_weekly": True,
        "has_monthly": True,
    }
    assert by_day["2026-06-26"]["has_weekly"] is True
    assert by_day["2026-06-26"]["has_monthly"] is False
    assert by_day["2026-06-24"] == {
        "trade_date": "2026-06-24",
        "has_decision": False,
        "has_weekly": False,
        "has_monthly": False,
    }
    assert by_day["2026-06-30"]["has_decision"] is True


# ---- HTTP ----


@pytest.fixture
def client(repo: PgRepository, connect: Callable[[], psycopg.Connection]) -> TestClient:
    service = PipelineRunService(
        connect_fn=connect, runner=lambda day, mode: _result(day, mode), lock_key=LOCK_KEY + 200
    )
    return TestClient(
        create_app(
            repo,
            static_dir=Path("/nonexistent-dist"),
            run_service=service,
        )
    )


def test_api_start_run_validates_trading_day_and_polls_to_terminal(
    pg: psycopg.Connection,
    client: TestClient,
) -> None:
    _calendar(pg, CLOSED, is_open=False)
    rejected = client.post(
        "/api/pipeline/runs",
        json={"trade_date": CLOSED.isoformat(), "mode": "manual"},
    )
    assert rejected.status_code == 409
    assert "交易日" in rejected.json()["detail"]

    started = client.post(
        "/api/pipeline/runs",
        json={"trade_date": CLOSED.isoformat(), "mode": "manual", "force": True},
    )
    assert started.status_code == 202
    run_id = started.json()["run_id"]
    assert started.json()["status"] == STATUS_RUNNING

    detail = {"status": STATUS_RUNNING}
    for _ in range(50):
        detail = client.get(f"/api/pipeline/runs/{run_id}").json()
        if detail["status"] != STATUS_RUNNING:
            break
        time.sleep(0.1)
    assert detail["status"] == STATUS_DONE
    assert detail["steps"][0]["name"] == "ingest"

    listed = client.get("/api/pipeline/runs", params={"limit": 5}).json()
    assert listed[0]["run_id"] == run_id
    assert listed[0]["steps_summary"] == {"ingest": "done", "factors": "done"}

    assert client.get("/api/pipeline/runs/999999").status_code == 404


def test_api_abandon_rejects_non_running_run(pg: psycopg.Connection, client: TestClient) -> None:
    run_id = _run_row(pg, trade_date=T, status=STATUS_DONE, steps=_steps(), finished=True)
    response = client.post(f"/api/pipeline/runs/{run_id}/abandon")
    assert response.status_code == 409
    assert client.post("/api/pipeline/runs/999999/abandon").status_code == 404


def test_api_symbol_search_and_reports_index(pg: psycopg.Connection, client: TestClient) -> None:
    _seed_stock(pg)
    _seed_june_calendar(pg)

    assert client.get("/api/symbols/search", params={"q": " "}).status_code == 400
    hits = client.get("/api/symbols/search", params={"q": "600"}).json()
    assert [hit["symbol"] for hit in hits] == ["600036.SH", "600519.SH"]
    full_code_hits = client.get("/api/symbols/search", params={"q": "600519.SH"}).json()
    assert [(hit["symbol"], hit["name"], hit["matched_by"]) for hit in full_code_hits] == [
        ("600519.SH", "贵州茅台", "code_exact")
    ]

    index = client.get("/api/reports/index", params={"limit": 12}).json()
    assert len(index) == 12
    assert set(index[0]) == {"trade_date", "has_decision", "has_weekly", "has_monthly"}
