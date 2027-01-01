"""票 109：ai_research_trial 任务接入、worker 取消/超时/僵尸回收与产物落库。"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.backtest.strategy_runner import BacktestCancelled
from quant.core.config import get_settings
from quant.research_ai.orchestrator import create_campaign
from quant.research_ai.worker import (
    enqueue_research_trials,
    execute_research_trial,
    reap_stale_tasks,
)
from quant.tasks.service import TaskService

SCHEMA = "research_worker_test"
TABLES = (
    "strategy_config",
    "task_definition",
    "task_run",
    "task_run_dependency",
    "task_work_item",
    "task_log",
    "research_campaign",
    "research_generation",
    "research_trial",
    "research_snapshot",
    "research_metric",
    "research_artifact",
)
PROTOCOL = {
    "research_window": ["2024-01-02", "2024-06-28"],
    "select_window": ["2024-07-01", "2024-09-30"],
    "fee_multiplier_stress": [1.0],
    "min_coverage": 0.8,
    "max_correlation": 0.9,
    "seed": 42,
}
CONFIG = {
    "name": "研究基线",
    "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}],
}
GOOD_RESULT = {
    "metrics": {"sharpe_ratio": 1.2, "annualized_return": 0.15, "max_drawdown": 0.1},
    "nav": [
        {"date": "2024-01-02", "value": 1.0},
        {"date": "2024-02-01", "value": 1.02},
    ],
    "daily_returns": [
        {"date": f"2024-03-{day:02d}", "value": 0.001 + day / 100000} for day in range(1, 41)
    ],
    "n_samples": 40,
    "window_name": "research",
}


def _connect_factory(url: str):
    def factory() -> psycopg.Connection:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
        return conn

    return factory


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    conn: psycopg.Connection | None = None
    try:
        admin = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with admin.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑迁移脚本")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
        conn = _connect_factory(get_settings().database_url)()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def env(pg: psycopg.Connection, tmp_path: Path) -> dict[str, Any]:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES ('线上基线', 1, %s, %s, 'active', NULL) RETURNING strategy_id",
            (Jsonb(CONFIG), Jsonb({"config_hash": "hash-v1"})),
        )
        strategy_id = int(cur.fetchone()[0])
    campaign_id = create_campaign(
        pg,
        name="worker 测试项目",
        goal="验证任务接入",
        protocol=PROTOCOL,
        created_by="tester",
        budget={"trials": 20},
        base_strategy_id=strategy_id,
        base_version=1,
        base_config_hash="hash-v1",
        status="running",
    )
    with pg.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (%s, %s, 1, 'hash-v1', %s, %s, '2026-12-01', 'fp', 'rule',
                    %s, 'proto', 'content', 'tester')
            RETURNING snapshot_id
            """,
            (campaign_id, strategy_id, Jsonb(CONFIG), Jsonb({"momentum_20": 1}), Jsonb(PROTOCOL)),
        )
        snapshot_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO research_generation (campaign_id, generation_no) VALUES (%s, 1) "
            "RETURNING generation_id",
            (campaign_id,),
        )
        generation_id = int(cur.fetchone()[0])
    trial_ids: list[int] = []
    for index in range(2):
        with pg.cursor() as cur:
            cur.execute(
                """
                INSERT INTO research_trial
                  (campaign_id, generation_id, snapshot_id, action_type, spec_hash,
                   resolved_config, resolved_config_hash, config_schema_version, status)
                VALUES (%s, %s, %s, 'patch_config', %s, %s, %s, 1, 'received')
                RETURNING trial_id
                """,
                (campaign_id, generation_id, snapshot_id, f"spec-{index}", Jsonb(CONFIG), "cfg"),
            )
            trial_ids.append(int(cur.fetchone()[0]))
    connect_fn = _connect_factory(get_settings().database_url)
    return {
        "conn": pg,
        "connect_fn": connect_fn,
        "task_service": TaskService(connect_fn=connect_fn),
        "campaign_id": campaign_id,
        "generation_id": generation_id,
        "trial_ids": trial_ids,
        "data_dir": tmp_path,
        "strategy_id": strategy_id,
    }


