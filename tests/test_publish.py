"""票 110：发布事务 —— 乐观并发、重基、回滚、幂等与生效时点。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.research_ai.publish import (
    PublishError,
    canonical_config_hash,
    publish,
    resolve_effective_config,
    rollback,
)
from quant.strategy.config import StrategyConfig

SCHEMA = "publish_test"
TABLES = (
    "strategy_config",
    "research_snapshot",
    "research_trial",
    "research_artifact",
    "publish_record",
    "factor_version",
    "factor_registry",
)
BASE = StrategyConfig.from_dict(
    {"name": "研究发布", "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}]}
)
CANDIDATE = StrategyConfig.from_dict(
    {
        "name": "研究发布",
        "factors": [{"name": "momentum_20", "weight": 1.0, "pre": []}],
        "selection": {"top_n": 20},
    }
)
BASE_DICT = BASE.to_dict()
BASE_HASH = BASE.config_hash
CANDIDATE_HASH = CANDIDATE.config_hash
#: 16:00 已过管线启动时间，发布 T+1 生效
NOW = datetime(2026, 12, 12, 16, 0)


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
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (NULL, %s, 1, %s, %s, %s, '2026-12-01', 'fp', 'rule',
                    %s, 'proto', 'content', 'tester')
            RETURNING snapshot_id
            """,
            (
                strategy_id,
                BASE_HASH,
                Jsonb(BASE_DICT),
                Jsonb({"momentum_20": 1}),
                Jsonb({"seed": 42}),
            ),
        )
        snapshot_id = int(cur.fetchone()[0])
        cur.execute(
            """
            INSERT INTO research_trial
              (campaign_id, generation_id, snapshot_id, action_type, spec_hash,
               resolved_config, resolved_config_hash, config_schema_version, status)
            VALUES (1, 1, %s, 'patch_config', 'spec-1', %s, %s, 1, 'scored')
            RETURNING trial_id
            """,
            (snapshot_id, Jsonb(CANDIDATE.to_dict()), CANDIDATE_HASH),
        )
        trial_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO research_artifact "
            "(trial_id, kind, uri, schema_version, row_count, content_hash, bytes) "
            "VALUES (%s, 'trial_result', 'research/trials/1/result.json', '1', 2, 'abc', 10)",
            (trial_id,),
        )
    return {
        "conn": pg,
        "connect_fn": _connect_factory(get_settings().database_url),
        "strategy_id": strategy_id,
        "snapshot_id": snapshot_id,
        "trial_id": trial_id,
    }


def _publish(env: dict[str, Any], **overrides: Any):
    kwargs = {
        "snapshot_id": env["snapshot_id"],
        "trial_id": env["trial_id"],
        "approval_by": "bob",
        "approval_note": "通过 A 集门禁",
        "actor": "alice",
        "now": NOW,
    }
    kwargs.update(overrides)
    return publish(env["conn"], **kwargs)


def _versions(env: dict[str, Any]) -> list[tuple[int, str, str]]:
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT version, status, lineage->>'config_hash' FROM strategy_config "
            "WHERE name = %s ORDER BY version",
            (BASE.name,),
        )
        return [(int(row[0]), str(row[1]), str(row[2])) for row in cur.fetchall()]


def _publish_records(env: dict[str, Any]) -> list[tuple[Any, ...]]:
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT mode, from_version, to_version, from_config_hash, to_config_hash, "
            "approval_mode, effective_from FROM publish_record ORDER BY publish_id"
        )
        return cur.fetchall()


@pytest.fixture
def rollout_env(env, pg, monkeypatch):
    from quant.research_ai import rollout

    monkeypatch.setattr(rollout, "review", lambda *args: {"reason": None})

    monkeypatch.setattr(
        rollout,
        "get_settings",
        lambda: get_settings().model_copy(
            update={"research_ai_enabled": True, "rollout_enabled": True}
        ),
    )
    for table in (
        "factor_rollout",
        "factor_rollout_item",
        "trade_calendar",
        "factor_value_manifest",
    ):
        pg.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table} (LIKE public.{table} INCLUDING ALL)")
        pg.execute(f"TRUNCATE pg_temp.{table}")
    migration = Path("scripts/migrate_rollout_widths.sql").read_text()
    pg.execute(migration.replace("ALTER TABLE factor_", "ALTER TABLE pg_temp.factor_"))
    pg.execute("INSERT INTO trade_calendar(cal_date,is_open) VALUES ('2024-01-02',true)")
    pg.execute("""INSERT INTO factor_version
        (factor_name,version,source,spec,dsl_hash,status,created_by)
        VALUES ('momentum_20',2,'manual','{}','dsl2','active','tester')""")
    pg.execute("""INSERT INTO factor_value_manifest(factor_name,version,trade_date,uri,output_hash)
        VALUES ('momentum_20',2,'2024-01-02','test','hash')""")
    return rollout


