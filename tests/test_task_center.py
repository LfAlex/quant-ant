from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.api.schemas import PipelineRunStartRequest
from quant.backtest.strategy_runner import (
    BacktestCancelled,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.core.config import get_settings
from quant.factor.registry import FactorSpec, register_factor
from quant.pipeline import STEP_NAMES, DailyPipeline, InMemoryRunStore, PipelineSettings
from quant.tasks.definitions import TaskDefinitionService, _replay_earliest_missing
from quant.tasks.dispatcher import TaskDispatcher
from quant.tasks.ingest import normalize_ingest_params
from quant.tasks.replay import execute_replay_ingest, normalize_replay_params
from quant.tasks.service import TaskConflict, TaskNotFound, TaskService

SCHEMA = "task_center_test"


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            if conn.execute("SELECT to_regclass('public.task_run')").fetchone()[0] is None:
                pytest.skip("先执行 scripts/migrate_task_center_20261114.sql")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in (
                "task_definition",
                "task_run",
                "task_log",
                "task_work_item",
                "trade_calendar",
                "limit_pool",
                "top_traders",
                "margin_trading_detail",
                "factor_registry",
                "backtest_run",
                "pipeline_run",
            ):
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(
                f"""
                CREATE TABLE {SCHEMA}.alt_data_coverage (
                  trade_date date NOT NULL,
                  channel varchar(32) NOT NULL,
                  row_count integer NOT NULL CHECK (row_count >= 0),
                  fetched_at timestamptz NOT NULL DEFAULT now(),
                  PRIMARY KEY (trade_date, channel),
                  CHECK (channel IN ('limit_pool', 'top_traders', 'margin'))
                )
                """
            )
            cur.execute(
                f"""
                ALTER TABLE {SCHEMA}.task_run
                  ADD COLUMN IF NOT EXISTS auto_retry_limit integer DEFAULT 0,
                  ADD COLUMN IF NOT EXISTS auto_retry_interval_seconds integer DEFAULT 300,
                  ADD COLUMN IF NOT EXISTS retry_root_task_id bigint,
                  ADD COLUMN IF NOT EXISTS retry_attempt integer DEFAULT 0,
                  ADD COLUMN IF NOT EXISTS next_retry_at timestamptz
                """
            )
            cur.execute(
                f"""
                ALTER TABLE {SCHEMA}.task_run
                  ADD CONSTRAINT task_run_parent_fk
                  FOREIGN KEY (parent_task_id) REFERENCES {SCHEMA}.task_run(task_id)
                  ON DELETE SET NULL,
                  ADD CONSTRAINT task_run_retry_root_fk
                  FOREIGN KEY (retry_root_task_id) REFERENCES {SCHEMA}.task_run(task_id)
                  ON DELETE SET NULL;
                ALTER TABLE {SCHEMA}.task_log
                  ADD CONSTRAINT task_log_task_fk
                  FOREIGN KEY (task_id) REFERENCES {SCHEMA}.task_run(task_id) ON DELETE CASCADE;
                ALTER TABLE {SCHEMA}.task_work_item
                  ADD CONSTRAINT task_work_item_task_fk
                  FOREIGN KEY (task_id) REFERENCES {SCHEMA}.task_run(task_id) ON DELETE CASCADE,
                  ADD CONSTRAINT task_work_item_source_fk
                  FOREIGN KEY (source_task_id) REFERENCES {SCHEMA}.task_run(task_id)
                  ON DELETE SET NULL
                """
            )
            cur.execute(
                f"""
                ALTER TABLE {SCHEMA}.task_run DROP CONSTRAINT IF EXISTS task_run_status_check;
                ALTER TABLE {SCHEMA}.task_run ADD CONSTRAINT task_run_status_check
                  CHECK (status IN (
                    'queued', 'paused', 'running', 'succeeded', 'failed',
                    'cancelling', 'cancelled', 'abandoned'
                  ))
                """
            )
            cur.execute(
                f"ALTER TABLE {SCHEMA}.task_definition "
                "DROP COLUMN IF EXISTS depends_on_definition_id"
            )
            cur.execute(
                f"ALTER TABLE {SCHEMA}.task_run DROP COLUMN IF EXISTS depends_on_definition_id"
            )
            cur.execute(
                f"""
                CREATE TABLE {SCHEMA}.task_definition_dependency (
                  definition_id bigint NOT NULL
                    REFERENCES {SCHEMA}.task_definition(definition_id) ON DELETE CASCADE,
                  dependency_definition_id bigint NOT NULL
                    REFERENCES {SCHEMA}.task_definition(definition_id),
                  PRIMARY KEY (definition_id, dependency_definition_id)
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE {SCHEMA}.task_run_dependency (
                  task_id bigint NOT NULL
                    REFERENCES {SCHEMA}.task_run(task_id) ON DELETE CASCADE,
                  dependency_definition_id bigint NOT NULL,
                  PRIMARY KEY (task_id, dependency_definition_id)
                )
                """
            )
            cur.execute(
                f"ALTER TABLE {SCHEMA}.task_run DROP CONSTRAINT IF EXISTS fk_task_run_definition"
            )
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def connect() -> Callable[[], psycopg.Connection]:
    def _connect() -> psycopg.Connection:
        return psycopg.connect(
            get_settings().database_url,
            autocommit=True,
            options=f"-c search_path={SCHEMA}",
            connect_timeout=5,
        )

    return _connect


@pytest.fixture(autouse=True)
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(
            f"TRUNCATE {SCHEMA}.task_work_item, {SCHEMA}.task_log, "
            f"{SCHEMA}.task_run_dependency, {SCHEMA}.task_definition_dependency, "
            f"{SCHEMA}.task_run, {SCHEMA}.task_definition, {SCHEMA}.trade_calendar, "
            f"{SCHEMA}.limit_pool, {SCHEMA}.top_traders, {SCHEMA}.margin_trading_detail, "
            f"{SCHEMA}.alt_data_coverage, {SCHEMA}.factor_registry, "
            f"{SCHEMA}.backtest_run, {SCHEMA}.pipeline_run"
        )
    yield


def test_replay_params_default_backfill_and_validate_nonnegative_integer() -> None:
    params = {"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]}
    assert normalize_replay_params(params)["backfill_days"] == 30
    assert normalize_replay_params({**params, "backfill_days": 0})["backfill_days"] == 0
    for invalid in (-1, 1.5, "invalid", True):
        with pytest.raises(ValueError, match="backfill_days"):
            normalize_replay_params({**params, "backfill_days": invalid})


def _insert_trade_days(pg, days):
    with pg.cursor() as cur:
        cur.executemany(
            f"INSERT INTO {SCHEMA}.trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in days],
        )


def _insert_coverage(pg, rows):
    with pg.cursor() as cur:
        cur.executemany(
            f"INSERT INTO {SCHEMA}.alt_data_coverage (trade_date, channel, row_count) "
            "VALUES (%s, %s, %s)",
            rows,
        )


def test_replay_earliest_missing_skips_already_covered_days(pg) -> None:
    target = date(2026, 11, 13)
    days = [date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13)]
    _insert_trade_days(pg, days)
    _insert_coverage(
        pg,
        [
            (date(2026, 11, 11), "limit_pool", 10),
            (date(2026, 11, 11), "top_traders", 5),
            (date(2026, 11, 12), "limit_pool", 8),
            (date(2026, 11, 12), "top_traders", 4),
            (date(2026, 11, 12), "margin", 2),
        ],
    )
    assert _replay_earliest_missing(pg, target, 5, ["limit_pool", "top_traders", "margin"]) == date(
        2026, 11, 11
    )


def test_replay_earliest_missing_narrows_to_first_missing_day(pg) -> None:
    target = date(2026, 11, 13)
    days = [date(2026, 11, 9), date(2026, 11, 10), date(2026, 11, 13)]
    _insert_trade_days(pg, days)
    _insert_coverage(
        pg,
        [
            (date(2026, 11, 9), "limit_pool", 1),
            (date(2026, 11, 9), "top_traders", 1),
            (date(2026, 11, 9), "margin", 1),
        ],
    )
    assert _replay_earliest_missing(pg, target, 5, ["limit_pool", "top_traders", "margin"]) == date(
        2026, 11, 10
    )


def test_replay_earliest_missing_falls_back_to_target_when_all_covered(pg) -> None:
    target = date(2026, 11, 13)
    days = [date(2026, 11, 12), date(2026, 11, 13)]
    _insert_trade_days(pg, days)
    _insert_coverage(
        pg,
        [(day, channel, 1) for day in days for channel in ("limit_pool", "top_traders", "margin")],
    )
    assert (
        _replay_earliest_missing(pg, target, 5, ["limit_pool", "top_traders", "margin"]) == target
    )


def test_replay_earliest_missing_zero_backfill_returns_target(pg) -> None:
    target = date(2026, 11, 13)
    assert _replay_earliest_missing(pg, target, 0, ["limit_pool"]) == target


def test_ingest_backfill_is_unbounded_and_rejects_bool_and_fraction() -> None:
    params = {"symbols": ["000001.SZ"]}
    assert normalize_ingest_params({**params, "backfill_days": 10_000})["backfill_days"] == 10_000
    for invalid in (True, False, 1.5):
        with pytest.raises(ValueError, match="backfill_days 必须是大于等于 0 的整数"):
            normalize_ingest_params({**params, "backfill_days": invalid})


def test_pipeline_params_default_and_validate_fund_flow_backfill() -> None:
    params = {"trade_date": "2026-11-13", "mode": "manual"}
    assert PipelineRunStartRequest.model_validate(params).fund_flow_backfill_days == 0
    assert (
        PipelineRunStartRequest.model_validate(
            {**params, "fund_flow_backfill_days": 30}
        ).fund_flow_backfill_days
        == 30
    )
    for invalid in (-1, 1.5, "invalid", True, 31):
        with pytest.raises(ValueError, match="fund_flow_backfill_days"):
            PipelineRunStartRequest.model_validate({**params, "fund_flow_backfill_days": invalid})


def test_task_service_progress_cancel_and_abandon_are_terminal_safe(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    task = service.create(name="测试任务", kind="daily_ingest", progress_total=2)
    service.start(int(task["task_id"]))
    service.progress(int(task["task_id"]), 1, message="完成第一项")
    cancelling = service.cancel(int(task["task_id"]))
    assert cancelling["status"] == "cancelling"
    service.cancelled(int(task["task_id"]), {"attempted": 1})
    service.succeed(int(task["task_id"]), {"attempted": 2})
    finished = service.get(int(task["task_id"]))
    assert finished["status"] == "cancelled"
    assert finished["result"] == {"attempted": 1}
    assert service.logs(int(task["task_id"]))[0]["message"] == "完成第一项"

    zombie = service.create(name="僵尸任务", kind="daily_pipeline", status="running")
    abandoned = service.abandon(int(zombie["task_id"]))
    assert abandoned["status"] == "abandoned"
    service.fail(int(zombie["task_id"]), "后台线程迟到失败")
    assert service.get(int(zombie["task_id"]))["status"] == "abandoned"


def test_pause_resume_preserve_snapshots_and_skip_claim_and_recover(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    next_retry_at = datetime.now(UTC) + timedelta(minutes=5)
    run_at = datetime.now(UTC) - timedelta(seconds=1)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO task_definition (definition_id, name, kind, schedule_type) VALUES "
            "(3, '前置 3', 'daily_ingest', 'once'), "
            "(9, '前置 9', 'daily_ingest', 'once')"
        )
    for definition_id in (3, 9):
        dependency = service.create(
            name=f"成功前置 {definition_id}",
            kind="replay_ingest",
            definition_id=definition_id,
            run_at=run_at,
        )
        service.succeed(int(dependency["task_id"]))
    task = service.create(
        name="暂停任务",
        kind="replay_ingest",
        run_at=run_at,
        depends_on_definition_ids=[9, 3],
        auto_retry_limit=3,
        auto_retry_interval_seconds=45,
        retry_attempt=1,
        next_retry_at=next_retry_at,
    )
    task_id = int(task["task_id"])
    snapshot_keys = (
        "run_at",
        "depends_on_definition_ids",
        "auto_retry_limit",
        "auto_retry_interval_seconds",
        "retry_attempt",
        "next_retry_at",
    )
    snapshot = {key: task[key] for key in snapshot_keys}

    paused = service.pause(task_id)
    assert paused["status"] == "paused"
    assert {key: paused[key] for key in snapshot_keys} == snapshot
    assert service.claim_due("replay_ingest") == []
    assert service.recover_interrupted() == {"requeued": 0, "cancelled": 0}
    assert service.get(task_id)["status"] == "paused"
    with pytest.raises(TaskConflict):
        service.pause(task_id)

    resumed = service.resume(task_id)
    assert resumed["status"] == "queued"
    assert {key: resumed[key] for key in snapshot_keys} == snapshot
    with pytest.raises(TaskConflict):
        service.resume(task_id)
    claimed = service.claim_due("replay_ingest")
    assert [int(item["task_id"]) for item in claimed] == [task_id]

    for missing_operation in (service.pause, service.resume, service.delete):
        with pytest.raises(TaskNotFound):
            missing_operation(999_999)


def test_cancel_paused_is_immediately_terminal(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    task = service.create(name="暂停后取消", kind="daily_ingest")
    task_id = int(task["task_id"])
    service.pause(task_id)

    cancelled = service.cancel(task_id)
    assert cancelled["status"] == "cancelled"
    assert cancelled["finished_at"] is not None
    with pytest.raises(TaskConflict):
        service.resume(task_id)


@pytest.mark.parametrize(
    "status",
    ["queued", "paused", "succeeded", "failed", "cancelled", "abandoned", "running", "cancelling"],
)
def test_delete_enforces_task_status(pg, connect, status) -> None:
    service = TaskService(connect_fn=connect)
    task = service.create(name=f"删除 {status}", kind="daily_ingest")
    task_id = int(task["task_id"])
    with pg.cursor() as cur:
        cur.execute("UPDATE task_run SET status = %s WHERE task_id = %s", (status, task_id))

    if status in ("running", "cancelling"):
        with pytest.raises(TaskConflict):
            service.delete(task_id)
        assert service.get(task_id)["status"] == status
    else:
        service.delete(task_id)
        with pytest.raises(TaskNotFound):
            service.get(task_id)


def test_delete_cascades_task_details_and_preserves_original_runs(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO pipeline_run "
            "(run_id, trade_date, data_snapshot_date, mode, status, steps) VALUES "
            "(701, '2026-11-13', '2026-11-13', 'manual', 'done', '[]')"
        )
        cur.execute("INSERT INTO backtest_run (run_id, params, status) VALUES (702, '{}', 'done')")
    pipeline = service.create(
        name="删除日终记录",
        kind="daily_pipeline",
        source_type="pipeline_run",
        source_id=701,
        depends_on_definition_ids=[11],
    )
    pipeline_id = int(pipeline["task_id"])
    service.record_work_item(pipeline_id, "pipeline", "daily", "succeeded")
    service.log(pipeline_id, "info", "待级联删除")
    service.succeed(pipeline_id)
    backtest = service.create(
        name="删除回测记录", kind="strategy_backtest", source_type="backtest_run", source_id=702
    )
    service.succeed(int(backtest["task_id"]))

    service.delete(pipeline_id)
    service.delete(int(backtest["task_id"]))

    with pg.cursor() as cur:
        cur.execute(
            "SELECT (SELECT count(*) FROM task_run), (SELECT count(*) FROM task_log), "
            "(SELECT count(*) FROM task_work_item), (SELECT count(*) FROM task_run_dependency), "
            "(SELECT count(*) FROM pipeline_run), (SELECT count(*) FROM backtest_run)"
        )
        assert cur.fetchone() == (0, 0, 0, 0, 1, 1)


def test_delete_rejects_active_retry_children(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    parent = service.create(name="重试来源", kind="daily_ingest")
    parent_id = int(parent["task_id"])
    service.cancel(parent_id)
    child = service.create(name="活跃重试", kind="daily_ingest", parent_task_id=parent_id)
    child_id = int(child["task_id"])

    with pg.cursor() as cur:
        for status in ("queued", "running", "cancelling", "paused"):
            cur.execute("UPDATE task_run SET status = %s WHERE task_id = %s", (status, child_id))
            with pytest.raises(TaskConflict, match="活跃重试"):
                service.delete(parent_id)
        cur.execute("UPDATE task_run SET status = 'cancelled' WHERE task_id = %s", (child_id,))

    service.delete(parent_id)
    assert service.get(child_id)["parent_task_id"] is None


def test_delete_rejects_active_work_item_source(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    source = service.create(name="工作项来源", kind="replay_ingest")
    source_id = int(source["task_id"])
    service.record_work_item(source_id, "unit", "limit_pool", "succeeded")
    service.succeed(source_id)
    owner = service.create(name="引用来源的任务", kind="replay_ingest")
    owner_id = int(owner["task_id"])
    assert service.copy_successful_work_items(owner_id, source_id) == 1

    with pg.cursor() as cur:
        for status in ("queued", "running", "cancelling", "paused"):
            cur.execute("UPDATE task_run SET status = %s WHERE task_id = %s", (status, owner_id))
            with pytest.raises(TaskConflict, match="活跃工作项"):
                service.delete(source_id)

    service.cancel(owner_id)
    service.delete(source_id)
    assert service.work_items(owner_id)[0]["source_task_id"] is None


def test_pipeline_retry_rebinds_reused_run_to_new_task(pg, connect) -> None:
    from quant.pipeline.service import PipelineRunService

    tasks = TaskService(connect_fn=connect)
    original = tasks.create(
        name="原日终任务",
        kind="daily_pipeline",
        status="running",
        params={"trade_date": "2026-11-13", "mode": "manual", "force": True},
        source_type="pipeline_run",
        source_id=617,
    )
    tasks.succeed(int(original["task_id"]), {"status": "done"})
    retry = tasks.create(
        name="重试日终任务",
        kind="daily_pipeline",
        status="running",
        params={"trade_date": "2026-11-13", "mode": "manual", "force": True},
        parent_task_id=int(original["task_id"]),
    )
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO pipeline_run "
            "(run_id, trade_date, data_snapshot_date, mode, status, steps) VALUES "
            "(617, '2026-11-13', '2026-11-13', 'manual', 'done', '[]')"
        )

    def runner(day, mode):
        return SimpleNamespace(
            run_id=617, trade_date=day, mode=mode, status="done", steps=[], error=None, ok=True
        )

    service = PipelineRunService(
        connect_fn=connect, runner=runner, task_service=tasks, lock_key=0x12345678
    )
    payload = service.start(
        date(2026, 11, 13),
        mode="manual",
        force=True,
        existing_task_id=int(retry["task_id"]),
    )
    assert payload["run_id"] == 617
    assert service.wait_for(617)

    original_after = tasks.get(int(original["task_id"]))
    retry_after = tasks.get(int(retry["task_id"]))
    assert (original_after["source_type"], original_after["source_id"]) == (None, None)
    assert (retry_after["source_type"], retry_after["source_id"]) == ("pipeline_run", "617")
    assert retry_after["status"] == "succeeded"
    assert retry_after["parent_task_id"] == original["task_id"]


def test_active_pipeline_abandon_requests_cancel_instead_of_fake_terminal(pg, connect) -> None:
    from quant.pipeline.service import PipelineRunService

    tasks = TaskService(connect_fn=connect)
    task = tasks.create(
        name="活跃日终取消",
        kind="daily_pipeline",
        status="running",
        params={"trade_date": "2026-11-13", "mode": "manual", "force": True},
    )
    task_id = int(task["task_id"])
    release = threading.Event()
    holder: dict[str, int] = {}

    def runner(day, mode):
        release.wait(timeout=5)
        return SimpleNamespace(
            run_id=holder["run_id"],
            trade_date=day,
            mode=mode,
            status="cancelled",
            steps=[],
            error="用户取消",
            ok=False,
        )

    service = PipelineRunService(
        connect_fn=connect, runner=runner, task_service=tasks, lock_key=0x12345679
    )
    payload = service.start(date(2026, 11, 13), mode="manual", force=True, existing_task_id=task_id)
    holder["run_id"] = int(payload["run_id"])
    try:
        abandoned = service.abandon_task(task_id)
        assert abandoned["status"] == "cancelling"
        assert abandoned["status"] != "abandoned"
    finally:
        release.set()
    assert service.wait_for(int(payload["run_id"]))
    assert tasks.get(task_id)["status"] == "cancelled"


def test_restart_requeues_original_task_and_preserves_cancel_and_work_items(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    running = service.create(
        name="中断任务",
        kind="daily_ingest",
        params={"symbols": ["000001.SZ"]},
        status="running",
        progress_total=2,
    )
    running_id = int(running["task_id"])
    service.record_work_item(running_id, "symbol:000001.SZ", "daily", "succeeded", row_count=10)
    cancelling = service.create(name="取消任务", kind="replay_ingest", status="running")
    cancelling_id = int(cancelling["task_id"])
    service.cancel(cancelling_id)
    queued = service.create(name="待运行任务", kind="daily_pipeline")

    assert service.recover_interrupted() == {"requeued": 1, "cancelled": 1}
    recovered = service.get(running_id)
    assert recovered["status"] == "queued"
    assert recovered["params"] == {"symbols": ["000001.SZ"]}
    assert recovered["retry_attempt"] == 0
    assert service.work_items(running_id)[0]["status"] == "succeeded"
    assert service.get(cancelling_id)["status"] == "cancelled"
    assert service.get(int(queued["task_id"]))["status"] == "queued"
    assert service.claim_due("replay_ingest") == []
    assert service.recover_interrupted() == {"requeued": 0, "cancelled": 0}
    assert "重新排队" in service.logs(running_id)[-1]["message"]

    service.cancel(running_id)
    assert service.get(running_id)["status"] == "cancelled"


def test_requeue_later_yields_to_existing_pipeline_run(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    task = service.create(name="日终让位", kind="daily_pipeline", status="running")
    task_id = int(task["task_id"])

    assert service.requeue_later(
        task_id, delay_seconds=120, message="已有日终运行在执行，120 秒后自动重试"
    )
    row = service.get(task_id)
    assert row["status"] == "queued"
    assert row["error"] is None
    assert row["next_retry_at"] is None
    assert service.claim_due("daily_pipeline") == []
    assert "120 秒后自动重试" in service.logs(task_id)[-1]["message"]
    assert service.requeue_later(task_id, delay_seconds=1) is False


def test_channel_cooldown_roundtrip(pg, connect) -> None:
    from datetime import datetime, timedelta

    from quant.data.fund_flow import (
        clear_channel_cooldown,
        load_channel_cooldown,
        set_channel_cooldown,
    )

    conn = connect()
    try:
        until = datetime.now(UTC) + timedelta(hours=2)
        set_channel_cooldown(conn, until, "渠道连续失败", "test_channel")
        loaded = load_channel_cooldown(conn, "test_channel")
        assert loaded is not None
        assert abs((loaded - until).total_seconds()) < 5
        clear_channel_cooldown(conn, "test_channel")
        assert load_channel_cooldown(conn, "test_channel") is None
    finally:
        conn.close()


def test_restart_closes_stale_run_records_without_failing_recoverable_tasks(pg, connect) -> None:
    repository = PgRepository(connect_fn=connect)
    service = repository.task_service
    backtest = service.create(
        name="中断回测",
        kind="strategy_backtest",
        status="running",
        source_type="backtest_run",
        source_id=101,
    )
    cancelled_backtest = service.create(
        name="取消回测",
        kind="strategy_backtest",
        status="running",
        source_type="backtest_run",
        source_id=102,
    )
    service.cancel(int(cancelled_backtest["task_id"]))
    pipeline = service.create(
        name="中断日终",
        kind="daily_pipeline",
        status="running",
        source_type="pipeline_run",
        source_id=201,
    )
    cancelled_pipeline = service.create(
        name="取消日终",
        kind="daily_pipeline",
        status="running",
        source_type="pipeline_run",
        source_id=202,
    )
    service.cancel(int(cancelled_pipeline["task_id"]))
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO backtest_run (run_id, strategy_id, params, status) VALUES "
            "(101, 1, '{}', 'running'), (102, 1, '{}', 'running')"
        )
        cur.execute(
            "INSERT INTO pipeline_run "
            "(run_id, trade_date, data_snapshot_date, mode, status, steps) VALUES "
            "(201, '2026-11-13', '2026-11-13', 'manual', 'running', '[]'), "
            "(202, '2026-11-14', '2026-11-14', 'manual', 'running', '[]')"
        )

    assert repository.recover_interrupted_backtests() == 2
    assert repository.recover_interrupted_pipeline_runs() == 1
    with pg.cursor() as cur:
        cur.execute("SELECT run_id, status FROM backtest_run ORDER BY run_id")
        assert cur.fetchall() == [(101, "failed"), (102, "cancelled")]
        cur.execute("SELECT run_id, status FROM pipeline_run ORDER BY run_id")
        assert cur.fetchall() == [(201, "running"), (202, "cancelled")]
    assert service.get(int(backtest["task_id"]))["status"] == "running"
    assert service.get(int(cancelled_backtest["task_id"]))["status"] == "cancelling"

    assert service.recover_interrupted() == {"requeued": 2, "cancelled": 2}
    assert service.get(int(backtest["task_id"]))["status"] == "queued"
    assert service.get(int(pipeline["task_id"]))["status"] == "queued"
    assert service.get(int(cancelled_backtest["task_id"]))["status"] == "cancelled"
    assert service.get(int(cancelled_pipeline["task_id"]))["status"] == "cancelled"


def test_task_idempotency_due_claim_and_successful_work_item_retry(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    run_at = datetime.now(UTC) + timedelta(hours=1)
    task = service.create(
        name="定时复盘", kind="replay_ingest", run_at=run_at, idempotency_key="same-request"
    )
    repeated = service.create(
        name="重复提交", kind="replay_ingest", run_at=run_at, idempotency_key="same-request"
    )
    assert repeated["task_id"] == task["task_id"]
    assert service.claim_due("replay_ingest") == []

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_run SET run_at = now() - interval '1 second' WHERE task_id = %s",
            (task["task_id"],),
        )
    claimed = service.claim_due("replay_ingest")
    assert [item["task_id"] for item in claimed] == [task["task_id"]]
    assert service.claim_due("replay_ingest") == []
    service.record_work_item(
        int(task["task_id"]),
        "2026-11-13:limit_pool",
        "limit_pool",
        "succeeded",
        row_count=0,
        result={"trade_date": "2026-11-13", "rows": 0},
    )
    service.fail(int(task["task_id"]), "另一个渠道失败")

    retry = service.create(
        name="重试复盘", kind="replay_ingest", parent_task_id=int(task["task_id"])
    )
    assert retry["retry_root_task_id"] == task["task_id"]
    assert service.copy_successful_work_items(int(retry["task_id"]), int(task["task_id"])) == 1
    assert service.work_items(int(retry["task_id"]))[0]["status"] == "skipped"


def test_auto_retry_only_schedules_ingest_failures_below_limit(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    before = datetime.now(UTC)
    failed = service.create(
        name="自动重试",
        kind="daily_ingest",
        auto_retry_limit=2,
        auto_retry_interval_seconds=45,
    )
    service.fail(int(failed["task_id"]), "临时故障")
    failed = service.get(int(failed["task_id"]))
    after = datetime.now(UTC)
    assert failed["auto_retry_limit"] == 2
    assert failed["auto_retry_interval_seconds"] == 45
    # next_retry_at 带 Asia/Shanghai 时区，先统一到 UTC 再比较。
    next_retry_utc = failed["next_retry_at"].astimezone(UTC)
    assert before + timedelta(seconds=45) <= next_retry_utc
    assert next_retry_utc <= after + timedelta(seconds=45)

    capped = service.create(
        name="已达上限", kind="replay_ingest", auto_retry_limit=2, retry_attempt=2
    )
    service.fail(int(capped["task_id"]), "仍失败")
    unsupported = service.create(name="不支持", kind="daily_pipeline", auto_retry_limit=2)
    service.fail(int(unsupported["task_id"]), "失败")
    succeeded = service.create(name="成功", kind="daily_ingest", auto_retry_limit=2)
    service.succeed(int(succeeded["task_id"]))
    future = datetime.now(UTC) + timedelta(minutes=5)
    cancelled = service.create(
        name="取消", kind="daily_ingest", auto_retry_limit=2, next_retry_at=future
    )
    service.cancel(int(cancelled["task_id"]))
    abandoned = service.create(
        name="僵尸", kind="daily_ingest", auto_retry_limit=2, next_retry_at=future
    )
    service.abandon(int(abandoned["task_id"]))

    for task_id in (
        capped["task_id"],
        unsupported["task_id"],
        succeeded["task_id"],
        cancelled["task_id"],
        abandoned["task_id"],
    ):
        assert service.get(int(task_id))["next_retry_at"] is None


def test_materialize_due_retries_snapshots_chain_and_is_idempotent(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    definition_id = 37
    params = {
        "start": "2026-11-13",
        "end": "2026-11-13",
        "channels": ["limit_pool", "top_traders"],
    }
    original = service.create(
        name="自动复盘",
        kind="replay_ingest",
        params=params,
        progress_total=2,
        definition_id=definition_id,
        occurrence_key="once",
        auto_retry_limit=1,
        auto_retry_interval_seconds=60,
    )
    original_id = int(original["task_id"])
    service.start(original_id)
    service.record_work_item(
        original_id, "2026-11-13:limit_pool", "limit_pool", "succeeded", row_count=3
    )
    service.record_work_item(
        original_id, "2026-11-13:top_traders", "top_traders", "failed", error="上游失败"
    )
    service.fail(original_id, "部分失败")
    assert service.materialize_due_retries() == []

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_run SET next_retry_at = now() - interval '1 second' WHERE task_id = %s",
            (original_id,),
        )
    before = datetime.now(UTC)
    created = service.materialize_due_retries()
    after = datetime.now(UTC)
    assert len(created) == 1
    retry = created[0]
    retry_id = int(retry["task_id"])
    assert retry["parent_task_id"] == original_id
    assert retry["retry_root_task_id"] == original_id
    assert retry["retry_attempt"] == 1
    assert retry["params"] == params
    assert retry["definition_id"] == definition_id
    assert retry["occurrence_key"] == "once:auto:1"
    assert retry["auto_retry_limit"] == 1
    assert retry["auto_retry_interval_seconds"] == 60
    assert retry["next_retry_at"] is None
    assert before <= retry["run_at"] <= after
    assert service.get(original_id)["next_retry_at"] is None
    items = service.work_items(retry_id)
    assert len(items) == 1
    assert items[0]["unit_key"] == "2026-11-13:limit_pool"
    assert items[0]["status"] == "skipped"
    assert items[0]["source_task_id"] == original_id

    assert service.materialize_due_retries() == []
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_run SET next_retry_at = now() - interval '1 second' WHERE task_id = %s",
            (original_id,),
        )
    repeated = service.materialize_due_retries()
    assert [int(task["task_id"]) for task in repeated] == [retry_id]
    assert len(service.list()) == 2
    assert len(service.work_items(retry_id)) == 1


def test_retry_occurrence_keys_stay_relative_to_root_occurrence(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    original = service.create(
        name="多级重试",
        kind="daily_ingest",
        definition_id=1,
        occurrence_key="daily:2026-11-13",
        auto_retry_limit=2,
        auto_retry_interval_seconds=0,
    )
    parent = original
    for attempt in (1, 2):
        parent_id = int(parent["task_id"])
        service.fail(parent_id, "临时故障")
        with pg.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET next_retry_at = now() - interval '1 second' "
                "WHERE task_id = %s",
                (parent_id,),
            )
        created = service.materialize_due_retries()
        assert len(created) == 1
        parent = created[0]
        assert parent["occurrence_key"] == f"daily:2026-11-13:auto:{attempt}"
        assert parent["retry_attempt"] == attempt


def test_dispatcher_materializes_due_retry_before_claim(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    original = service.create(
        name="立即重试",
        kind="daily_ingest",
        auto_retry_limit=1,
        auto_retry_interval_seconds=0,
    )
    service.fail(int(original["task_id"]), "临时故障")
    calls: list[int] = []
    dispatcher = TaskDispatcher(
        service, {"daily_ingest": lambda task: calls.append(int(task["task_id"]))}
    )
    assert dispatcher.dispatch_due() == 1
    retry = next(task for task in service.list() if task["parent_task_id"] == original["task_id"])
    assert dispatcher.wait_for(int(retry["task_id"]), timeout=5)
    assert calls == [retry["task_id"]]


def test_dispatcher_delegates_ingest_retry_chain_to_handler(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    original = service.create(name="原任务", kind="daily_ingest")
    service.start(int(original["task_id"]))
    service.record_work_item(
        int(original["task_id"]), "symbol:000001.SZ", "daily", "succeeded", row_count=10
    )
    service.succeed(int(original["task_id"]))
    retry = service.create(
        name="重试任务", kind="daily_ingest", parent_task_id=int(original["task_id"])
    )
    service.copy_successful_work_items(int(retry["task_id"]), int(original["task_id"]))
    calls: list[int] = []

    def handler(task: dict[str, Any]) -> None:
        task_id = int(task["task_id"])
        calls.append(task_id)
        service.succeed(task_id, {"handled": True})

    dispatcher = TaskDispatcher(service, {"daily_ingest": handler})
    assert dispatcher.dispatch_due() == 1
    assert dispatcher.wait_for(int(retry["task_id"]), timeout=5)
    assert calls == [retry["task_id"]]
    finished = service.get(int(retry["task_id"]))
    assert finished["status"] == "succeeded"
    assert finished["result"] == {"handled": True}


def test_replay_retry_only_executes_failed_channel(pg, connect) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true) "
            "ON CONFLICT (cal_date) DO UPDATE SET is_open = true",
            (date(2026, 11, 13),),
        )

    class Source:
        def __init__(self, fail_top: bool) -> None:
            self.fail_top = fail_top
            self.calls: list[str] = []

        def limit_pool(self, day: date) -> list[Any]:
            self.calls.append("limit_pool")
            return []

        def top_traders(self, day: date) -> list[Any]:
            self.calls.append("top_traders")
            if self.fail_top:
                raise RuntimeError("上游失败")
            return []

        def close(self) -> None:
            pass

    service = TaskService(connect_fn=connect)
    params = {"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool", "top_traders"]}
    original = service.create(name="复盘", kind="replay_ingest", params=params)
    service.start(int(original["task_id"]))
    first_source = Source(fail_top=True)
    execute_replay_ingest(
        task_service=service,
        task_id=int(original["task_id"]),
        connect_fn=connect,
        params=params,
        source=first_source,
    )
    assert service.get(int(original["task_id"]))["status"] == "failed"
    assert first_source.calls == ["limit_pool", "top_traders"]
    with pg.cursor() as cur:
        cur.execute("SELECT channel, row_count FROM alt_data_coverage ORDER BY channel")
        assert cur.fetchall() == [("limit_pool", 0)]

    retry = service.create(
        name="复盘重试",
        kind="replay_ingest",
        params=params,
        parent_task_id=int(original["task_id"]),
    )
    service.copy_successful_work_items(int(retry["task_id"]), int(original["task_id"]))
    service.start(int(retry["task_id"]))
    retry_source = Source(fail_top=False)
    execute_replay_ingest(
        task_service=service,
        task_id=int(retry["task_id"]),
        connect_fn=connect,
        params=params,
        source=retry_source,
    )
    assert retry_source.calls == ["top_traders"]
    assert service.get(int(retry["task_id"]))["status"] == "succeeded"
    items = service.work_items(int(retry["task_id"]))
    assert {item["status"] for item in items} == {"skipped", "succeeded"}


def test_replay_zero_rows_coverage_skips_across_tasks_and_records_work_items(
    pg,
    connect,
) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            (date(2026, 11, 13),),
        )

    class Source:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def limit_pool(self, day: date) -> list[Any]:
            self.calls.append("limit_pool")
            return []

        def top_traders(self, day: date) -> list[Any]:
            self.calls.append("top_traders")
            return []

        def close(self) -> None:
            pass

    service = TaskService(connect_fn=connect)
    params = {
        "start": "2026-11-13",
        "end": "2026-11-13",
        "channels": ["limit_pool", "top_traders"],
    }
    first = service.create(name="首次复盘", kind="replay_ingest", params=params)
    first_id = int(first["task_id"])
    service.start(first_id)
    first_source = Source()
    execute_replay_ingest(
        task_service=service,
        task_id=first_id,
        connect_fn=connect,
        params=params,
        source=first_source,
    )
    assert first_source.calls == ["limit_pool", "top_traders"]
    assert service.get(first_id)["result"]["refreshed"] == {
        "2026-11-13:limit_pool": 0,
        "2026-11-13:top_traders": 0,
    }
    with pg.cursor() as cur:
        cur.execute("SELECT channel, row_count FROM alt_data_coverage ORDER BY channel")
        assert cur.fetchall() == [("limit_pool", 0), ("top_traders", 0)]

    second = service.create(name="跨任务复盘", kind="replay_ingest", params=params)
    second_id = int(second["task_id"])
    service.start(second_id)
    second_source = Source()
    execute_replay_ingest(
        task_service=service,
        task_id=second_id,
        connect_fn=connect,
        params=params,
        source=second_source,
    )
    assert second_source.calls == []
    assert service.get(second_id)["result"]["skipped"] == 2
    assert service.get(second_id)["result"]["executed"] == 0
    items = service.work_items(second_id)
    assert [(item["unit_key"], item["status"], item["row_count"]) for item in items] == [
        ("2026-11-13:limit_pool", "skipped", 0),
        ("2026-11-13:top_traders", "skipped", 0),
    ]


def test_replay_restart_skips_succeeded_item_in_original_task(pg, connect) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            (date(2026, 11, 13),),
        )

    class Source:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def limit_pool(self, day: date) -> list[Any]:
            self.calls.append("limit_pool")
            return []

        def top_traders(self, day: date) -> list[Any]:
            self.calls.append("top_traders")
            return []

        def close(self) -> None:
            pass

    service = TaskService(connect_fn=connect)
    params = {
        "start": "2026-11-13",
        "end": "2026-11-13",
        "channels": ["limit_pool", "top_traders"],
    }
    task = service.create(name="中断复盘", kind="replay_ingest", params=params, status="running")
    task_id = int(task["task_id"])
    service.record_work_item(task_id, "2026-11-13:limit_pool", "limit_pool", "succeeded")
    service.record_work_item(
        task_id, "2026-11-13:top_traders", "top_traders", "failed", error="中断"
    )
    assert service.recover_interrupted()["requeued"] == 1
    service.start(task_id)
    source = Source()
    execute_replay_ingest(
        task_service=service,
        task_id=task_id,
        connect_fn=connect,
        params=params,
        source=source,
    )
    assert source.calls == ["top_traders"]
    assert service.get(task_id)["status"] == "succeeded"
    assert {item["status"] for item in service.work_items(task_id)} == {"succeeded"}


def test_task_api_returns_503_without_task_service() -> None:
    client = TestClient(create_app(repo=SimpleNamespace()))
    response = client.get("/api/tasks")
    assert response.status_code == 503


def test_task_pause_resume_delete_api(pg, connect, tmp_path, monkeypatch) -> None:
    dispatchers = []

    class Dispatcher:
        def __init__(self, *args, **kwargs) -> None:
            self.wakes = 0
            dispatchers.append(self)

        def wake(self) -> None:
            self.wakes += 1

    monkeypatch.setattr("quant.api.app.TaskDispatcher", Dispatcher)
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))
    task = service.create(name="接口暂停", kind="daily_ingest")
    task_id = int(task["task_id"])

    paused = client.post(f"/api/tasks/{task_id}/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"
    assert dispatchers[0].wakes == 0
    assert client.post(f"/api/tasks/{task_id}/pause").status_code == 409

    resumed = client.post(f"/api/tasks/{task_id}/resume")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "queued"
    assert dispatchers[0].wakes == 1
    assert client.post(f"/api/tasks/{task_id}/resume").status_code == 409
    assert dispatchers[0].wakes == 1

    running = service.create(name="接口运行中", kind="daily_ingest", status="running")
    running_id = int(running["task_id"])
    assert client.delete(f"/api/tasks/{running_id}").status_code == 409
    deleted = client.delete(f"/api/tasks/{task_id}")
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""

    for method, path in (
        ("post", f"/api/tasks/{task_id}/pause"),
        ("post", f"/api/tasks/{task_id}/resume"),
        ("delete", f"/api/tasks/{task_id}"),
    ):
        assert getattr(client, method)(path).status_code == 404


def test_board_refresh_can_be_created_via_unified_queue(pg, connect, tmp_path) -> None:
    """立即执行板块归属刷新也要能走 /api/tasks，和定时定义共用同一套归一化。"""
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    created = client.post(
        "/api/tasks",
        json={"template": "board_refresh", "params": {"snap_date": "2026-11-27"}},
    )
    assert created.status_code == 202, created.text
    assert created.json()["status"] == "queued"
    task = service.get(created.json()["task_id"])
    assert task["kind"] == "board_refresh"
    assert task["params"]["snap_date"] == "2026-11-27"
    assert task["params"]["include_sw"] is True
    assert task["params"]["include_em"] is True
    assert task["params"]["include_concepts"] is True


def test_index_refresh_can_be_created_via_unified_queue(pg, connect, tmp_path) -> None:
    """大盘指数刷新立即执行也要能走 /api/tasks。"""
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    created = client.post(
        "/api/tasks",
        json={
            "template": "index_refresh",
            "params": {"trade_date": "2026-11-27", "codes": ["000001.SH"]},
        },
    )
    assert created.status_code == 202, created.text
    assert created.json()["status"] == "queued"
    task = service.get(created.json()["task_id"])
    assert task["kind"] == "index_refresh"
    assert task["params"]["trade_date"] == "2026-11-27"
    assert task["params"]["codes"] == ["000001.SH"]
    assert task["params"]["lookback_days"] == 3


def test_social_ingest_can_be_created_via_unified_queue(pg, connect, tmp_path) -> None:
    """社区舆情采集立即执行也要能走 /api/tasks，和定时定义共用同一套归一化。"""
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    created = client.post(
        "/api/tasks",
        json={
            "template": "social_ingest",
            "params": {
                "trade_date": "2026-11-27",
                "platforms": ["taoguba"],
                "symbols": ["000001.SZ"],
                "pages": 1,
            },
        },
    )
    assert created.status_code == 202, created.text
    assert created.json()["status"] == "queued"
    task = service.get(created.json()["task_id"])
    assert task["kind"] == "social_ingest"
    assert task["params"]["platforms"] == ["taoguba"]
    assert task["params"]["symbols"] == ["000001.SZ"]
    assert task["params"]["pages"] == 1
    assert task["params"]["resume"] is True


def test_social_watch_can_be_created_via_unified_queue(pg, connect, tmp_path) -> None:
    """博主监听同样走统一队列；默认监听两个平台、只回看 3 天。"""
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    created = client.post(
        "/api/tasks",
        json={
            "template": "social_watch",
            "params": {"trade_date": "2026-11-29", "platforms": ["taoguba"], "pages": 1},
        },
    )
    assert created.status_code == 202, created.text
    task = service.get(created.json()["task_id"])
    assert task["kind"] == "social_watch"
    assert task["name"] == "博主发言监听（2026-11-29）"
    assert task["params"]["platforms"] == ["taoguba"]
    assert task["params"]["lookback_days"] == 3
    assert task["params"]["notify"] is True


def test_walk_forward_can_be_created_via_unified_queue(pg, connect, tmp_path) -> None:
    """策略复验进统一队列；默认复验全部启用策略、4 折季度样本外。"""
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    created = client.post(
        "/api/tasks",
        json={"template": "walk_forward", "params": {"strategy_id": 12, "folds": 2}},
    )
    assert created.status_code == 202, created.text
    task = service.get(created.json()["task_id"])
    assert task["kind"] == "walk_forward"
    assert task["name"] == "策略 12 walk-forward 复验"
    assert task["params"] == {
        "strategy_id": 12,
        "all_active": False,
        "folds": 2,
        "train_months": 6,
        "test_months": 3,
        "rebalance": "monthly",
    }

    all_active = client.post("/api/tasks", json={"template": "walk_forward", "params": {}})
    assert all_active.status_code == 202, all_active.text
    task = service.get(all_active.json()["task_id"])
    assert task["name"] == "全部启用策略 walk-forward 复验"
    assert task["params"]["all_active"] is True
    assert task["params"]["strategy_id"] is None


def test_cost_replay_preserves_authenticated_owner(pg, connect, tmp_path):
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    app = create_app(repo=repository)

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = {"user_id": 47, "is_super": False}
        return await call_next(request)

    client = TestClient(app)
    body = {"strategy_id": 7, "cost_source_run_id": 3, "symbols": ["000001.SZ"]}
    response = client.post("/api/backtest/run", json=body)
    assert response.status_code == 202, response.text
    params = service.get(response.json()["task_id"])["params"]
    assert params["cost_source_run_id"] == 3
    assert params["owner"] == 47
    for path, payload in [
        ("/api/tasks", {"template": "strategy_backtest", "params": body}),
        ("/api/tasks/backtest", body),
    ]:
        response = client.post(path, json=payload)
        assert response.status_code == 202, response.text
        result = response.json()
        task = result["tasks"][0] if "tasks" in result else result
        assert service.get(task["task_id"])["params"]["owner"] == 47
    assert (
        client.post(
            "/api/tasks/backtest",
            json={
                "cost_source_run_id": 3,
                "all_strategies": True,
                "confirm": True,
                "symbols": ["000001.SZ"],
            },
        ).status_code
        == 422
    )
    assert client.post("/api/backtest/run", json={**body, "owner": 8}).status_code == 422


def test_legacy_submit_endpoints_use_unified_queue(pg, connect, tmp_path) -> None:
    service = TaskService(connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    backtest = client.post(
        "/api/backtest/run",
        json={"strategy_id": 7, "symbols": ["000001.SZ"]},
    )
    assert backtest.status_code == 202
    assert backtest.json()["status"] == "queued"
    backtest_task = service.get(backtest.json()["task_id"])
    assert backtest_task["kind"] == "strategy_backtest"
    assert backtest_task["params"]["symbols"] == ["000001.SZ"]

    pipeline = client.post(
        "/api/pipeline/runs",
        json={"trade_date": "2026-11-13", "mode": "manual"},
    )
    assert pipeline.status_code == 202
    assert pipeline.json()["status"] == "queued"
    pipeline_task = service.get(pipeline.json()["task_id"])
    assert pipeline_task["kind"] == "daily_pipeline"
    assert pipeline_task["params"]["trade_date"] == "2026-11-13"
    assert pipeline_task["params"]["fund_flow_backfill_days"] == 0

    backfill = client.post(
        "/api/pipeline/runs",
        json={
            "trade_date": "2026-11-13",
            "mode": "manual",
            "fund_flow_backfill_days": 30,
        },
    )
    assert backfill.status_code == 202
    backfill_task = service.get(backfill.json()["task_id"])
    assert backfill_task["params"]["fund_flow_backfill_days"] == 30
    invalid = client.post(
        "/api/pipeline/runs",
        json={"trade_date": "2026-11-13", "fund_flow_backfill_days": 31},
    )
    assert invalid.status_code == 422


def test_daily_pipeline_definition_preserves_backfill_for_scheduled_tasks(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    definition, _ = definitions.create(
        name="日终资金流回补",
        kind="daily_pipeline",
        params={"mode": "scheduled", "fund_flow_backfill_days": 30},
        schedule_type="daily",
        daily_time=time(18, 0),
    )

    task = definitions.run_now(definition["definition_id"], target_date=date(2026, 11, 13))

    assert task["params"]["trade_date"] == "2026-11-13"
    assert task["params"]["fund_flow_backfill_days"] == 30
    service.succeed(int(task["task_id"]))
    retry = service.create(
        name="重试日终资金流回补",
        kind="daily_pipeline",
        params=task["params"],
        parent_task_id=int(task["task_id"]),
    )
    assert retry["params"]["fund_flow_backfill_days"] == 30


def test_task_definition_requires_name_and_links_immediate_execution(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    with pytest.raises(ValueError, match="名称不能为空"):
        definitions.create(name="  ", kind="replay_ingest", params={}, schedule_type="now")

    definition, tasks = definitions.create(
        name="  我的单次复盘  ",
        kind="replay_ingest",
        params={"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]},
        schedule_type="now",
    )
    assert definition["name"] == "我的单次复盘"
    assert len(tasks) == 1
    assert tasks[0]["definition_id"] == definition["definition_id"]
    assert tasks[0]["occurrence_key"] == "initial"
    assert tasks[0]["params"]["start"] == tasks[0]["params"]["end"] == "2026-11-13"
    assert tasks[0]["params"]["backfill_days"] == 30
    listed = definitions.list()
    assert listed[0]["latest_task_id"] == tasks[0]["task_id"]


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(-1, "2026-11-12"), (0, "2026-11-13"), (1, "2026-11-16")],
)
def test_daily_definition_resolves_trading_date_offset(pg, connect, offset, expected) -> None:
    with pg.cursor() as cur:
        for day, is_open in (
            (date(2026, 11, 12), True),
            (date(2026, 11, 13), True),
            (date(2026, 11, 14), False),
            (date(2026, 11, 15), False),
            (date(2026, 11, 16), True),
        ):
            cur.execute(
                "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, %s)",
                (day, is_open),
            )
        # 历史已覆盖时不再重复回补，只有目标日缺失才从目标日开始。
        for covered in (date(2026, 11, 12), date(2026, 11, 13)):
            cur.execute(
                "INSERT INTO alt_data_coverage (trade_date, channel, row_count) "
                "VALUES (%s, 'limit_pool', 1)",
                (covered,),
            )
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    definition, _ = definitions.create(
        name="每日复盘",
        kind="replay_ingest",
        params={"channels": ["limit_pool"]},
        schedule_type="daily",
        daily_time=time(18, 0),
        trade_date_offset=offset,
    )
    planned = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)  # 上海 18:00
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_definition SET next_run_at = %s WHERE definition_id = %s",
            (planned, definition["definition_id"]),
        )
    tasks = definitions.materialize_due()
    assert len(tasks) == 1
    assert definition["params"]["backfill_days"] == 30
    assert tasks[0]["params"]["start"] == expected
    assert tasks[0]["params"]["end"] == expected
    assert tasks[0]["occurrence_key"] == "daily:2026-11-13"
    assert expected in tasks[0]["name"]


def test_closed_day_materializes_latest_trade_date_and_preserves_manual_schedule(
    pg,
    connect,
) -> None:
    with pg.cursor() as cur:
        for day, is_open in (
            (date(2026, 11, 12), True),
            (date(2026, 11, 13), True),
            (date(2026, 11, 14), False),
            (date(2026, 11, 15), False),
        ):
            cur.execute(
                "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, %s)",
                (day, is_open),
            )
        for covered in (date(2026, 11, 12), date(2026, 11, 13)):
            cur.execute(
                "INSERT INTO alt_data_coverage (trade_date, channel, row_count) "
                "VALUES (%s, 'limit_pool', 1)",
                (covered,),
            )
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    definition, _ = definitions.create(
        name="每日复盘",
        kind="replay_ingest",
        params={"channels": ["limit_pool"]},
        schedule_type="daily",
        daily_time=time(18, 0),
        trade_date_offset=0,
    )
    planned = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_definition SET next_run_at = %s WHERE definition_id = %s",
            (planned, definition["definition_id"]),
        )
    assert len(definitions.materialize_due()) == 1
    next_run_at = definitions.get(definition["definition_id"])["next_run_at"]

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_definition SET next_run_at = %s WHERE definition_id = %s",
            (planned, definition["definition_id"]),
        )
    definitions.materialize_due()
    assert len(service.list()) == 1

    manual = definitions.run_now(definition["definition_id"])
    assert manual["occurrence_key"].startswith("manual:")
    assert definitions.get(definition["definition_id"])["next_run_at"] == next_run_at
    assert len(service.list()) == 2

    closed = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_definition SET next_run_at = %s WHERE definition_id = %s",
            (closed, definition["definition_id"]),
        )
    closed_tasks = definitions.materialize_due()
    assert len(closed_tasks) == 1
    assert closed_tasks[0]["params"]["start"] == "2026-11-13"
    assert closed_tasks[0]["params"]["end"] == "2026-11-13"
    assert closed_tasks[0]["occurrence_key"] == "daily:2026-11-14"
    assert len(service.list()) == 3

    definitions.set_enabled(definition["definition_id"], False)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_definition SET next_run_at = %s WHERE definition_id = %s",
            (closed, definition["definition_id"]),
        )
    assert definitions.materialize_due() == []


