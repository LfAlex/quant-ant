"""票 103：基线解析、patch、补全审计、字段权限/冻结区与跨字段校验。"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.research_ai.resolver import (
    PatchOp,
    ResolverError,
    apply_weight_deltas,
    resolve_baseline,
    resolve_config,
)
from quant.strategy.config import StrategyConfig

SCHEMA = "resolver_test"
KNOWN = frozenset({"mom_20", "quality_roe", "rsi_14"})
BASE_CONFIG: dict[str, Any] = {
    "name": "动量红利",
    "factors": [
        {"name": "mom_20", "weight": 0.6, "pre": []},
        {"name": "quality_roe", "weight": 0.4, "pre": []},
    ],
    "exit_rules": {"stop_loss": 0.08, "take_profit_r": 2.0},
}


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
            cur.execute("SELECT to_regclass('public.strategy_config')")
            if cur.fetchone()[0] is None:
                pytest.skip("public.strategy_config 不存在，先跑迁移脚本")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            cur.execute(
                f"CREATE TABLE {SCHEMA}.strategy_config (LIKE public.strategy_config INCLUDING ALL)"
            )
            # 同名多 active 的正常库有唯一索引；测试要构造数据异常，先移除。
            cur.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = %s AND tablename = "
                "'strategy_config' AND indexdef LIKE '%%active%%'",
                (SCHEMA,),
            )
            for (index_name,) in cur.fetchall():
                cur.execute(f'DROP INDEX {SCHEMA}."{index_name}"')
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
def conn(pg: psycopg.Connection) -> psycopg.Connection:
    with pg.cursor() as cur:
        cur.execute("TRUNCATE strategy_config RESTART IDENTITY CASCADE")
    return pg


def _config(name: str = "动量红利", **overrides: Any) -> StrategyConfig:
    data = {**BASE_CONFIG, "name": name, **overrides}
    return StrategyConfig.from_dict(data, known_factors=KNOWN)


def _insert(
    conn: psycopg.Connection,
    *,
    name: str = "动量红利",
    version: int = 1,
    status: str = "active",
    owner_id: int | None = 1,
    config: dict[str, Any] | None = None,
    lineage_hash: str | None = None,
    schema_version: int = 1,
) -> tuple[int, str]:
    payload = config or {**BASE_CONFIG, "name": name}
    normalized = StrategyConfig.from_dict(payload, known_factors=KNOWN)
    lineage = {"config_hash": lineage_hash or normalized.config_hash}
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config "
            "(name, version, config, lineage, status, owner_id, config_schema_version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING strategy_id",
            (name, version, Jsonb(payload), Jsonb(lineage), status, owner_id, schema_version),
        )
        return cur.fetchone()[0], normalized.config_hash


def _ops(*items: tuple[Any, ...]) -> list[PatchOp]:
    patches: list[PatchOp] = []
    for item in items:
        if len(item) == 2:
            op, path = item
            value = None
        else:
            op, path, value = item
        patches.append(PatchOp(op, path, value))
    return patches


def _expect(code: str, func, *args, **kwargs) -> ResolverError:
    with pytest.raises(ResolverError) as excinfo:
        func(*args, **kwargs)
    assert excinfo.value.code == code
    return excinfo.value


# ---------------------------------------------------------------- baseline


def test_baseline_resolution_errors(conn: psycopg.Connection) -> None:
    strategy_id, base_hash = _insert(conn, name="动量红利", version=1, status="active")
    _insert(conn, name="动量红利", version=2, status="draft", config={**BASE_CONFIG})
    _insert(conn, name="他人策略", owner_id=2)
    _insert(conn, name="双活", version=1, status="active")
    _insert(conn, name="双活", version=2, status="active")
    _insert(conn, name="新schema", version=1, schema_version=2)

    baseline = resolve_baseline(conn, name="动量红利", owner_id=1)
    assert baseline.strategy_id == strategy_id
    assert baseline.version == 1
    assert baseline.status == "active"
    assert baseline.config_hash == base_hash

    draft = resolve_baseline(conn, name="动量红利", owner_id=1, version=2)
    assert draft.status == "draft"

    _expect(
        "BASELINE_NOT_FOUND", resolve_baseline, conn, name="动量红利", owner_id=1, version=9
    ).detail["available"]
    _expect("BASELINE_FORBIDDEN", resolve_baseline, conn, name="他人策略", owner_id=1)
    _expect("BASELINE_AMBIGUOUS", resolve_baseline, conn, name="双活", owner_id=1)
    _expect("BASELINE_NOT_FOUND", resolve_baseline, conn, name="不存在", owner_id=1)
    _expect(
        "BASELINE_STALE",
        resolve_baseline,
        conn,
        name="动量红利",
        owner_id=1,
        expected_hash="deadbeef",
    )
    _expect(
        "BASELINE_CHANGED",
        resolve_baseline,
        conn,
        name="动量红利",
        owner_id=1,
        base_config_hash="deadbeef",
    )
    _expect(
        "CONFIG_SCHEMA_UNSUPPORTED",
        resolve_baseline,
        conn,
        name="新schema",
        owner_id=1,
    )

    # 没有 active 的只有 draft：缺省解析必须报 NOT_FOUND，不猜版本。
    _insert(conn, name="草稿策略", status="draft")
    _expect("BASELINE_NOT_FOUND", resolve_baseline, conn, name="草稿策略", owner_id=1)


def test_baseline_lineage_hash_detects_tamper_and_backfills(
    conn: psycopg.Connection,
) -> None:
    _insert(conn, name="动量红利", lineage_hash="tampered")
    _expect("BASELINE_CHANGED", resolve_baseline, conn, name="动量红利", owner_id=1)

    with conn.cursor() as cur:
        cur.execute("DELETE FROM strategy_config")
    _, expected = _insert(conn, name="动量红利", lineage_hash="")
    # 空 hash 视为未登记，解析时回填而不是拒绝。
    with conn.cursor() as cur:
        cur.execute("UPDATE strategy_config SET lineage = '{}'::jsonb")
    baseline = resolve_baseline(conn, name="动量红利", owner_id=1)
    assert baseline.config_hash == expected
    with conn.cursor() as cur:
        cur.execute("SELECT lineage->>'config_hash' FROM strategy_config")
        assert cur.fetchone()[0] == expected


# ---------------------------------------------------------------- patch 语义


def test_unset_vs_set_null_and_default_audit(conn: psycopg.Connection) -> None:
    base = _config()
    resolved = resolve_config(
        base,
        _ops(
            ("set", "selection.top_n", 40),
            ("set", "filters.mktcap", [20, 200]),
            ("unset", "selection.ic_lookback_days"),
        ),
        known_factors=KNOWN,
    )
    assert resolved.config.selection.top_n == 40
    assert resolved.config.filters.mktcap == (20.0, 200.0)
    assert resolved.config.selection.ic_lookback_days == 60
    assert resolved.defaulted_fields == ("selection.ic_lookback_days",)
    assert resolved.removed_fields == ("selection.ic_lookback_days",)
    assert resolved.warnings[0]["code"] == "DEFAULTED_FIELDS"
    assert resolved.to_dict()["config"]["selection"]["ic_lookback_days"] == 60

    # unset 有默认值的字段 → 默认回填并回显；set null 同字段 → 非法值。
    unset = resolve_config(
        base,
        _ops(("set", "selection.top_n", 40), ("unset", "portfolio.risk_aversion")),
        known_factors=KNOWN,
    )
    assert unset.config.portfolio.risk_aversion == 1.0
    assert "portfolio.risk_aversion" in unset.defaulted_fields
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40), ("set", "portfolio.risk_aversion", None)),
        known_factors=KNOWN,
    )

    # 同一语义（mktcap=None）在审计上可区分：unset 记 removed，set null 记 applied。
    null_patch = resolve_config(
        base,
        _ops(("set", "filters.mktcap", None), ("set", "selection.top_n", 40)),
        known_factors=KNOWN,
    )
    unset_patch = resolve_config(
        base,
        _ops(
            ("set", "filters.mktcap", [10, 100]),
            ("unset", "filters.mktcap"),
            ("set", "selection.top_n", 40),
        ),
        known_factors=KNOWN,
    )
    assert null_patch.config.filters.mktcap is None
    assert unset_patch.config.filters.mktcap is None
    assert unset_patch.removed_fields == ("filters.mktcap",)
    assert null_patch.removed_fields == ()
    assert null_patch.applied_ops[0] == {
        "op": "set",
        "path": "filters.mktcap",
        "value": None,
    }


def test_frozen_forbidden_and_tighten_only(conn: psycopg.Connection) -> None:
    base = _config()
    for path in ("backtest.fee", "backtest.start", "universe", "degraded"):
        _expect(
            "FIELD_FROZEN",
            resolve_config,
            base,
            _ops(("set", path, 0.5)),
            known_factors=KNOWN,
        )
    for path in ("name", "auto_grade", "style"):
        _expect(
            "FIELD_FORBIDDEN",
            resolve_config,
            base,
            _ops(("set", path, "x")),
            known_factors=KNOWN,
        )
    _expect(
        "FIELD_FORBIDDEN",
        resolve_config,
        base,
        _ops(("set", "risk.max_daily_drawdown", 0.05)),
        known_factors=KNOWN,
    )
    tight_base = _config(portfolio={"max_weight": 0.2})
    _expect(
        "FIELD_FORBIDDEN",
        resolve_config,
        tight_base,
        _ops(("set", "portfolio.max_weight", 0.5), ("set", "selection.top_n", 40)),
        known_factors=KNOWN,
    )

    tightened = resolve_config(
        tight_base,
        _ops(
            ("set", "risk.max_daily_drawdown", 0.01),
            ("set", "portfolio.max_weight", 0.1),
            ("set", "selection.top_n", 40),
        ),
        known_factors=KNOWN,
    )
    assert tightened.config.risk.max_daily_drawdown == 0.01
    assert tightened.config.portfolio.max_weight == 0.1


def test_weight_deltas_normalize_and_report_collateral(conn: psycopg.Connection) -> None:
    base = _config()
    resolved = resolve_config(
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        weight_deltas={"mom_20": 0.1},
    )
    weights = {item.name: item.weight for item in resolved.config.factors}
    assert weights["mom_20"] == pytest.approx(0.7 / 1.1)
    assert weights["quality_roe"] == pytest.approx(0.4 / 1.1)
    assert math.isclose(sum(weights.values()), 1.0, abs_tol=1e-9)
    assert resolved.normalized_fields["mom_20"]["before"] == pytest.approx(0.6)
    assert resolved.normalized_fields["mom_20"]["after"] == pytest.approx(0.7 / 1.1)
    assert resolved.collateral_changes["quality_roe"]["after"] == pytest.approx(0.4 / 1.1)

    _expect(
        "FACTOR_NOT_IN_CONFIG",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        weight_deltas={"not_in_config": 0.1},
    )
    _expect(
        "WEIGHT_NON_POSITIVE",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        weight_deltas={"mom_20": -0.6},
    )
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        weight_deltas={"mom_20": float("nan")},
    )


def test_apply_weight_deltas_direct() -> None:
    result = apply_weight_deltas(
        [{"name": "a", "weight": 0.5}, {"name": "b", "weight": 0.5}],
        {"a": 0.5},
    )
    assert [item.weight for item in result.factors] == pytest.approx([2 / 3, 1 / 3])
    assert result.normalized_fields["a"]["before"] == pytest.approx(0.5)
    assert result.normalized_fields["a"]["after"] == pytest.approx(2 / 3)
    assert result.collateral_changes["b"]["before"] == pytest.approx(0.5)
    assert result.collateral_changes["b"]["after"] == pytest.approx(1 / 3)


def test_schema_errors_map_to_codes(conn: psycopg.Connection) -> None:
    base = _config()
    _expect(
        "UNKNOWN_FIELD",
        resolve_config,
        base,
        _ops(("set", "selection.nope", 1)),
        known_factors=KNOWN,
    )
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 0)),
        known_factors=KNOWN,
    )
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "selection.weighting", "weird")),
        known_factors=KNOWN,
    )
    _expect(
        "FACTOR_NOT_FOUND",
        resolve_config,
        base,
        _ops(("set", "factors", [{"name": "not_real", "weight": 1.0}])),
        known_factors=KNOWN,
    )
    _expect(
        "WEIGHT_SUM_INVALID",
        resolve_config,
        base,
        _ops(("set", "factors", [{"name": "mom_20", "weight": 0.5}])),
        known_factors=KNOWN,
    )
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(
            (
                "set",
                "factors",
                [
                    {"name": "mom_20", "weight": 0.5},
                    {"name": "mom_20", "weight": 0.5},
                ],
            )
        ),
        known_factors=KNOWN,
    )
    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "filters.board", ["主板", "火星板"])),
        known_factors=KNOWN,
    )


def test_required_explicit_and_cross_field(conn: psycopg.Connection) -> None:
    base = _config()
    _expect(
        "EXIT_RULE_MISSING",
        resolve_config,
        base,
        _ops(("unset", "exit_rules.stop_loss"), ("unset", "exit_rules.take_profit_r")),
        known_factors=KNOWN,
    )
    _expect(
        "EXIT_RULE_CONFLICT",
        resolve_config,
        base,
        _ops(("unset", "exit_rules.stop_loss")),
        known_factors=KNOWN,
    )

    no_exit = _config()
    no_exit_dict = no_exit.to_dict()
    no_exit_dict.pop("exit_rules", None)
    no_exit_base = StrategyConfig.from_dict(no_exit_dict, known_factors=KNOWN)
    error = _expect(
        "REQUIRED_FIELD_MISSING",
        resolve_config,
        no_exit_base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
    )
    assert error.detail["fields"] == ["exit_rules"]

    _expect(
        "INVALID_VALUE",
        resolve_config,
        base,
        _ops(("set", "confirm.open_gap_bounds", [0.1, -0.1])),
        known_factors=KNOWN,
    )
    _expect(
        "REQUIRED_FIELD_MISSING",
        resolve_config,
        base,
        _ops(("set", "factors", [])),
        known_factors=KNOWN,
    )


class _FakeReport:
    def __init__(self, verdict: str) -> None:
        self.verdict = verdict

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict}


def test_threshold_feasibility_gate(conn: psycopg.Connection) -> None:
    base = _config()
    error = _expect(
        "THRESHOLD_INFEASIBLE",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        feasibility=lambda config: _FakeReport("threshold_infeasible"),
    )
    assert error.detail["report"]["verdict"] == "threshold_infeasible"

    resolved = resolve_config(
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        feasibility=lambda config: _FakeReport("data_unavailable"),
    )
    assert any(item["code"] == "DATA_UNAVAILABLE" for item in resolved.warnings)


def test_noop_schema_version_and_envelope(conn: psycopg.Connection) -> None:
    base = _config()
    _expect("NOOP_PATCH", resolve_config, base, (), known_factors=KNOWN)
    _expect(
        "NOOP_PATCH",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 30)),
        known_factors=KNOWN,
    )
    _expect(
        "CONFIG_SCHEMA_UNSUPPORTED",
        resolve_config,
        base,
        _ops(("set", "selection.top_n", 40)),
        known_factors=KNOWN,
        schema_version=2,
    )

    resolved = resolve_config(base, _ops(("set", "selection.top_n", 40)), known_factors=KNOWN)
    payload = resolved.to_dict()
    assert payload["config_hash"] == resolved.config_hash == resolved.config.config_hash
    assert payload["config_schema_version"] == 1
    assert payload["applied_ops"] == [{"op": "set", "path": "selection.top_n", "value": 40}]
    assert payload["config"]["selection"]["top_n"] == 40
