"""票 118：研究闭环集成测试 —— 建项目 → 假引擎回测 → 诊断 → 发布 → 回滚。

覆盖设计 10.2/11.3 的验收口径：并发发布单版本、worker 进程被杀无半份产物、
预算失败不回滚、重放哈希一致、200 候选不写 200 条版本，以及研究侧与发布侧
`config_hash` 同源。测试使用独立 schema，不污染线上库。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.research_ai.orchestrator import (
    OrchestratorError,
    TrialSubmission,
    create_campaign,
    diagnostics,
    open_generation,
    submit_trial,
)
from quant.research_ai.publish import (
    canonical_config_hash,
    preview_publish,
    publish,
    rollback,
)
from quant.research_ai.worker import (
    enqueue_research_trials,
    execute_research_trial,
    reap_stale_tasks,
)
from quant.strategy.config import StrategyConfig
from quant.tasks.service import TaskService

SCHEMA = "research_loop_test"
TABLES = (
    "strategy_config",
    "model_usage",
    "research_memory",
    "stock",
    "financial_report",
    "daily_valuation",
    "strategy_signal",
    "next_day_confirm",
    "trade_calendar",
    "backtest_run",
    "task_definition",
    "task_run",
    "task_run_dependency",
    "task_work_item",
    "task_log",
    "research_campaign",
    "research_generation",
    "research_action",
    "research_hypothesis",
    "research_trial",
    "research_snapshot",
    "research_metric",
    "research_artifact",
    "publish_record",
    "publish_approval",
    "factor_registry",
    "factor_version",
)
BASE = StrategyConfig.from_dict(
    {
        "name": "闭环基线",
        "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}],
    }
)
CANDIDATE = StrategyConfig.from_dict(
    {
        "name": "闭环基线",
        "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}],
        "selection": {"top_n": 20},
    }
)
BASE_DICT = BASE.to_dict()
CANDIDATE_DICT = CANDIDATE.to_dict()
BASE_HASH = BASE.config_hash
CANDIDATE_HASH = CANDIDATE.config_hash
PROTOCOL = {
    "research_window": ["2024-01-02", "2024-06-28"],
    "select_window": ["2024-07-01", "2024-09-30"],
    "fee_multiplier_stress": [1.0],
    "min_coverage": 0.8,
    "max_correlation": 0.9,
    "seed": 42,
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
NOW = datetime(2026, 12, 12, 16, 0)
ROOT = Path(__file__).resolve().parents[1]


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
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, owner_id, origin, last_editor, source) "
            "VALUES (%s, 1, %s, %s, 'active', NULL, 'manual', 'manual', 'manual') "
            "RETURNING strategy_id",
            (
                BASE.name,
                Jsonb(BASE_DICT),
                Jsonb({"config_hash": BASE_HASH, "factor_versions": {"momentum_20": 1}}),
            ),
        )
        strategy_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO factor_registry "
            "(name, category, func_name, version, status) "
            "VALUES ('momentum_20', 'tech', 'momentum', 1, 'active')"
        )
        cur.execute(
            "INSERT INTO factor_version "
            "(factor_name, version, source, spec, dsl_hash, status, created_by) "
            "VALUES ('momentum_20', 1, 'manual', %s, 'dsl', 'active', 'tester')",
            (Jsonb({"field": "close"}),),
        )
    connect_fn = _connect_factory(get_settings().database_url)
    return {
        "conn": pg,
        "connect_fn": connect_fn,
        "task_service": TaskService(connect_fn=connect_fn),
        "data_dir": tmp_path,
        "strategy_id": strategy_id,
    }


def _campaign(env: dict[str, Any], *, budget: dict[str, float] | None = None) -> dict[str, Any]:
    conn = env["conn"]
    campaign_id = create_campaign(
        conn,
        name="闭环测试项目",
        goal="验证研究闭环",
        protocol=PROTOCOL,
        created_by="tester",
        budget=budget or {"trials": 10},
        base_strategy_id=int(env["strategy_id"]),
        base_version=1,
        base_config_hash=BASE_HASH,
        status="running",
    )
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (%s, %s, 1, %s, %s, %s, '2026-12-01', 'fp', 'rule',
                    %s, 'proto', 'content', 'tester')
            RETURNING snapshot_id
            """,
            (
                campaign_id,
                int(env["strategy_id"]),
                BASE_HASH,
                Jsonb(BASE_DICT),
                Jsonb({"momentum_20": 1}),
                Jsonb(PROTOCOL),
            ),
        )
        snapshot_id = int(cur.fetchone()[0])
    generation_id = open_generation(conn, campaign_id)
    return {
        "campaign_id": campaign_id,
        "generation_id": generation_id,
        "snapshot_id": snapshot_id,
    }