def test_task_definition_api_supports_update_and_manual_target_date(
    pg,
    connect,
    tmp_path,
) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))
    run_at = datetime.now(UTC) + timedelta(hours=2)
    body = {
        "name": "  晚间复盘配置  ",
        "template": "replay_ingest",
        "params": {"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]},
        "schedule_type": "once",
        "run_at": run_at.isoformat(),
    }
    response = client.post("/api/task-definitions", json=body)
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["definition"]["name"] == "晚间复盘配置"
    assert payload["tasks"] == []
    definition_id = payload["definition"]["definition_id"]

    listed = client.get("/api/task-definitions")
    assert listed.status_code == 200
    assert listed.json()[0]["definition_id"] == definition_id

    manual = client.post(
        f"/api/task-definitions/{definition_id}/run",
        json={"target_date": "2026-11-12"},
    )
    assert manual.status_code == 202, manual.text
    assert manual.json()["params"]["start"] == "2026-10-13"
    assert manual.json()["params"]["end"] == "2026-11-12"
    original_task_id = manual.json()["task_id"]
    assert definitions.get(definition_id)["next_run_at"] == run_at

    new_run_at = datetime.now(UTC) + timedelta(hours=3)
    updated = client.patch(
        f"/api/task-definitions/{definition_id}",
        json={
            "name": "更新后的复盘配置",
            "params": {
                "start": "2026-11-16",
                "end": "2026-11-16",
                "channels": ["top_traders"],
            },
            "run_at": new_run_at.isoformat(),
            "auto_retry_limit": 4,
            "auto_retry_interval_seconds": 120,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "更新后的复盘配置"
    assert datetime.fromisoformat(updated.json()["next_run_at"]) == new_run_at
    original_snapshot = service.get(original_task_id)
    assert original_snapshot["params"]["start"] == "2026-10-13"
    assert original_snapshot["params"]["channels"] == ["limit_pool"]
    assert original_snapshot["auto_retry_limit"] == 0
    assert original_snapshot["auto_retry_interval_seconds"] == 300

    manual_default = client.post(f"/api/task-definitions/{definition_id}/run", json={})
    assert manual_default.status_code == 202, manual_default.text
    assert manual_default.json()["params"]["start"] == "2026-11-16"
    assert manual_default.json()["auto_retry_limit"] == 4
    assert definitions.get(definition_id)["next_run_at"] == new_run_at

    empty = client.post("/api/task-definitions", json={**body, "name": " "})
    assert empty.status_code == 422

    conflict = client.delete(f"/api/task-definitions/{definition_id}")
    assert conflict.status_code == 409
    for task in service.list():
        service.cancel(int(task["task_id"]))
    deleted = client.delete(f"/api/task-definitions/{definition_id}")
    assert deleted.status_code == 204, deleted.text
    assert client.get("/api/task-definitions").json() == []
    assert len(service.list()) == 2
    assert all(task["definition_id"] is None for task in service.list())
    assert client.delete(f"/api/task-definitions/{definition_id}").status_code == 404


def _dependency_pair(connect):
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    ingest, _ = definitions.create(
        name="全市场日线前置",
        kind="daily_ingest",
        params={"all_market": True, "confirm": True, "workers": 1},
        schedule_type="daily",
        daily_time=time(17, 0),
    )
    pipeline, _ = definitions.create(
        name="依赖日线的日终",
        kind="daily_pipeline",
        params={"mode": "scheduled", "force": True},
        schedule_type="daily",
        daily_time=time(18, 0),
        depends_on_definition_ids=[ingest["definition_id"]],
    )
    return service, definitions, ingest, pipeline


def test_dependency_gate_requires_covering_same_day_success(pg, connect) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    task_id = int(task["task_id"])
    assert task["depends_on_definition_ids"] == [ingest["definition_id"]]
    assert task["dependency_waiting"] is True
    assert "2026-11-13" in task["dependency_wait_reason"]
    assert service.logs(task_id) == []

    wrong_day = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 12))
    service.succeed(int(wrong_day["task_id"]))
    failed = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.fail(int(failed["task_id"]), "临时失败")
    running = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.start(int(running["task_id"]))
    cancelled = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.cancel(int(cancelled["task_id"]))

    assert service.claim_due("daily_pipeline") == []
    with pytest.raises(TaskConflict, match="前置依赖尚未成功"):
        service.start(task_id)
    assert service.get(task_id)["status"] == "queued"
    assert service.logs(task_id) == []

    succeeded = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.succeed(int(succeeded["task_id"]))
    claimed = service.claim_due("daily_pipeline")
    assert [int(item["task_id"]) for item in claimed] == [task_id]
    assert service.get(task_id)["dependency_waiting"] is False
    assert service.list(kind="daily_pipeline")[0]["task_id"] == task_id


def test_reusable_daily_ingest_requires_explicit_same_day_full_market_success(pg, connect) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    task_id = int(task["task_id"])

    def result(end="2026-11-13", failures=None):
        failures = failures or {}
        return {
            "written": 3,
            "ok": 2,
            "up_to_date": 1,
            "empty": 0,
            "failed": len(failures),
            "failures": failures,
            "window": {"start": end, "end": end},
        }

    wrong_day = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 12))
    service.succeed(int(wrong_day["task_id"]), result("2026-11-12"))
    failed = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.fail(int(failed["task_id"]), "临时失败")
    with_failures = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.succeed(int(with_failures["task_id"]), result(failures={"000001.SZ": "error"}))
    partial = service.create(
        name="局部股票",
        kind="daily_ingest",
        definition_id=ingest["definition_id"],
        params={"all_market": False, "symbols": ["000001.SZ"], "end": "2026-11-13"},
    )
    service.succeed(int(partial["task_id"]), result())
    unrelated, _ = definitions.create(
        name="非依赖全市场日线",
        kind="daily_ingest",
        params={"all_market": True, "confirm": True},
        schedule_type="daily",
        daily_time=time(17, 30),
    )
    other = definitions.run_now(unrelated["definition_id"], target_date=date(2026, 11, 13))
    service.succeed(int(other["task_id"]), result())

    assert service.find_reusable_daily_ingest(task_id, date(2026, 11, 13)) is None

    succeeded = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.succeed(int(succeeded["task_id"]), result())
    reused = service.find_reusable_daily_ingest(task_id, date(2026, 11, 13))

    assert reused is not None
    assert reused["task_id"] == succeeded["task_id"]
    assert reused["result"]["ok"] == 2


