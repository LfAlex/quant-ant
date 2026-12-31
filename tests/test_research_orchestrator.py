"""票 107：编排器幂等、预算分级、状态机与代级收敛。"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.research_ai.orchestrator import (
    OrchestratorError,
    TrialSubmission,
    close_generation,
    create_campaign,
    diagnostics,
    open_generation,
    submit_control,
    submit_trial,
    transition_campaign,
    transition_trial,
)

SCHEMA = "research_orchestrator_test"
TABLES = (
    "strategy_config",
    "research_campaign",
    "research_generation",
    "research_action",
    "research_trial",
    "research_snapshot",
    "research_hypothesis",
    "research_metric",
)
CONFIG = {
    "name": "基线策略",
    "factors": [{"name": "mom_20", "weight": 1.0, "pre": []}],
}
PROTOCOL = {"research_window": ["2024-01-02", "2024-06-28"], "seed": 42}

MappingLike = dict[str, Any]


def _connect_with_search_path(url: str):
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
        conn = _connect_with_search_path(get_settings().database_url)()
        yield conn
    finally:
        with contextlib.suppress(Exception), admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        admin.close()
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


@pytest.fixture
def seeded(pg: psycopg.Connection) -> dict[str, Any]:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES (%s, 1, %s, %s, 'active', NULL) RETURNING strategy_id",
            ("基线策略", Jsonb(CONFIG), Jsonb({"config_hash": "hash-v1"})),
        )
        strategy_id = int(cur.fetchone()[0])
    campaign_id = create_campaign(
        pg,
        name="测试项目",
        goal="验证编排",
        protocol=PROTOCOL,
        created_by="tester",
        budget={"trials": 10},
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
            (
                campaign_id,
                strategy_id,
                Jsonb(CONFIG),
                Jsonb({"mom_20": 1}),
                Jsonb(PROTOCOL),
            ),
        )
        snapshot_id = int(cur.fetchone()[0])
    generation_id = open_generation(pg, campaign_id)
    return {
        "conn": pg,
        "campaign_id": campaign_id,
        "generation_id": generation_id,
        "snapshot_id": snapshot_id,
        "strategy_id": strategy_id,
    }


def _submission(
    seeded: MappingLike,
    *,
    key: str,
    spec: str,
    action: str = "patch_config",
    resolved: dict[str, Any] | None = None,
    defaulted_fields: tuple[str, ...] = (),
    reserve: dict[str, float] | None = None,
) -> TrialSubmission:
    return TrialSubmission(
        campaign_id=int(seeded["campaign_id"]),
        generation_id=int(seeded["generation_id"]),
        idempotency_key=key,
        action_type=action,
        spec_hash=spec,
        snapshot_id=int(seeded["snapshot_id"]),
        resolved_config=resolved or CONFIG,
        resolved_config_hash=f"hash-{spec}",
        defaulted_fields=defaulted_fields,
        reserve=reserve,
    )


def _counts(conn: psycopg.Connection) -> tuple[int, int]:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM research_trial")
        trials = int(cur.fetchone()[0])
        cur.execute("SELECT count(*) FROM research_action")
        actions = int(cur.fetchone()[0])
    return trials, actions


def _usage(conn: psycopg.Connection, campaign_id: int) -> dict[str, float]:
    with conn.cursor() as cur:
        cur.execute("SELECT usage FROM research_campaign WHERE campaign_id = %s", (campaign_id,))
        return dict(cur.fetchone()[0])


def _set_usage(conn: psycopg.Connection, campaign_id: int, usage: dict[str, float]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_campaign SET usage = %s WHERE campaign_id = %s",
            (Jsonb(usage), campaign_id),
        )


def test_repeated_submission_is_idempotent(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    submission = _submission(seeded, key="idem-1", spec="spec-1")
    first = submit_trial(conn, submission)
    second = submit_trial(conn, submission)
    assert first.status == "created" and first.trial_id is not None
    assert second.status == "idempotent"
    assert second.trial_id == first.trial_id
    assert _counts(conn) == (1, 1)
    assert _usage(conn, int(seeded["campaign_id"]))["trials"] == 1


def test_new_key_same_spec_returns_original_trial(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    first = submit_trial(conn, _submission(seeded, key="idem-2a", spec="spec-2"))
    duplicate = submit_trial(conn, _submission(seeded, key="idem-2b", spec="spec-2"))
    assert duplicate.status == "duplicate"
    assert duplicate.trial_id == first.trial_id
    assert _counts(conn) == (1, 2)
    assert _usage(conn, int(seeded["campaign_id"]))["trials"] == 1


def test_master_switch_rejects_without_writes(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    with pytest.raises(OrchestratorError) as excinfo:
        submit_trial(conn, _submission(seeded, key="off-1", spec="off-1"), enabled=False)
    assert excinfo.value.code == "RESEARCH_DISABLED"
    assert _counts(conn) == (0, 0)


def test_concurrent_submissions_do_not_overrun_budget(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_campaign SET budget = %s WHERE campaign_id = %s",
            (Jsonb({"trials": 2}), int(seeded["campaign_id"])),
        )
    barrier = threading.Barrier(6)
    connect = _connect_with_search_path(get_settings().database_url)

    def attempt(index: int) -> str:
        worker = connect()
        try:
            barrier.wait(timeout=10)
            try:
                result = submit_trial(
                    worker, _submission(seeded, key=f"conc-{index}", spec=f"conc-{index}")
                )
                return result.status
            except OrchestratorError as exc:
                return exc.code
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(attempt, range(6)))
    assert outcomes.count("created") == 2
    rejected = [code for code in outcomes if code != "created"]
    assert rejected and all(
        code in {"BUDGET_EXCEEDED", "CAMPAIGN_NOT_RUNNING"} for code in rejected
    )
    assert _counts(conn)[0] == 2
    assert _usage(conn, int(seeded["campaign_id"]))["trials"] == 2


def test_budget_thresholds_gate_actions(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    campaign_id = int(seeded["campaign_id"])
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_campaign SET budget = %s WHERE campaign_id = %s",
            (Jsonb({"trials": 100}), campaign_id),
        )
    _set_usage(conn, campaign_id, {"trials": 70})
    warned = submit_trial(conn, _submission(seeded, key="bud-70", spec="bud-70"))
    assert warned.status == "created"
    assert warned.budget_level.value == "warn"
    assert "BUDGET_WARN" in warned.warnings

    _set_usage(conn, campaign_id, {"trials": 85})
    with pytest.raises(OrchestratorError) as excinfo:
        submit_trial(
            conn,
            _submission(seeded, key="bud-85", spec="bud-85", action="propose_strategy"),
        )
    assert excinfo.value.code == "BUDGET_BRANCH_PAUSED"
    allowed = submit_trial(conn, _submission(seeded, key="bud-85-patch", spec="bud-85-patch"))
    assert allowed.status == "created"
    assert "BUDGET_BRANCH_PAUSED" in allowed.warnings

    _set_usage(conn, campaign_id, {"trials": 95})
    with pytest.raises(OrchestratorError) as excinfo:
        submit_trial(conn, _submission(seeded, key="bud-95", spec="bud-95"))
    assert excinfo.value.code == "BUDGET_EXPERIMENTS_STOPPED"
    control = submit_control(
        conn,
        campaign_id=campaign_id,
        generation_id=int(seeded["generation_id"]),
        idempotency_key="bud-95-diag",
        action_type="request_diagnostics",
        request={"metric_names": ["sharpe"]},
    )
    assert control.status == "created" and control.trial_id is None

    _set_usage(conn, campaign_id, {"trials": 100})
    with pytest.raises(OrchestratorError) as excinfo:
        submit_control(
            conn,
            campaign_id=campaign_id,
            generation_id=int(seeded["generation_id"]),
            idempotency_key="bud-100",
            action_type="stop",
        )
    assert excinfo.value.code == "BUDGET_EXCEEDED"
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM research_campaign WHERE campaign_id = %s", (campaign_id,))
        assert cur.fetchone()[0] == "budget_exceeded"


def test_campaign_and_trial_state_machine(pg: psycopg.Connection, seeded: MappingLike) -> None:
    campaign_id = create_campaign(
        pg, name="草稿项目", goal="状态机", protocol=PROTOCOL, created_by="tester"
    )
    with pytest.raises(OrchestratorError) as excinfo:
        open_generation(pg, campaign_id)
    assert excinfo.value.code == "CAMPAIGN_NOT_RUNNING"
    assert transition_campaign(pg, campaign_id, "running") == "running"
    generation_id = open_generation(pg, campaign_id)
    assert transition_campaign(pg, campaign_id, "paused") == "paused"
    with pytest.raises(OrchestratorError) as excinfo:
        transition_campaign(pg, campaign_id, "completed")
    assert excinfo.value.code == "INVALID_TRANSITION"
    with pytest.raises(OrchestratorError) as excinfo:
        submit_trial(
            pg,
            _submission(
                {**seeded, "campaign_id": campaign_id, "generation_id": generation_id},
                key="paused-1",
                spec="paused-1",
            ),
        )
    assert excinfo.value.code == "CAMPAIGN_NOT_RUNNING"
    assert transition_campaign(pg, campaign_id, "running") == "running"

    created = submit_trial(
        pg,
        _submission(
            {**seeded, "campaign_id": campaign_id, "generation_id": generation_id},
            key="sm-1",
            spec="sm-1",
        ),
    )
    trial_id = int(created.trial_id)
    for status in ("validated", "queued", "running", "succeeded", "scored"):
        assert transition_trial(pg, trial_id, status) == status
    with pytest.raises(OrchestratorError) as excinfo:
        transition_trial(pg, trial_id, "running")
    assert excinfo.value.code == "INVALID_TRANSITION"
    with pytest.raises(OrchestratorError) as excinfo:
        transition_trial(pg, 999999, "validated")
    assert excinfo.value.code == "TRIAL_NOT_FOUND"

    other_campaign = create_campaign(
        pg, name="另一个项目", goal="信封", protocol=PROTOCOL, created_by="tester", status="running"
    )
    other_generation = open_generation(pg, other_campaign)
    with pytest.raises(OrchestratorError) as excinfo:
        submit_trial(
            pg,
            _submission(
                {**seeded, "generation_id": other_generation},
                key="mismatch-1",
                spec="mismatch-1",
            ),
        )
    assert excinfo.value.code == "ENVELOPE_MISMATCH"


def test_close_generation_reranks_with_final_counts(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    trial_ids = []
    for index in range(3):
        result = submit_trial(conn, _submission(seeded, key=f"gen-{index}", spec=f"gen-{index}"))
        trial_ids.append(int(result.trial_id))
    metrics = {
        trial_ids[0]: {"sharpe": 0.02, "n": 100, "skewness": 0.0, "kurtosis": 3.0},
        trial_ids[1]: {"sharpe": 0.05, "n": 100, "skewness": 0.0, "kurtosis": 3.0},
        trial_ids[2]: {"sharpe": 0.01, "n": 100, "skewness": 0.0, "kurtosis": 3.0},
    }
    closed = close_generation(
        conn,
        int(seeded["campaign_id"]),
        int(seeded["generation_id"]),
        n_eff=2,
        pbo=0.35,
        frozen_params={"top_n": 30},
        metrics_by_trial=metrics,
    )
    assert closed.status == "converged"
    assert closed.n_trial == 3 and closed.n_eff == 2
    assert [item.trial_id for item in closed.ranking] == [
        trial_ids[1],
        trial_ids[0],
        trial_ids[2],
    ]
    assert [item.rank for item in closed.ranking] == [1, 2, 3]
    assert all(item.dsr is not None and not item.indeterminate for item in closed.ranking)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, n_trial, n_eff, pbo, frozen_params FROM research_generation "
            "WHERE generation_id = %s",
            (int(seeded["generation_id"]),),
        )
        row = cur.fetchone()
        assert row[0] == "converged" and row[1] == 3
        assert float(row[2]) == 2 and float(row[3]) == 0.35
        assert dict(row[4]) == {"top_n": 30}
        cur.execute(
            "SELECT status FROM research_campaign WHERE campaign_id = %s",
            (int(seeded["campaign_id"]),),
        )
        assert cur.fetchone()[0] == "converged"
    with pytest.raises(OrchestratorError) as excinfo:
        close_generation(conn, int(seeded["campaign_id"]), int(seeded["generation_id"]))
    assert excinfo.value.code == "INVALID_TRANSITION"


def test_diagnostics_clusters_failures(seeded: MappingLike) -> None:
    conn = seeded["conn"]
    ids = []
    for index in range(3):
        result = submit_trial(
            conn,
            _submission(
                seeded,
                key=f"diag-{index}",
                spec=f"diag-{index}",
                defaulted_fields=("selection.top_n",) if index == 0 else (),
            ),
        )
        ids.append(int(result.trial_id))
    transition_trial(
        conn, ids[1], "failed", error_code="DATA_INSUFFICIENT", error_detail="样本不足"
    )
    transition_trial(conn, ids[2], "failed", error_code="SCHEMA_INVALID", error_detail="字段缺失")
    report = diagnostics(conn, int(seeded["campaign_id"]))
    assert report["n_trial"] == 3
    assert report["by_status"] == {"failed": 2, "received": 1}
    assert [item["error_code"] for item in report["failures"]] == [
        "DATA_INSUFFICIENT",
        "SCHEMA_INVALID",
    ]
    assert report["failures"][0]["count"] == 1
    assert report["data_unavailable"]["trial_ids"] == [ids[1]]
    assert report["defaulted_fields"] == {"selection.top_n": 1}