def _submit(
    env: dict[str, Any],
    ctx: dict[str, Any],
    *,
    key: str,
    spec: str,
    resolved: dict[str, Any] | None = None,
    resolved_hash: str | None = None,
    defaulted_fields: tuple[str, ...] = (),
) -> int:
    submission = TrialSubmission(
        campaign_id=int(ctx["campaign_id"]),
        generation_id=int(ctx["generation_id"]),
        idempotency_key=key,
        action_type="patch_config",
        spec_hash=spec,
        snapshot_id=int(ctx["snapshot_id"]),
        resolved_config=resolved or CANDIDATE_DICT,
        resolved_config_hash=resolved_hash or CANDIDATE_HASH,
        defaulted_fields=defaulted_fields,
    )
    result = submit_trial(env["conn"], submission)
    assert result.trial_id is not None
    return int(result.trial_id)


def fake_runner(config, start, end, *, should_cancel, on_progress, rebalance):
    assert start == date(2024, 1, 2)
    assert end == date(2024, 6, 28)
    on_progress(1, 1, "fake")
    return GOOD_RESULT


def _run_worker(
    env: dict[str, Any],
    ctx: dict[str, Any],
    trial_ids: list[int],
    *,
    runner: Any = None,
) -> int:
    task_id = enqueue_research_trials(
        env["task_service"],
        env["conn"],
        campaign_id=int(ctx["campaign_id"]),
        generation_id=int(ctx["generation_id"]),
        trial_ids=trial_ids,
    )
    env["task_service"].start(task_id)
    execute_research_trial(
        task_service=env["task_service"],
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params={
            "campaign_id": int(ctx["campaign_id"]),
            "generation_id": int(ctx["generation_id"]),
        },
        runner=runner or fake_runner,
    )
    return task_id


def _scored_trial(
    env: dict[str, Any], *, budget: dict[str, float] | None = None
) -> tuple[dict[str, Any], int]:
    ctx = _campaign(env, budget=budget)
    trial_id = _submit(env, ctx, key="scored-1", spec="scored-spec-1")
    task_id = _run_worker(env, ctx, [trial_id])
    assert env["task_service"].get(task_id)["status"] == "succeeded"
    return ctx, trial_id


def _count(conn: psycopg.Connection, query: str, params: tuple[Any, ...] = ()) -> int:
    with conn.cursor() as cur:
        cur.execute(query, params)
        return int(cur.fetchone()[0])


def _rows(conn: psycopg.Connection, query: str, params: tuple[Any, ...] = ()) -> list[Any]:
    with conn.cursor() as cur:
        cur.execute(query, params)
        return list(cur.fetchall())