def test_partial_daily_ingest_reuses_only_audited_successful_work_items(pg, connect) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    task_id = int(task["task_id"])
    result = {
        "written": 3,
        "ok": 2,
        "up_to_date": 0,
        "empty": 0,
        "failures": {"BAD.SZ": "timeout"},
    }

    without_units = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.fail(int(without_units["task_id"]), "失败", result)
    assert service.find_partial_daily_ingest(task_id, date(2026, 11, 13)) is None

    failed = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    failed_id = int(failed["task_id"])
    service.record_work_item(failed_id, "symbol:600001.SH", "daily", "succeeded", row_count=3)
    service.record_work_item(failed_id, "symbol:BAD.SZ", "daily", "failed", error="timeout")
    service.fail(failed_id, "部分失败", result)

    reused = service.find_partial_daily_ingest(task_id, date(2026, 11, 13))
    assert reused is not None
    assert reused["task_id"] == failed_id
    assert reused["root_task_id"] == failed_id
    assert reused["result"]["failures"] == {"BAD.SZ": "timeout"}

    assert service.copy_successful_work_items(task_id, failed_id) == 1
    copied = service.work_items(task_id)
    assert [(item["unit_key"], item["status"], item["source_task_id"]) for item in copied] == [
        ("symbol:600001.SH", "skipped", failed_id)
    ]