def test_rollout_blocks_changed_manifest(env, pg, rollout_env):
    batch = rollout_env.preview(
        pg, factor="momentum_20", source=1, target=2, actor="tester", owner=None
    )
    args = (pg, batch["rollout_id"], "tester", None)
    rollout_env.action(*args, "approvals", note="复核", confirm=True)
    pg.execute("UPDATE factor_value_manifest SET output_hash='changed'")
    result = rollout_env.action(*args, "commit", confirm=True)
    assert result["items"][0]["skip_reason"] == "ROLLOUT_REVIEW_STALE"
    assert len(_versions(env)) == 1


@pytest.mark.parametrize("atomic", [True, False])
def test_rollout_mixed_gates(env, pg, monkeypatch, rollout_env, atomic):
    rollout = rollout_env
    settings = rollout.policy().model_copy(update={"rollout_allow_atomic": True})
    monkeypatch.setattr(rollout, "get_settings", lambda: settings)
    for name, owner in [("缺区间", None), ("固定", None), ("其他用户", 8), ("隐式", None)]:
        config = {**BASE_DICT, "name": name}
        if name == "缺区间":
            config["backtest"] = {}
        lineage = {
            "factor_versions": {} if name == "隐式" else {"momentum_20": 1},
            "pinned_factors": ["momentum_20"] if name == "固定" else [],
        }
        pg.execute(
            """INSERT INTO strategy_config(name,version,config,lineage,status,owner_id)
               VALUES (%s,1,%s,%s,'active',%s)""",
            (name, Jsonb(config), Jsonb(lineage), owner),
        )
    options = dict(factor="momentum_20", source=1, target=2, actor="tester", owner=None)
    settings.rollout_max_targets = 1
    with pytest.raises(PublishError, match="ROLLOUT_LIMIT"):
        rollout.preview(pg, **options)
    settings.rollout_max_targets = 2
    batch = rollout.preview(pg, **options, mode="all_or_nothing" if atomic else "partial")
    assert batch["n_target"] == 2 and batch["n_ok"] == 1
    assert batch["scope"]["implicit"] == ["隐式"]
    assert {r["reason"] for r in batch["scope"]["excluded"]} == {"PINNED", "CROSS_OWNER"}
    args = (pg, batch["rollout_id"], "tester", None)
    rollout.action(*args, "approvals", note="测试", confirm=True)
    if atomic:
        with pytest.raises(PublishError, match="PROTOCOL_MISSING"):
            rollout.action(*args, "commit", confirm=True)
        assert len(_versions(env)) == 1
    else:
        result = rollout.action(*args, "commit", confirm=True)
        assert result["status"] == "partially_committed"
        assert {item["status"] for item in result["items"]} == {"committed", "skipped"}
        assert len(_versions(env)) == 2
        rollout.action(*args, "rollback", confirm=True)
        assert len(_versions(env)) == 3


@pytest.mark.parametrize("stale", [True, False])
def test_rollout_transaction(env, pg, rollout_env, stale):
    rollout = rollout_env
    batch = rollout.preview(
        pg, factor="momentum_20", source=1, target=2, actor="tester", owner=None
    )
    assert batch["n_ok"] == 1
    assert len(_versions(env)) == 1
    args = (pg, batch["rollout_id"], "tester", None)
    rollout.action(*args, "approvals", note="测试", confirm=True)
    if stale:
        pg.execute("""UPDATE strategy_config SET lineage=lineage || '{"changed":true}'::jsonb""")
        with pytest.raises(PublishError, match="ROLLOUT_ITEM_STALE"):
            rollout.action(*args, "commit", confirm=True)
        assert len(_versions(env)) == 1
        return
    for operation, version in [("commit", 2), ("rollback", 1)]:
        rollout.action(*args, operation, confirm=True)
        config, lineage = pg.execute(
            "SELECT config,lineage FROM strategy_config WHERE status='active'"
        ).fetchone()
        assert canonical_config_hash(config) == BASE_HASH
        assert lineage["factor_versions"] == {"momentum_20": version}
    assert len(_versions(env)) == 3