@pytest.mark.parametrize(
    ("override", "expected"), [({}, "daily"), ({"rebalance": "weekly"}, "weekly")]
)
def test_agent_round_trip(env, override, expected):
    import json
    from types import SimpleNamespace

    import pandas as pd

    from quant.llm.client import ChatClient
    from quant.research_ai.agent import advance
    from quant.research_ai.evidence import next_day

    ctx = _campaign(env)
    cid = ctx["campaign_id"]
    pg = env["conn"]
    protocol = {
        **PROTOCOL,
        **override,
        "agent": True,
        "shadow_window": ["2024-10-01", "2024-12-31"],
    }
    pg.execute("UPDATE research_campaign SET protocol=%s", (Jsonb(protocol),))
    pg.execute("""INSERT INTO trade_calendar(cal_date,is_open)
        VALUES ('2024-06-27',true),('2024-06-28',true),('2024-07-01',true)""")
    pg.execute(
        """INSERT INTO strategy_signal(strategy_id,trade_date,symbol,weight)
        VALUES (%s,'2024-06-28','600000.SH',0.05)""",
        (env["strategy_id"],),
    )
    for signal, observed in [("2024-06-26", "2024-06-27"), ("2024-06-27", "2024-07-01")]:
        pg.execute(
            """INSERT INTO next_day_confirm(strategy_id,trade_date,symbol,realized)
            VALUES (%s,%s,'600000.SH',%s)""",
            (
                env["strategy_id"],
                signal,
                Jsonb({"next_date": observed, "next_return": 0.01, "passed": True}),
            ),
        )
    config = {**BASE_DICT, "exit_rules": {"stop_loss": 0.08}}
    pg.execute(
        "UPDATE research_snapshot SET protocol=%s,config=%s,config_hash=%s",
        (Jsonb(protocol), Jsonb(config), StrategyConfig.from_dict(config).config_hash),
    )
    prompts = []

    def model(body):
        prompts.append(json.loads(body["messages"][-1]["content"]))
        action = {
            "action": "patch_config",
            "payload": {"ops": [{"op": "set", "path": "selection.top_n", "value": 20}]},
        }
        if len(prompts) > 1:
            action = {"action": "stop", "payload": {"conclusion": "done"}}
        text = json.dumps({"schema_version": "research-action-v1", "reason": "test", **action})
        return {
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20, "prompt_cache_hit_tokens": 3},
        }

    client = ChatClient(api_key="test", transport=model)
    prices = SimpleNamespace(research_input_cny_per_million=1, research_output_cny_per_million=2)
    service = env["task_service"]

    def tick():
        with env["connect_fn"]() as conn:
            conn.autocommit = False
            advance(conn, service, cid, client, prices)

    tick()
    tick()
    assert len(prompts) == 1, prompts[-1]["memory"]
    assert prompts[0]["rebalance"] == expected
    observations = prompts[0]["observations"]
    assert observations["by_confirmation"]["True"]["count"] == 1
    assert observations["plan"][0]["target_date"] == "2024-07-01"
    sid = env["strategy_id"]
    assert next_day(pg, sid, date(2024, 7, 1))["plan"][0]["trade_date"] == date(2024, 6, 28)
    assert not next_day(pg, sid, date(2024, 7, 2))["plan"]
    task_id = pg.execute("SELECT task_id FROM research_trial").fetchone()[0]
    service.start(task_id)
    calls = []

    def run(config, start, end, **kwargs):
        calls.append((start, end, kwargs["rebalance"]))
        return {
            **GOOD_RESULT,
            "metrics": {
                **GOOD_RESULT["metrics"],
                "n_trades": 5,
                "total_return": 0.2 if config.selection.top_n == 20 else 0.1,
            },
            "daily_returns": [
                {"date": str(day.date()), "value": 0.001 * i}
                for i, day in enumerate(pd.bdate_range(start, end))
            ],
        }

    execute_research_trial(
        task_service=service,
        task_id=task_id,
        connect_fn=env["connect_fn"],
        data_dir=env["data_dir"],
        params=ctx,
        runner=run,
    )
    assert sorted(calls) == sorted(
        (date.fromisoformat(start), date.fromisoformat(end), expected)
        for key in ("research_window", "select_window", "shadow_window")
        for start, end in [protocol[key]]
        for _ in range(2)
    )
    tick()
    assert prompts[-1]["history"][0]["comparison"]["improved"]
    assert "promotion" not in json.dumps(prompts)
    assert pg.execute("SELECT status FROM research_campaign").fetchone()[0] == "converged"
    assert pg.execute("SELECT sum(tokens_cached) FROM model_usage").fetchone()[0] == 6
    assert (
        pg.execute("SELECT metrics->'promotion'->>'eligible' FROM research_metric").fetchone()[0]
        == "true"
    )