def test_dependency_validation_allows_all_templates_and_rejects_invalid_graph(pg, connect) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    non_full, _ = definitions.create(
        name="指定股票日线",
        kind="daily_ingest",
        params={"all_market": False, "symbols": ["000001.SZ"]},
        schedule_type="daily",
        daily_time=time(17, 0),
    )
    replay, _ = definitions.create(
        name="复盘也可依赖",
        kind="replay_ingest",
        params={"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]},
        schedule_type="once",
        run_at=datetime.now(UTC) + timedelta(hours=1),
        depends_on_definition_ids=[non_full["definition_id"]],
    )
    assert replay["depends_on_definition_ids"] == [non_full["definition_id"]]
    changed = definitions.update(
        ingest["definition_id"], params={"all_market": False, "symbols": ["000001.SZ"]}
    )
    assert changed["params"]["all_market"] is False

    with pytest.raises(ValueError, match="不存在"):
        definitions.create(
            name="不存在的前置",
            kind="daily_pipeline",
            params={"trade_date": "2026-11-13"},
            schedule_type="now",
            depends_on_definition_ids=[999999],
        )
    with pytest.raises(ValueError, match="不能依赖自身"):
        definitions.update(
            pipeline["definition_id"], depends_on_definition_ids=[pipeline["definition_id"]]
        )
    deduplicated = definitions.update(
        pipeline["definition_id"],
        depends_on_definition_ids=[ingest["definition_id"], ingest["definition_id"]],
    )
    assert deduplicated["depends_on_definition_ids"] == [ingest["definition_id"]]
    with pytest.raises(ValueError, match="不能形成循环"):
        definitions.update(
            ingest["definition_id"], depends_on_definition_ids=[pipeline["definition_id"]]
        )
    with pytest.raises(TaskConflict, match="仍被其他配置"):
        definitions.delete(ingest["definition_id"])

    definitions.set_enabled(ingest["definition_id"], False)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    succeeded = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.succeed(int(succeeded["task_id"]))
    assert service.claim_due("daily_pipeline")[0]["task_id"] == task["task_id"]


def test_dependency_run_snapshot_survives_definition_changes_and_clear(pg, connect) -> None:
    service, definitions, first, pipeline = _dependency_pair(connect)
    second, _ = definitions.create(
        name="另一全市场日线",
        kind="daily_ingest",
        params={"all_market": True, "confirm": True},
        schedule_type="daily",
        daily_time=time(17, 30),
    )
    original = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    definitions.update(
        pipeline["definition_id"], depends_on_definition_ids=[second["definition_id"]]
    )
    changed = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    assert original["depends_on_definition_ids"] == [first["definition_id"]]
    assert service.get(int(original["task_id"]))["depends_on_definition_ids"] == [
        first["definition_id"]
    ]
    assert changed["depends_on_definition_ids"] == [second["definition_id"]]

    updated = definitions.update(pipeline["definition_id"], depends_on_definition_ids=[])
    assert updated["depends_on_definition_ids"] == []
    cleared = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    assert cleared["depends_on_definition_ids"] == []
    with pytest.raises(TaskConflict, match="活动任务依赖"):
        definitions.delete(first["definition_id"])
    service.cancel(int(original["task_id"]))
    definitions.delete(first["definition_id"])
    assert service.get(int(original["task_id"]))["depends_on_definition_ids"] == [
        first["definition_id"]
    ]


def test_multi_dependency_and_range_gate_aggregates_unmet_reasons(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    future = datetime.now(UTC) + timedelta(hours=1)
    first, _ = definitions.create(
        name="前置 A",
        kind="daily_ingest",
        params={"all_market": True, "confirm": True},
        schedule_type="once",
        run_at=future,
    )
    second, _ = definitions.create(
        name="前置 B",
        kind="replay_ingest",
        params={"start": "2026-11-13", "end": "2026-11-14", "channels": ["limit_pool"]},
        schedule_type="once",
        run_at=future,
    )
    downstream, _ = definitions.create(
        name="双前置回测",
        kind="strategy_backtest",
        params={"strategy_id": 7, "start": "2026-11-13", "end": "2026-11-14"},
        schedule_type="once",
        run_at=future,
        depends_on_definition_ids=[
            second["definition_id"],
            first["definition_id"],
            second["definition_id"],
        ],
    )
    expected_ids = sorted([first["definition_id"], second["definition_id"]])
    assert downstream["depends_on_definition_ids"] == expected_ids
    task = definitions.run_now(downstream["definition_id"])
    task_id = int(task["task_id"])
    assert task["depends_on_definition_ids"] == expected_ids
    assert task["dependency_waiting"] is True
    assert "前置 A" in task["dependency_wait_reason"]
    assert "前置 B" in task["dependency_wait_reason"]
    assert "2026-11-13 至 2026-11-14" in task["dependency_wait_reason"]

    first_success = service.create(
        name="A 覆盖成功",
        kind="daily_ingest",
        definition_id=first["definition_id"],
        params={"start": "2026-11-12", "end": "2026-11-14"},
    )
    service.succeed(int(first_success["task_id"]))
    partial = service.create(
        name="B 仅覆盖一天",
        kind="replay_ingest",
        definition_id=second["definition_id"],
        params={"start": "2026-11-13", "end": "2026-11-13"},
    )
    service.succeed(int(partial["task_id"]))
    waiting = service.get(task_id)
    assert service.claim_due("strategy_backtest") == []
    assert "前置 A" not in waiting["dependency_wait_reason"]
    assert "前置 B" in waiting["dependency_wait_reason"]

    full = service.create(
        name="B 完整覆盖",
        kind="replay_ingest",
        definition_id=second["definition_id"],
        params={"start": "2026-11-12", "end": "2026-11-15"},
    )
    service.succeed(int(full["task_id"]))
    claimed = service.claim_due("strategy_backtest")
    assert [int(item["task_id"]) for item in claimed] == [task_id]
    assert claimed[0]["depends_on_definition_ids"] == expected_ids


def test_dependency_without_dates_uses_shanghai_run_at_date(pg, connect) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    dependency, _ = definitions.create(
        name="无日期前置",
        kind="strategy_backtest",
        params={},
        schedule_type="once",
        run_at=datetime.now(UTC) + timedelta(hours=1),
    )
    run_at = datetime(2026, 11, 13, 16, 30, tzinfo=UTC)  # 上海 2026-11-14 00:30
    task = service.create(
        name="无日期任务",
        kind="strategy_backtest",
        params={},
        run_at=run_at,
        depends_on_definition_ids=[dependency["definition_id"]],
    )
    wrong_day = service.create(
        name="上海前一日",
        kind="strategy_backtest",
        params={},
        definition_id=dependency["definition_id"],
        run_at=datetime(2026, 11, 13, 15, 59, tzinfo=UTC),
    )
    service.succeed(int(wrong_day["task_id"]))
    assert service.claim_due("strategy_backtest") == []
    assert "2026-11-14" in service.get(int(task["task_id"]))["dependency_wait_reason"]

    matching = service.create(
        name="上海同一日",
        kind="strategy_backtest",
        params={},
        definition_id=dependency["definition_id"],
        run_at=run_at,
    )
    service.succeed(int(matching["task_id"]))
    assert [int(item["task_id"]) for item in service.claim_due("strategy_backtest")] == [
        task["task_id"]
    ]


def test_definition_and_backtest_api_use_dependency_arrays(pg, connect, tmp_path) -> None:
    service = TaskService(connect_fn=connect)
    definitions = TaskDefinitionService(service, connect_fn=connect)
    future = datetime.now(UTC) + timedelta(hours=2)
    dependency, _ = definitions.create(
        name="API 前置",
        kind="strategy_backtest",
        params={},
        schedule_type="once",
        run_at=future,
    )
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))
    response = client.post(
        "/api/task-definitions",
        json={
            "name": "数组依赖复盘",
            "template": "replay_ingest",
            "params": {"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]},
            "schedule_type": "once",
            "run_at": future.isoformat(),
            "depends_on_definition_ids": [dependency["definition_id"]],
        },
    )
    assert response.status_code == 202, response.text
    definition_id = response.json()["definition"]["definition_id"]
    assert response.json()["definition"]["depends_on_definition_ids"] == [
        dependency["definition_id"]
    ]
    cleared = client.patch(
        f"/api/task-definitions/{definition_id}", json={"depends_on_definition_ids": []}
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["depends_on_definition_ids"] == []

    backtest = client.post(
        "/api/task-definitions/backtest",
        json={
            "name": "数组依赖回测",
            "strategy_id": 7,
            "symbols": ["000001.SZ"],
            "start": "2026-11-13",
            "end": "2026-11-14",
            "schedule_type": "once",
            "run_at": future.isoformat(),
            "depends_on_definition_ids": [dependency["definition_id"]],
        },
    )
    assert backtest.status_code == 202, backtest.text
    assert backtest.json()["definitions"][0]["depends_on_definition_ids"] == [
        dependency["definition_id"]
    ]


def test_dependency_released_by_automatic_retry_success(pg, connect) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    original = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.fail(int(original["task_id"]), "等待自动重试")
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_run SET next_retry_at = now() - interval '1 second' WHERE task_id = %s",
            (original["task_id"],),
        )
    retries = service.materialize_due_retries()
    assert len(retries) == 1
    retry = retries[0]
    assert retry["definition_id"] == ingest["definition_id"]
    assert retry["params"]["start"] == retry["params"]["end"] == "2026-11-13"
    assert service.claim_due("daily_pipeline") == []
    service.succeed(int(retry["task_id"]))
    assert service.claim_due("daily_pipeline")[0]["task_id"] == task["task_id"]


def test_automatic_retry_copies_parent_dependency_snapshot(pg, connect) -> None:
    service, definitions, ingest, _ = _dependency_pair(connect)
    definition, tasks = definitions.create(
        name="带前置的自动重试复盘",
        kind="replay_ingest",
        params={"start": "2026-11-13", "end": "2026-11-13", "channels": ["limit_pool"]},
        schedule_type="now",
        auto_retry_limit=1,
        auto_retry_interval_seconds=0,
        depends_on_definition_ids=[ingest["definition_id"]],
    )
    original_id = int(tasks[0]["task_id"])
    assert tasks[0]["depends_on_definition_ids"] == [ingest["definition_id"]]
    service.fail(original_id, "等待自动重试")
    definitions.update(definition["definition_id"], depends_on_definition_ids=[])
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE task_run SET next_retry_at = now() - interval '1 second' WHERE task_id = %s",
            (original_id,),
        )
    retries = service.materialize_due_retries()
    assert len(retries) == 1
    assert retries[0]["depends_on_definition_ids"] == [ingest["definition_id"]]
    assert retries[0]["dependency_waiting"] is True


