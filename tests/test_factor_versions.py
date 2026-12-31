"""票 101：因子不可变版本、解析优先级与版本化血缘。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest

from quant.core.config import get_settings
from quant.factor.registry import FactorSpec
from quant.factor.versions import (
    FactorPinned,
    FactorVersionImmutable,
    FactorVersionStaging,
    cache_clear,
    ensure_ai_reference_allowed,
    get_factor_version,
    register_factor_version,
    resolve_known_factors,
)
from quant.lineage import (
    FactorLineage,
    FactorValuesDrift,
    get_factor_lineage,
    record_factor_lineage,
)

SCHEMA = "factor_versions_test"
TABLES = ("factor_registry", "factor_version", "factor_lineage")
DAY = date(2024, 1, 2)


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
def conn(pg: psycopg.Connection) -> psycopg.Connection:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE factor_registry, factor_version, factor_lineage RESTART IDENTITY CASCADE"
        )
    cache_clear()
    return pg


def _spec(
    name: str = "mom_20",
    version: int = 1,
    *,
    params: dict | None = None,
    func_name: str = "mom_20",
    display_name: str = "动量20",
) -> FactorSpec:
    return FactorSpec(
        name=name,
        category="tech",
        func_name=func_name,
        display_name=display_name,
        description="20 日动量",
        params=params if params is not None else {"window": 20},
        preprocess=["zscore"],
        version=version,
        metadata={"input_fields": ["close"], "lookback_days": 20},
    )


def test_active_register_deprecates_previous_and_syncs_pointer(
    conn: psycopg.Connection,
) -> None:
    register_factor_version(conn, _spec(version=3), created_by="tester")
    register_factor_version(conn, _spec(version=4, params={"window": 10}), created_by="tester")

    with conn.cursor() as cur:
        cur.execute(
            "SELECT version, status FROM factor_version WHERE factor_name = 'mom_20' "
            "ORDER BY version"
        )
        rows = cur.fetchall()
        cur.execute(
            "SELECT version, params, source_type FROM factor_registry WHERE name = 'mom_20'"
        )
        pointer = cur.fetchone()
    assert rows == [(3, "deprecated"), (4, "active")]
    assert pointer == (4, {"window": 10}, "manual")

    old = get_factor_version(conn, "mom_20", 3)
    new = get_factor_version(conn, "mom_20", 4)
    assert old.status == "deprecated" and old.loadable
    assert new.status == "active" and new.spec["params"] == {"window": 10}


def test_staging_not_resolvable_but_preview_allowed(conn: psycopg.Connection) -> None:
    register_factor_version(conn, _spec(version=3), created_by="tester")
    register_factor_version(
        conn,
        _spec(name="staging_only", version=1),
        source="ai",
        status="staging",
        created_by="ai",
    )

    with pytest.raises(FactorVersionStaging) as excinfo:
        get_factor_version(conn, "staging_only", 1)
    assert excinfo.value.code == "FACTOR_VERSION_STAGING"

    preview = get_factor_version(conn, "staging_only", 1, allow_staging=True)
    assert preview.status == "staging" and not preview.loadable

    active = get_factor_version(conn, "mom_20", 3)
    assert active.status == "active"
    with conn.cursor() as cur:
        cur.execute(
            "SELECT version, status FROM factor_version "
            "WHERE factor_name = 'mom_20' AND version = 3"
        )
        assert cur.fetchone() == (3, "active")

    known = resolve_known_factors(conn)
    assert "mom_20" in known
    assert "staging_only" not in known
    assert "staging_only" in resolve_known_factors(conn, include_staging=True)


def test_definition_immutable_in_place(conn: psycopg.Connection) -> None:
    register_factor_version(conn, _spec(version=4), created_by="tester")
    with pytest.raises(FactorVersionImmutable) as excinfo:
        register_factor_version(conn, _spec(version=4, params={"window": 5}), created_by="tester")
    assert excinfo.value.code == "FACTOR_VERSION_IMMUTABLE"

    stored = get_factor_version(conn, "mom_20", 4)
    assert stored.spec["params"] == {"window": 20}

    # 展示元数据变化不触发不可变保护
    register_factor_version(conn, _spec(version=4, display_name="动量20日"), created_by="tester")
    assert get_factor_version(conn, "mom_20", 4).spec["display_name"] == "动量20日"


def test_lineage_versions_coexist_and_drift_guard(conn: psycopg.Connection) -> None:
    v3 = record_factor_lineage(
        conn,
        FactorLineage(
            factor_name="mom_20",
            factor_version=3,
            data_snapshot_date=DAY,
            output_hash="h3",
        ),
    )
    assert (
        record_factor_lineage(
            conn,
            FactorLineage(
                factor_name="mom_20",
                factor_version=3,
                data_snapshot_date=DAY,
                output_hash="h3",
            ),
        )
        == v3
    )

    v4 = record_factor_lineage(
        conn,
        FactorLineage(
            factor_name="mom_20",
            factor_version=4,
            data_snapshot_date=DAY,
            output_hash="h4",
        ),
    )
    assert v4 != v3

    with pytest.raises(FactorValuesDrift) as excinfo:
        record_factor_lineage(
            conn,
            FactorLineage(
                factor_name="mom_20",
                factor_version=4,
                data_snapshot_date=DAY,
                output_hash="h4-changed",
            ),
        )
    assert excinfo.value.code == "FACTOR_VALUES_DRIFT"
    assert excinfo.value.old_hash == "h4"

    with conn.cursor() as cur:
        cur.execute(
            "SELECT factor_version, output_hash FROM factor_lineage "
            "WHERE factor_name = 'mom_20' AND data_snapshot_date = %s ORDER BY factor_version",
            (DAY,),
        )
        assert cur.fetchall() == [(3, "h3"), (4, "h4")]

    assert get_factor_lineage(conn, "mom_20", DAY, factor_version=3).output_hash == "h3"
    assert get_factor_lineage(conn, "mom_20", DAY).factor_version == 4


def test_pin_blocks_ai_new_reference_only(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO factor_registry "
            "(name, category, func_name, version, status, pinned) "
            "VALUES ('mom_20', 'tech', 'mom_20', 3, 'active', true)"
        )

    with pytest.raises(FactorPinned) as excinfo:
        ensure_ai_reference_allowed(conn, ["mom_20", "other"])
    assert excinfo.value.detail["pinned"] == ["mom_20"]

    ensure_ai_reference_allowed(conn, ["mom_20"], existing_versions={"mom_20": 3})
    ensure_ai_reference_allowed(conn, ["mom_20"], source_type="manual")


def test_cache_clear_after_registration(conn: psycopg.Connection) -> None:
    known = resolve_known_factors(conn)
    assert "fresh_factor" not in known

    register_factor_version(
        conn,
        _spec(name="fresh_factor", version=1),
        source="ai",
        status="active",
        created_by="ai",
    )
    assert "fresh_factor" in resolve_known_factors(conn)