def test_holiday_plan_replacement_expiry_and_feedback(env):
    from quant.research_ai.evidence import next_day

    pg, sid = env["conn"], env["strategy_id"]
    pg.execute("""INSERT INTO trade_calendar(cal_date,is_open)
        VALUES ('2024-09-30',true), ('2024-10-01',false), ('2024-10-08',true),
               ('2024-10-09',true), ('2024-10-10',true)""")
    pg.execute(
        """INSERT INTO strategy_signal(strategy_id,trade_date,symbol,weight)
        VALUES (%s,'2024-09-30','600000.SH',0.05)""",
        (sid,),
    )
    for symbol, observed in [
        ("600000.SH", "2024-10-08"),
        ("600001.SH", "2024-09-30"),
        ("600002.SH", "2024-10-09"),
        ("600003.SH", None),
        ("600005.SH", "2024-10-01"),
        ("600006.SH", "invalid"),
    ]:
        pg.execute(
            """INSERT INTO next_day_confirm(strategy_id,trade_date,symbol,realized)
            VALUES (%s,'2024-09-30',%s,%s)""",
            (sid, symbol, Jsonb({"next_date": observed, "next_return": 0.03, "passed": True})),
        )
    opening = date(2024, 10, 8)
    for cutoff in (date(2024, 10, 1), date(2024, 10, 6)):
        holiday = next_day(pg, sid, cutoff)
        assert holiday["plan"][0]["target_date"] == opening
        assert not holiday["outcomes"]
    morning = next_day(pg, sid, opening)
    assert morning["plan"][0]["symbol"] == "600000.SH"
    assert [item["symbol"] for item in morning["outcomes"]] == ["600000.SH"]
    pg.execute(
        """INSERT INTO strategy_signal(strategy_id,trade_date,symbol,weight)
        VALUES (%s,'2024-10-08','600004.SH',0.05)""",
        (sid,),
    )
    replacement = next_day(pg, sid, opening)["plan"]
    assert [item["symbol"] for item in replacement] == ["600004.SH"]
    assert replacement[0]["target_date"] == date(2024, 10, 9)
    assert not next_day(pg, sid, date(2024, 10, 10))["plan"]