def test_manual_retry_preserves_definition_and_dependency_snapshot(pg, connect, tmp_path) -> None:
    service, definitions, ingest, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    original = definitions.run_now(ingest["definition_id"], target_date=date(2026, 11, 13))
    service.fail(int(original["task_id"]), "人工重试")
    repository = SimpleNamespace(task_service=service, _connect=connect, data_dir=tmp_path)
    client = TestClient(create_app(repo=repository))

    response = client.post(f"/api/tasks/{original['task_id']}/retry")
    assert response.status_code == 202, response.text
    retry = response.json()
    assert retry["definition_id"] == ingest["definition_id"]
    assert retry["parent_task_id"] == original["task_id"]
    assert retry["params"]["start"] == "2026-11-13"
    service.succeed(retry["task_id"])
    assert service.start(int(task["task_id"]))["status"] == "running"

    service.fail(int(task["task_id"]), "日终人工重试")
    pipeline_retry = client.post(f"/api/tasks/{task['task_id']}/retry")
    assert pipeline_retry.status_code == 202, pipeline_retry.text
    assert pipeline_retry.json()["depends_on_definition_ids"] == [ingest["definition_id"]]
    assert pipeline_retry.json()["dependency_waiting"] is False


def test_dependency_wait_survives_restart_and_remains_cancellable(pg, connect) -> None:
    service, definitions, _, pipeline = _dependency_pair(connect)
    task = definitions.run_now(pipeline["definition_id"], target_date=date(2026, 11, 13))
    task_id = int(task["task_id"])
    assert service.recover_interrupted() == {"requeued": 0, "cancelled": 0}
    assert service.get(task_id)["dependency_waiting"] is True
    assert service.claim_due("daily_pipeline") == []
    service.cancel(task_id)
    assert service.get(task_id)["status"] == "cancelled"