def test_published_shadow_daily_is_idempotent(env, pg, monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    from quant.research_ai import shadow_daily
    from quant.research_ai.shadow import compare_paper

    result = _publish(env)
    days = [date(2026, 12, 14), date(2026, 12, 15)]
    symbols = ["600000.SH", "600001.SH", "600002.SH"]
    index = pd.MultiIndex.from_product([days, symbols], names=["trade_date", "symbol"])
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": 100.0,
            "industry": "电子",
        },
        index=index,
    )
    bars = meta.reset_index().assign(
        open=10.0, high=11.0, low=9.0, close=[10, 10, 10, 10.5, 10, 9.5]
    )
    panels = {"momentum_20": pd.DataFrame([[3.0, 2.0, 1.0]] * 2, index=days, columns=symbols)}
    backend = SimpleNamespace(
        conn=pg,
        settings=SimpleNamespace(factor_lookback_days=90),
        _build_meta=lambda *a, **kw: meta,
        _load_panels=lambda *a, **kw: panels,
        price_bars=lambda names, start, end: bars[bars.trade_date <= end],
    )
    rule = SimpleNamespace(commission_rate=0.0003, stamp_tax_rate=0.0005)
    monkeypatch.setattr(shadow_daily, "resolve_rule", lambda *a, **kw: rule)
    with pg.transaction(force_rollback=True):
        pg.execute(Path("scripts/migrate_shadow_day.sql").read_text())
        pg.execute(
            "CREATE TEMP TABLE IF NOT EXISTS trade_calendar "
            "(LIKE public.trade_calendar INCLUDING ALL)"
        )
        for day in days:
            pg.execute("INSERT INTO trade_calendar(cal_date,is_open) VALUES (%s,true)", (day,))
            ctx = SimpleNamespace(trade_date=day, symbols=symbols)
            for _ in range(2):
                assert shadow_daily.run_daily(backend, ctx) == {"pairs": 1, "alerts": []}
        data = compare_paper(pg, env["strategy_id"], result.strategy_id, None)
        assert data["method"] == "published_shadow"
        assert len(data["daily"]) == 2
        assert data["daily"][1]["baseline"]["ic"] == pytest.approx(1)
        assert data["daily"][1]["candidate"]["fees"] > 0
        row = data["daily"][1]
        assert row["delta"] == pytest.approx(row["before_fee_delta"] + row["fee_contribution"])
        assert not data["promotion"]["eligible"]


def test_publish_appends_version_and_record(env: dict[str, Any]) -> None:
    result = _publish(env)
    assert result.created is True
    assert result.version == 2
    assert result.previous_version == 1
    assert result.config_hash == CANDIDATE_HASH
    assert result.effective_from == date(2026, 12, 13)
    assert result.approval_mode == "dual"
    versions = _versions(env)
    assert [(row[0], row[1]) for row in versions] == [(1, "retired"), (2, "active")]
    assert versions[1][2] == CANDIDATE_HASH
    records = _publish_records(env)
    assert len(records) == 1
    mode, from_version, to_version, from_hash, to_hash, approval_mode, effective = records[0]
    assert (mode, from_version, to_version) == ("normal", 1, 2)
    assert from_hash == BASE_HASH and to_hash == CANDIDATE_HASH
    assert approval_mode == "dual" and effective == date(2026, 12, 13)
    assert canonical_config_hash(BASE_DICT) == BASE_HASH


def test_publish_is_idempotent(env: dict[str, Any]) -> None:
    first = _publish(env)
    second = _publish(env)
    assert second.created is False
    assert second.publish_id == first.publish_id
    assert second.version == first.version == 2
    assert len(_versions(env)) == 2
    assert len(_publish_records(env)) == 1


def test_baseline_changed_rejected(env: dict[str, Any]) -> None:
    changed = dict(BASE_DICT)
    changed["selection"] = {**BASE_DICT["selection"], "max_weight": 0.5}
    with env["conn"].cursor() as cur:
        cur.execute(
            "UPDATE strategy_config SET config = %s WHERE strategy_id = %s",
            (Jsonb(changed), env["strategy_id"]),
        )
    with pytest.raises(PublishError) as excinfo:
        _publish(env)
    assert excinfo.value.code == "BASELINE_CHANGED"
    assert len(_versions(env)) == 1
    assert _publish_records(env) == []


def test_rebase_applies_diff_and_keeps_version_contiguous(env: dict[str, Any]) -> None:
    changed = dict(BASE_DICT)
    changed["selection"] = {**BASE_DICT["selection"], "max_weight": 0.5}
    with env["conn"].cursor() as cur:
        cur.execute(
            "UPDATE strategy_config SET config = %s WHERE strategy_id = %s",
            (Jsonb(changed), env["strategy_id"]),
        )
    result = _publish(env, mode="rebase")
    assert result.version == 2 and result.mode == "rebase"
    versions = _versions(env)
    assert [row[0] for row in versions] == [1, 2]
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT config FROM strategy_config WHERE strategy_id = %s", (result.strategy_id,)
        )
        config = dict(cur.fetchone()[0])
    assert config["selection"]["top_n"] == 20
    assert config["selection"]["max_weight"] == 0.5
    assert result.config_hash == StrategyConfig.from_dict(config).config_hash