def test_full_loop_preview_publish_rollback(env: dict[str, Any]) -> None:
    ctx = _campaign(env)
    trial_id = _submit(
        env,
        ctx,
        key="loop-1",
        spec="loop-spec-1",
        defaulted_fields=("selection.top_n",),
    )
    task_id = _run_worker(env, ctx, [trial_id])

    assert env["task_service"].get(task_id)["status"] == "succeeded"
    trial = _rows(
        env["conn"],
        "SELECT status, resolved_config_hash FROM research_trial WHERE trial_id = %s",
        (trial_id,),
    )
    assert trial == [("scored", CANDIDATE_HASH)]

    report = diagnostics(env["conn"], int(ctx["campaign_id"]), generation_id=ctx["generation_id"])
    assert report["n_trial"] == 1
    assert report["by_status"] == {"scored": 1}
    assert report["failures"] == []
    assert report["defaulted_fields"] == {"selection.top_n": 1}

    preview = preview_publish(env["conn"], snapshot_id=int(ctx["snapshot_id"]), trial_id=trial_id)
    assert preview.blocking == []
    assert preview.warnings == []
    assert preview.snapshot_config_hash == BASE_HASH
    assert preview.candidate_config_hash == CANDIDATE_HASH
    assert preview.final_config_hash == CANDIDATE_HASH
    assert preview.diff == [
        {"path": "selection.top_n", "change": "modified", "before": 30, "after": 20}
    ]
    assert canonical_config_hash(CANDIDATE_DICT) == CANDIDATE_HASH

    published = publish(
        env["conn"],
        snapshot_id=int(ctx["snapshot_id"]),
        trial_id=trial_id,
        approval_by="bob",
        approval_note="闭环链路验收",
        actor="alice",
        now=NOW,
    )
    assert published.created is True
    assert published.version == 2
    assert published.previous_version == 1
    assert published.config_hash == CANDIDATE_HASH
    assert published.previous_config_hash == BASE_HASH
    assert published.effective_from == date(2026, 12, 13)
    assert published.approval_mode == "dual"

    rolled = rollback(
        env["conn"],
        name=BASE.name,
        owner_id=None,
        to_version=1,
        actor="alice",
        approval_by="bob",
        reason="闭环回滚验证",
        now=NOW,
    )
    assert rolled.created is True
    assert rolled.version == 3
    assert rolled.mode == "rollback"
    assert rolled.config_hash == BASE_HASH
    assert rolled.previous_config_hash == CANDIDATE_HASH

    assert _rows(env["conn"], "SELECT version, status FROM strategy_config ORDER BY version") == [
        (1, "retired"),
        (2, "retired"),
        (3, "active"),
    ]
    assert _rows(
        env["conn"],
        "SELECT mode, from_version, to_version, from_config_hash, to_config_hash "
        "FROM publish_record ORDER BY publish_id",
    ) == [
        ("normal", 1, 2, BASE_HASH, CANDIDATE_HASH),
        ("rollback", 2, 3, CANDIDATE_HASH, BASE_HASH),
    ]


def test_concurrent_publish_creates_single_version(env: dict[str, Any]) -> None:
    ctx, trial_id = _scored_trial(env)
    factory = env["connect_fn"]

    def run():
        with factory() as conn:
            return publish(
                conn,
                snapshot_id=int(ctx["snapshot_id"]),
                trial_id=trial_id,
                approval_by="bob",
                approval_note="并发发布",
                actor="alice",
                now=NOW,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(run), pool.submit(run)]]

    assert len({item.publish_id for item in results}) == 1
    assert {item.created for item in results} == {True, False}
    assert _count(env["conn"], "SELECT count(*) FROM strategy_config") == 2
    assert _count(env["conn"], "SELECT count(*) FROM publish_record") == 1
    assert _rows(env["conn"], "SELECT version, status FROM strategy_config ORDER BY version") == [
        (1, "retired"),
        (2, "active"),
    ]


def test_concurrent_submit_deduplicates_by_spec(env: dict[str, Any]) -> None:
    ctx = _campaign(env, budget={"trials": 5})

    def run(key: str):
        with env["connect_fn"]() as conn:
            submission = TrialSubmission(
                campaign_id=int(ctx["campaign_id"]),
                generation_id=int(ctx["generation_id"]),
                idempotency_key=key,
                action_type="patch_config",
                spec_hash="shared-spec",
                snapshot_id=int(ctx["snapshot_id"]),
                resolved_config=CANDIDATE_DICT,
                resolved_config_hash=CANDIDATE_HASH,
            )
            return submit_trial(conn, submission)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result()
            for future in [pool.submit(run, "submit-a"), pool.submit(run, "submit-b")]
        ]

    assert len({item.trial_id for item in results}) == 1
    assert sorted(item.status for item in results) == ["created", "duplicate"]
    assert _count(env["conn"], "SELECT count(*) FROM research_trial") == 1
    assert _count(env["conn"], "SELECT count(*) FROM research_action") == 2
    assert (
        _count(
            env["conn"],
            "SELECT (usage->>'trials')::numeric FROM research_campaign WHERE campaign_id = %s",
            (ctx["campaign_id"],),
        )
        == 1
    )