def _enqueue(env: dict[str, Any], trial_ids: list[int]) -> int:
    task_id = enqueue_research_trials(
        env["task_service"],
        env["conn"],
        campaign_id=env["campaign_id"],
        generation_id=env["generation_id"],
        trial_ids=trial_ids,
    )
    env["task_service"].start(task_id)
    return task_id


def _statuses(env: dict[str, Any], task_id: int) -> tuple[str, list[str], list[str]]:
    task = env["task_service"].get(task_id)
    items = env["task_service"].work_items(task_id)
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT status FROM research_trial WHERE trial_id = ANY(%s) ORDER BY trial_id",
            (env["trial_ids"],),
        )
        trials = [str(row[0]) for row in cur.fetchall()]
    return str(task["status"]), [str(item["status"]) for item in items], trials


def test_one_task_per_generation_and_work_items(env: dict[str, Any]) -> None:
    first = _enqueue(env, [env["trial_ids"][0]])
    second = enqueue_research_trials(
        env["task_service"],
        env["conn"],
        campaign_id=env["campaign_id"],
        generation_id=env["generation_id"],
        trial_ids=[env["trial_ids"][1]],
    )
    assert first == second
    items = env["task_service"].work_items(first)
    assert len(items) == 2
    assert {item["unit_key"] for item in items} == {
        f"trial:{env['trial_ids'][0]}",
        f"trial:{env['trial_ids'][1]}",
    }
    with env["conn"].cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {SCHEMA}.task_run")
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM strategy_config")
        assert cur.fetchone()[0] == 1


def test_worker_runs_batch_and_writes_artifacts(env: dict[str, Any]) -> None:
    task_id = _enqueue(env, env["trial_ids"])

    def runner(config, start, end, *, should_cancel, on_progress, rebalance):
        assert should_cancel is not None
        on_progress(1, 1, "fake")
        return GOOD_RESULT

    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params={"campaign_id": env["campaign_id"], "generation_id": env["generation_id"]},
        runner=runner,
    )
    task_status, work_status, trial_status = _statuses(env, task_id)
    assert task_status == "succeeded"
    assert work_status == ["succeeded", "succeeded"]
    assert trial_status == ["scored", "scored"]
    with env["conn"].cursor() as cur:
        cur.execute("SELECT count(*) FROM research_artifact")
        assert cur.fetchone()[0] == 2
        cur.execute("SELECT count(*) FROM research_metric")
        assert cur.fetchone()[0] == 2
        cur.execute("SELECT count(*) FROM strategy_config")
        assert cur.fetchone()[0] == 1
    for trial_id in env["trial_ids"]:
        result_path = env["data_dir"] / "research" / "trials" / f"trial_{trial_id}" / "result.json"
        assert result_path.exists()


def test_cancel_stops_batch(env: dict[str, Any]) -> None:
    task_id = _enqueue(env, env["trial_ids"])

    def runner(config, start, end, *, should_cancel, on_progress, rebalance):
        env["task_service"].cancel(task_id)
        if should_cancel():
            raise BacktestCancelled("用户取消")
        return GOOD_RESULT

    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params={"campaign_id": env["campaign_id"], "generation_id": env["generation_id"]},
        runner=runner,
    )
    task_status, work_status, trial_status = _statuses(env, task_id)
    assert task_status == "cancelled"
    assert work_status == ["cancelled", "cancelled"]
    assert trial_status == ["cancelled", "cancelled"]
    with env["conn"].cursor() as cur:
        cur.execute("SELECT count(*) FROM research_artifact")
        assert cur.fetchone()[0] == 0


def test_timeout_fails_without_running(env: dict[str, Any]) -> None:
    task_id = _enqueue(env, env["trial_ids"])

    def runner(config, start, end, *, should_cancel, on_progress, rebalance):
        time.sleep(1.05)
        if should_cancel():
            raise BacktestCancelled("回测超时")
        return GOOD_RESULT

    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params={"campaign_id": env["campaign_id"], "generation_id": env["generation_id"]},
        timeout_seconds=1,
        runner=runner,
    )
    task_status, work_status, trial_status = _statuses(env, task_id)
    assert task_status == "failed"
    assert "TIMEOUT" in (env["task_service"].get(task_id)["error"] or "")
    assert work_status == ["failed", "failed"]
    assert trial_status == ["failed", "failed"]
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT error_code FROM research_trial WHERE trial_id = %s",
            (env["trial_ids"][0],),
        )
        assert cur.fetchone()[0] == "TIMEOUT"
        cur.execute("SELECT count(*) FROM research_artifact")
        assert cur.fetchone()[0] == 0