def test_factor_api_supports_crud_and_marks_manual_and_system_sources(
    pg,
    connect,
    tmp_path,
) -> None:
    conn = connect()
    try:
        register_factor(
            conn,
            FactorSpec(
                name="momentum_20",
                category="tech",
                func_name="quant.factor.factors.momentum.momentum_20",
                display_name="20日动量",
                description=(
                    "定义：20 日动量。计算：20 日收益。数据：前复权收盘价。判断意义：识别趋势。"
                ),
                params={"window": 20},
            ),
        )
    finally:
        conn.close()
    client = TestClient(create_app(repo=PgRepository(data_dir=tmp_path, connect_fn=connect)))
    body = {
        "name": "manual_momentum_60",
        "display_name": "  60日动量  ",
        "description": (
            "  定义：60 日动量。计算：60 日收益。数据：前复权收盘价。判断意义：识别趋势。  "
        ),
        "category": "tech",
        "func_name": "quant.factor.factors.momentum.momentum_20",
        "params": {"window": 60},
        "preprocess": ["zscore"],
    }
    created = client.post("/api/factors", json=body)
    assert created.status_code == 201, created.text
    factor = created.json()
    assert factor["source_type"] == "manual"
    assert factor["version"] == 1
    assert factor["display_name"] == "60日动量"
    assert factor["description"] == body["description"].strip()
    factor_id = factor["factor_id"]

    rows = client.get("/api/factors").json()
    sources = {row["name"]: row["source_type"] for row in rows}
    assert sources == {"manual_momentum_60": "manual", "momentum_20": "system"}
    assert all(row["display_name"] and row["description"] for row in rows)

    updated = client.patch(
        f"/api/factors/{factor_id}",
        json={"params": {"window": 90}, "status": "review"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    assert updated.json()["source_type"] == "manual"
    metadata_only = client.patch(f"/api/factors/{factor_id}", json={"category": "alt"})
    assert metadata_only.json()["version"] == 2
    display_only = client.patch(
        f"/api/factors/{factor_id}",
        json={"display_name": "  90日动量  ", "description": "  更新后的完整因子说明。  "},
    )
    assert display_only.status_code == 200, display_only.text
    assert display_only.json()["version"] == 2
    assert display_only.json()["display_name"] == "90日动量"
    assert display_only.json()["description"] == "更新后的完整因子说明。"

    diagnostic = client.get(f"/api/factors/{factor_id}/ic")
    assert diagnostic.status_code == 200, diagnostic.text
    assert diagnostic.json()["factor"]["display_name"] == "90日动量"
    assert diagnostic.json()["factor"]["description"] == "更新后的完整因子说明。"

    for field in ("display_name", "description"):
        missing = {key: value for key, value in body.items() if key != field}
        assert client.post("/api/factors", json=missing).status_code == 422
        assert client.post("/api/factors", json={**body, field: "  \n "}).status_code == 422
        assert client.patch(f"/api/factors/{factor_id}", json={field: " \t "}).status_code == 422

    invalid = client.post("/api/factors", json={**body, "name": "bad", "func_name": "os.system"})
    assert invalid.status_code == 422
    duplicate = client.post("/api/factors", json=body)
    assert duplicate.status_code == 409

    deleted = client.delete(f"/api/factors/{factor_id}")
    assert deleted.status_code == 204, deleted.text
    assert client.get(f"/api/factors/{factor_id}/ic").status_code == 404
    assert client.delete(f"/api/factors/{factor_id}").status_code == 404


def test_ingest_requires_explicit_all_market_confirmation() -> None:
    with pytest.raises(ValueError, match="二次确认"):
        normalize_ingest_params({"all_market": True})
    with pytest.raises(ValueError, match="格式错误"):
        normalize_ingest_params({"symbols": ["not-a-symbol"]})
    normalized = normalize_ingest_params({"symbols": "000001.SZ,600000.SH"})
    assert normalized["start"] == "2007-01-01"
    assert normalized["symbols"] == ["000001.SZ", "600000.SH"]


class _PipelineBackend:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        def step(_: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {}

        return step


def test_pipeline_stops_before_next_step_when_cancelled(tmp_path) -> None:
    backend = _PipelineBackend()
    pipeline = DailyPipeline(
        backend,
        PipelineSettings(),
        run_store=InMemoryRunStore(),
    )
    cancelled = False

    def on_step(current: int, total: int, step: Any) -> None:
        nonlocal cancelled
        assert total == len(STEP_NAMES)
        assert current == 1
        cancelled = True

    result = pipeline.run(
        date(2026, 11, 14),
        should_cancel=lambda: cancelled,
        on_step=on_step,
    )
    assert result.status == "cancelled"
    assert backend.calls == ["ingest"]
    assert [step.status for step in result.steps[1:]] == ["skipped"] * (len(STEP_NAMES) - 1)


class _EmptyStrategy:
    def __init__(self) -> None:
        self.config = SimpleNamespace(name="cancel", config_hash="hash")
        self.trade_dates: list[date] = []

    def set_return_panel(self, panel: pd.DataFrame) -> None:
        pass


def test_backtest_checks_cancellation_at_trading_day_boundary() -> None:
    days = pd.bdate_range("2024-01-02", periods=2)
    bars = pd.DataFrame(
        {
            "trade_date": days,
            "symbol": ["000001.SZ"] * 2,
            "open": [10.0, 10.1],
            "close": [10.0, 10.1],
            "volume": [1000, 1000],
        }
    )
    benchmark = pd.Series(3000.0, index=days)
    settings = StrategyRunSettings(start=days[0].date(), end=days[-1].date())
    with pytest.raises(BacktestCancelled, match="交易边界"):
        run_strategy_backtest(
            _EmptyStrategy(),
            bars,
            benchmark,
            settings,
            should_cancel=lambda: True,
        )