KILL_CHILD = r"""
import sys
import time
from pathlib import Path

import psycopg

from quant.core.config import get_settings
from quant.research_ai.worker import execute_research_trial
from quant.tasks.service import TaskService

schema, task_id, campaign_id, generation_id, marker, data_dir = sys.argv[1:7]


def connect_fn():
    conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    with conn.cursor() as cur:
        cur.execute("SET search_path TO " + schema)
    return conn


def runner(config, start, end, *, should_cancel, on_progress, rebalance):
    Path(marker).write_text("running", encoding="utf-8")
    while True:
        time.sleep(0.05)


service = TaskService(connect_fn=connect_fn)
service.start(int(task_id))
execute_research_trial(
    task_service=service,
    task_id=int(task_id),
    connect_fn=connect_fn,
    data_dir=Path(data_dir),
    params={"campaign_id": int(campaign_id), "generation_id": int(generation_id)},
    runner=runner,
)
"""


def test_worker_kill_leaves_no_partial_artifact(env: dict[str, Any]) -> None:
    ctx = _campaign(env)
    trial_id = _submit(env, ctx, key="kill-1", spec="kill-spec-1")
    task_id = enqueue_research_trials(
        env["task_service"],
        env["conn"],
        campaign_id=int(ctx["campaign_id"]),
        generation_id=int(ctx["generation_id"]),
        trial_ids=[trial_id],
    )
    data_dir = Path(env["data_dir"])
    marker = data_dir / "worker.started"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            KILL_CHILD,
            SCHEMA,
            str(task_id),
            str(ctx["campaign_id"]),
            str(ctx["generation_id"]),
            str(marker),
            str(data_dir),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while not marker.exists():
            if proc.poll() is not None:
                stdout, stderr = proc.communicate()
                pytest.fail(f"worker 子进程提前退出：{stdout}\n{stderr}")
            if time.monotonic() > deadline:
                pytest.fail("worker 子进程未能进入回测")
            time.sleep(0.05)
        proc.kill()
        proc.wait(timeout=10)
        proc.communicate()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
            proc.communicate()
    assert proc.returncode != 0

    assert _rows(
        env["conn"], "SELECT status FROM research_trial WHERE trial_id = %s", (trial_id,)
    ) == [("running",)]
    assert _count(env["conn"], "SELECT count(*) FROM research_artifact") == 0
    assert not (data_dir / "research").exists()

    time.sleep(1.5)
    reaped = reap_stale_tasks(connect_fn=env["connect_fn"], lease_seconds=1)
    assert reaped["abandoned_task_ids"] == [task_id]
    assert reaped["failed_trials"] == 1
    assert env["task_service"].get(task_id)["status"] == "abandoned"
    assert _rows(
        env["conn"],
        "SELECT status, error_code FROM research_trial WHERE trial_id = %s",
        (trial_id,),
    ) == [("failed", "WORKER_LOST")]
    assert _rows(
        env["conn"],
        "SELECT status FROM task_work_item WHERE task_id = %s",
        (task_id,),
    ) == [("failed",)]
    assert _count(env["conn"], "SELECT count(*) FROM research_artifact") == 0
    assert not (data_dir / "research" / "trials" / f"trial_{trial_id}" / "result.json").exists()