def test_pruned_trial_does_not_cancel_batch(env):
    from quant.research_ai.autotune import SearchPruned

    task_id = _enqueue(env, env["trial_ids"])
    attempts = iter([True, False])

    def runner(*args, **kwargs):
        if next(attempts):
            raise SearchPruned("第 60 个交易日剪枝")
        return GOOD_RESULT

    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        runner=runner,
        params={"campaign_id": env["campaign_id"], "generation_id": env["generation_id"]},
    )
    assert env["task_service"].get(task_id)["status"] == "succeeded"
    _, work, trials = _statuses(env, task_id)
    assert work == ["skipped", "succeeded"]
    assert trials == ["cancelled", "scored"]


def test_partial_failure_still_processes_other_candidates(env: dict[str, Any]) -> None:
    task_id = _enqueue(env, env["trial_ids"])
    calls = {"n": 0}

    def runner(config, start, end, *, should_cancel, on_progress, rebalance):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("区间内无 bar 数据")
        return GOOD_RESULT

    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params={"campaign_id": env["campaign_id"], "generation_id": env["generation_id"]},
        runner=runner,
    )
    task = env["task_service"].get(task_id)
    assert task["status"] == "failed"
    assert "DATA_INSUFFICIENT" in (task["error"] or "")
    _, work_status, trial_status = _statuses(env, task_id)
    assert work_status == ["failed", "succeeded"]
    assert trial_status == ["failed", "scored"]


def test_reap_stale_marks_abandoned_and_worker_lost(env: dict[str, Any]) -> None:
    task_id = _enqueue(env, env["trial_ids"])
    with env["conn"].cursor() as cur:
        cur.execute(
            "UPDATE research_trial SET status = 'running' WHERE trial_id = ANY(%s)",
            (env["trial_ids"],),
        )
        cur.execute("UPDATE task_work_item SET status = 'running' WHERE task_id = %s", (task_id,))
        cur.execute(
            "UPDATE task_run SET updated_at = %s WHERE task_id = %s",
            (datetime.now(UTC) - timedelta(hours=2), task_id),
        )
    result = reap_stale_tasks(connect_fn=env["connect_fn"], lease_seconds=60)
    assert result["abandoned_task_ids"] == [task_id]
    assert result["failed_trials"] == 2
    task = env["task_service"].get(task_id)
    assert task["status"] == "abandoned"
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT status, error_code FROM research_trial "
            "WHERE trial_id = ANY(%s) ORDER BY trial_id",
            (env["trial_ids"],),
        )
        rows = cur.fetchall()
        assert [row[0] for row in rows] == ["failed", "failed"]
        assert [row[1] for row in rows] == ["WORKER_LOST", "WORKER_LOST"]
        cur.execute(
            "SELECT status FROM task_work_item WHERE task_id = %s ORDER BY work_item_id", (task_id,)
        )
        assert [row[0] for row in cur.fetchall()] == ["failed", "failed"]
        cur.execute("SELECT count(*) FROM research_artifact")
        assert cur.fetchone()[0] == 0


def test_enqueue_rejects_foreign_trial(env: dict[str, Any]) -> None:
    with env["conn"].cursor() as cur:
        cur.execute(
            "INSERT INTO research_generation (campaign_id, generation_no) VALUES (%s, 2) "
            "RETURNING generation_id",
            (env["campaign_id"],),
        )
        other_generation = int(cur.fetchone()[0])
    with pytest.raises(ValueError):
        enqueue_research_trials(
            env["task_service"],
            env["conn"],
            campaign_id=env["campaign_id"],
            generation_id=other_generation,
            trial_ids=[env["trial_ids"][0]],
        )