def test_concurrent_publish_single_version(env: dict[str, Any]) -> None:
    factory = env["connect_fn"]

    def run() -> Any:
        with factory() as conn:
            return publish(
                conn,
                snapshot_id=env["snapshot_id"],
                trial_id=env["trial_id"],
                approval_by="bob",
                approval_note="并发发布",
                actor="alice",
                now=NOW,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(run), pool.submit(run)]]
    assert len({item.publish_id for item in results}) == 1
    assert {item.created for item in results} == {True, False}
    assert len(_versions(env)) == 2
    assert len(_publish_records(env)) == 1


def test_rollback_appends_new_version_and_replays_idempotently(env: dict[str, Any]) -> None:
    published = _publish(env)
    assert published.version == 2
    rolled = rollback(
        env["conn"],
        name=BASE.name,
        owner_id=None,
        to_version=1,
        actor="alice",
        approval_by="bob",
        reason="回撤到稳定版本",
        now=NOW,
    )
    assert rolled.created is True
    assert rolled.version == 3
    assert rolled.mode == "rollback"
    with env["conn"].cursor() as cur:
        cur.execute(
            "SELECT lineage->>'config_hash' FROM strategy_config WHERE strategy_id = %s",
            (rolled.strategy_id,),
        )
        assert cur.fetchone()[0] == BASE_HASH
    replay = rollback(
        env["conn"],
        name=BASE.name,
        owner_id=None,
        to_version=1,
        actor="alice",
        approval_by="bob",
        reason="回撤到稳定版本",
        now=NOW,
    )
    assert replay.created is False
    assert replay.publish_id == rolled.publish_id
    assert len(_versions(env)) == 3
    modes = [row[0] for row in _publish_records(env)]
    assert modes == ["normal", "rollback"]


def test_effective_from_keeps_old_config(env: dict[str, Any], tmp_path: Path) -> None:
    from quant.pipeline.backend import DefaultBackend
    from quant.pipeline.daily import PipelineContext

    published = _publish(env)
    old = resolve_effective_config(
        env["conn"], name=BASE.name, owner_id=None, as_of=date(2026, 12, 12)
    )
    new = resolve_effective_config(
        env["conn"], name=BASE.name, owner_id=None, as_of=date(2026, 12, 13)
    )
    assert old.version == 1 and old.config.config_hash == BASE_HASH
    assert new.version == 2 and new.config.config_hash == published.config_hash
    backend = DefaultBackend(env["conn"], tmp_path)
    for day, expected in [(date(2026, 12, 12), old), (date(2026, 12, 13), new)]:
        ctx = PipelineContext(trade_date=day, data_snapshot_date=day)
        configs = backend._configs_for_day(ctx)
        assert backend._configs_for_day(ctx) is configs
        assert {item.name: item.strategy_id for item in configs}[BASE.name] == expected.strategy_id


def test_single_person_requires_confirm_and_marks_degraded(env: dict[str, Any]) -> None:
    with pytest.raises(PublishError) as excinfo:
        _publish(env, actor="alice", approval_by="alice")
    assert excinfo.value.code == "APPROVAL_REQUIRED"
    result = _publish(env, actor="alice", approval_by="alice", confirm=True)
    assert result.approval_mode == "degraded_single"


def test_missing_approval_note_rejected(env: dict[str, Any]) -> None:
    with pytest.raises(PublishError) as excinfo:
        _publish(env, approval_note="  ")
    assert excinfo.value.code == "APPROVAL_REQUIRED"


def test_retired_factor_rejected(env: dict[str, Any]) -> None:
    with env["conn"].cursor() as cur:
        cur.execute(
            "UPDATE factor_version SET status = 'retired' WHERE factor_name = %s", ("momentum_20",)
        )
    with pytest.raises(PublishError) as excinfo:
        _publish(env)
    assert excinfo.value.code == "FACTOR_STATE_CHANGED"
    assert _versions(env) == [(1, "active", BASE_HASH)]


def test_shadow_policy_never_publishes(env: dict[str, Any]) -> None:
    env["conn"].execute(
        "UPDATE research_trial SET action_type='rl_position' WHERE trial_id=%s",
        (env["trial_id"],),
    )
    with pytest.raises(PublishError) as excinfo:
        _publish(env)
    assert excinfo.value.code == "RL_SHADOW_ONLY"
    assert len(_versions(env)) == 1
    assert not _publish_records(env)


def test_missing_artifact_rejected(env: dict[str, Any]) -> None:
    with env["conn"].cursor() as cur:
        cur.execute("DELETE FROM research_artifact WHERE trial_id = %s", (env["trial_id"],))
    with pytest.raises(PublishError) as excinfo:
        _publish(env)
    assert excinfo.value.code == "ARTIFACT_MISSING"