def test_budget_reserved_on_failure_and_diagnostics(env: dict[str, Any]) -> None:
    ctx = _campaign(env, budget={"trials": 2})
    trial_id = _submit(env, ctx, key="budget-1", spec="budget-spec-1")

    def failing(config, start, end, *, should_cancel, on_progress, rebalance):
        raise ValueError("区间内无 bar 数据")

    task_id = _run_worker(env, ctx, [trial_id], runner=failing)
    task = env["task_service"].get(task_id)
    assert task["status"] == "failed"
    assert "DATA_INSUFFICIENT" in (task["error"] or "")
    assert _rows(
        env["conn"],
        "SELECT status, error_code FROM research_trial WHERE trial_id = %s",
        (trial_id,),
    ) == [("failed", "DATA_INSUFFICIENT")]
    assert (
        _count(
            env["conn"],
            "SELECT (usage->>'trials')::numeric FROM research_campaign WHERE campaign_id = %s",
            (ctx["campaign_id"],),
        )
        == 1
    )
    assert _count(env["conn"], "SELECT count(*) FROM research_artifact") == 0

    report = diagnostics(env["conn"], int(ctx["campaign_id"]))
    assert report["failures"][0]["error_code"] == "DATA_INSUFFICIENT"
    assert report["failures"][0]["count"] == 1
    assert report["data_unavailable"] == {"count": 1, "trial_ids": [trial_id]}

    _submit(env, ctx, key="budget-2", spec="budget-spec-2")
    with pytest.raises(OrchestratorError) as excinfo:
        _submit(env, ctx, key="budget-3", spec="budget-spec-3")
    assert excinfo.value.code == "BUDGET_EXCEEDED"
    assert (
        _count(
            env["conn"],
            "SELECT (usage->>'trials')::numeric FROM research_campaign WHERE campaign_id = %s",
            (ctx["campaign_id"],),
        )
        == 2
    )
    assert _count(env["conn"], "SELECT count(*) FROM research_trial") == 2


def test_replay_produces_identical_hash(env: dict[str, Any]) -> None:
    ctx = _campaign(env)
    first = _submit(env, ctx, key="replay-1", spec="replay-spec-1")
    second = _submit(env, ctx, key="replay-2", spec="replay-spec-2")
    task_id = _run_worker(env, ctx, [first, second])
    assert env["task_service"].get(task_id)["status"] == "succeeded"

    artifacts = _rows(
        env["conn"],
        "SELECT trial_id, content_hash, uri FROM research_artifact "
        "WHERE trial_id = ANY(%s) ORDER BY trial_id",
        ([first, second],),
    )
    assert len(artifacts) == 2
    assert artifacts[0][1] == artifacts[1][1]
    first_bytes = Path(artifacts[0][2]).read_bytes()
    second_bytes = Path(artifacts[1][2]).read_bytes()
    assert first_bytes == second_bytes
    assert hashlib.sha256(first_bytes).hexdigest() == artifacts[0][1]

    metrics = _rows(
        env["conn"],
        "SELECT metrics FROM research_metric WHERE trial_id = ANY(%s) ORDER BY trial_id",
        ([first, second],),
    )
    assert len(metrics) == 2
    assert metrics[0][0] == metrics[1][0]
    assert _count(env["conn"], "SELECT count(*) FROM strategy_config") == 1


def test_200_candidates_do_not_create_versions(env: dict[str, Any]) -> None:
    ctx = _campaign(env, budget={"trials": 400})
    trial_ids = [
        _submit(env, ctx, key=f"bulk-{index}", spec=f"bulk-spec-{index}") for index in range(200)
    ]
    task_id = _run_worker(env, ctx, trial_ids)
    assert env["task_service"].get(task_id)["status"] == "succeeded"
    assert _count(env["conn"], "SELECT count(*) FROM research_trial WHERE status = 'scored'") == 200
    assert _count(env["conn"], "SELECT count(*) FROM research_artifact") == 200
    assert _count(env["conn"], "SELECT count(*) FROM strategy_config") == 1

    report = diagnostics(env["conn"], int(ctx["campaign_id"]), generation_id=ctx["generation_id"])
    assert report["by_status"] == {"scored": 200}

    results = [
        publish(
            env["conn"],
            snapshot_id=int(ctx["snapshot_id"]),
            trial_id=trial_id,
            approval_by="bob",
            approval_note="批量候选发布",
            actor="alice",
            now=NOW,
        )
        for trial_id in trial_ids
    ]
    assert len({item.publish_id for item in results}) == 1
    assert [item.created for item in results].count(True) == 1
    assert _count(env["conn"], "SELECT count(*) FROM strategy_config") == 2
    assert _count(env["conn"], "SELECT count(*) FROM publish_record") == 1
    assert _rows(env["conn"], "SELECT version, status FROM strategy_config ORDER BY version") == [
        (1, "retired"),
        (2, "active"),
    ]
