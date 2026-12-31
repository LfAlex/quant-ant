"""票 100：研究快照幂等、换版只读、缺因子/缺指纹与锁箱边界。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.data.fingerprint import update_fingerprints
from quant.research_ai.snapshot import SnapshotError, create_snapshot, get_snapshot

SCHEMA = "research_snapshot_test"
TABLES = (
    "strategy_config",
    "factor_registry",
    "market_rule_version",
    "research_campaign",
    "research_snapshot",
    "trade_calendar",
    "daily_valuation",
    "financial_report",
    "corporate_event",
    "sw_industry_map",
    "data_fingerprint",
    "data_fingerprint_revision",
)
DAY1 = date(2024, 1, 2)
DAY2 = date(2024, 1, 3)
DAY4 = date(2024, 1, 4)
DAY5 = date(2024, 1, 5)
CONFIG = {
    "name": "红利低波",
    "factors": [
        {"name": "mom_20", "weight": 0.6, "pre": []},
        {"name": "quality_roe", "weight": 0.4, "pre": []},
    ],
}
PROTOCOL = {
    "research_window": [DAY1.isoformat(), DAY2.isoformat()],
    "select_window": [DAY4.isoformat(), DAY5.isoformat()],
    "fee_multiplier_stress": 1.5,
    "min_coverage": 0.85,
    "max_correlation": 0.7,
    "seed": 42,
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
def seeded(pg: psycopg.Connection, tmp_path: Path) -> dict[str, object]:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE strategy_config, factor_registry, research_campaign, "
            "research_snapshot, trade_calendar, daily_valuation, financial_report, "
            "corporate_event, sw_industry_map, data_fingerprint, "
            "data_fingerprint_revision, market_rule_version RESTART IDENTITY CASCADE"
        )
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(DAY1,), (DAY2,), (DAY4,), (DAY5,)],
        )
        cur.executemany(
            "INSERT INTO factor_registry (name, category, func_name, version, status) "
            "VALUES (%s, 'tech', %s, %s, 'active')",
            [("mom_20", "mom_20", 3), ("quality_roe", "quality_roe", 2)],
        )
        cur.execute("INSERT INTO market_rule_version SELECT * FROM public.market_rule_version")
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES (%s, 1, %s, %s, 'active', NULL) RETURNING strategy_id",
            (
                "红利低波",
                Jsonb(CONFIG),
                Jsonb({"config_hash": "hash-v1"}),
            ),
        )
        strategy_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO research_campaign "
            "(name, goal, base_strategy_id, base_version, base_config_hash, protocol, "
            "protocol_hash, created_by) "
            "VALUES ('低波增强', '测试', %s, 1, 'hash-v1', %s, 'proto', 'tester') "
            "RETURNING campaign_id",
            (strategy_id, Jsonb(PROTOCOL)),
        )
        campaign_id = cur.fetchone()[0]
    update_fingerprints(pg, tmp_path, DAY1, DAY5, protocol_start=DAY1)
    return {"conn": pg, "campaign_id": campaign_id, "strategy_id": strategy_id}


def _create(seeded: dict[str, object], **overrides: object):
    protocol = {**PROTOCOL, **overrides}
    return create_snapshot(
        seeded["conn"],  # type: ignore[arg-type]
        campaign_id=int(seeded["campaign_id"]),  # type: ignore[arg-type]
        strategy_name="红利低波",
        owner_id=None,
        protocol=protocol,
        created_by="tester",
    )


def test_same_content_is_idempotent(seeded: dict[str, object]) -> None:
    first = _create(seeded)
    second = _create(seeded)
    assert second.snapshot_id == first.snapshot_id
    assert second.content_hash == first.content_hash
    conn = seeded["conn"]
    with conn.cursor() as cur:  # type: ignore[union-attr]
        cur.execute("SELECT count(*) FROM research_snapshot")
        assert cur.fetchone()[0] == 1


def test_new_strategy_version_creates_new_snapshot_and_keeps_old(
    seeded: dict[str, object],
) -> None:
    conn = seeded["conn"]
    old = _create(seeded)
    with conn.cursor() as cur:  # type: ignore[union-attr]
        cur.execute("UPDATE strategy_config SET status = 'archived' WHERE version = 1")
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status, owner_id) "
            "VALUES ('红利低波', 2, %s, %s, 'active', NULL)",
            (Jsonb(CONFIG), Jsonb({"config_hash": "hash-v2"})),
        )
    new = _create(seeded)
    assert new.snapshot_id != old.snapshot_id
    assert new.strategy_version == 2
    assert new.config_hash == "hash-v2"

    preserved = get_snapshot(conn, old.snapshot_id)  # type: ignore[arg-type]
    assert preserved.ref.config_hash == "hash-v1"
    assert preserved.ref.strategy_version == 1
    assert preserved.ref.content_hash == old.content_hash


def test_missing_factor_lists_names(seeded: dict[str, object]) -> None:
    conn = seeded["conn"]
    with conn.cursor() as cur:  # type: ignore[union-attr]
        cur.execute(
            "UPDATE strategy_config SET config = %s WHERE version = 1",
            (
                Jsonb(
                    {
                        "name": "红利低波",
                        "factors": [
                            {"name": "mom_20", "weight": 0.5, "pre": []},
                            {"name": "not_registered", "weight": 0.5, "pre": []},
                        ],
                    }
                ),
            ),
        )
    with pytest.raises(SnapshotError) as excinfo:
        _create(seeded)
    assert excinfo.value.code == "FACTOR_NOT_FOUND"
    assert excinfo.value.detail["missing"] == ["not_registered"]


def test_missing_fingerprint_reports_scope_and_days(seeded: dict[str, object]) -> None:
    conn = seeded["conn"]
    with conn.cursor() as cur:  # type: ignore[union-attr]
        cur.execute(
            "DELETE FROM data_fingerprint "
            "WHERE scope = 'daily_valuation' AND fingerprint_date = %s",
            (DAY2,),
        )
    with pytest.raises(SnapshotError) as excinfo:
        _create(seeded)
    assert excinfo.value.code == "FINGERPRINT_INCOMPLETE"
    items = excinfo.value.detail["items"]
    assert items[0]["scope"] == "daily_valuation"
    assert DAY2.isoformat() in items[0]["missing"]


def test_lockbox_overlap_is_rejected(seeded: dict[str, object]) -> None:
    protocol = {
        **PROTOCOL,
        "research_window": [DAY1.isoformat(), DAY2.isoformat()],
        "select_window": [DAY4.isoformat(), DAY4.isoformat()],
        "lockbox_window": [DAY5.isoformat(), "2024-01-31"],
    }
    with pytest.raises(SnapshotError) as excinfo:
        create_snapshot(
            seeded["conn"],  # type: ignore[arg-type]
            campaign_id=int(seeded["campaign_id"]),  # type: ignore[arg-type]
            strategy_name="红利低波",
            owner_id=None,
            protocol=protocol,
            created_by="tester",
        )
    assert excinfo.value.code == "LOCKBOX_OVERLAP"
    assert excinfo.value.detail["lockbox_start"] == DAY5.isoformat()


def test_snapshot_restores_baseline_and_factor_versions(seeded: dict[str, object]) -> None:
    ref = _create(seeded)
    snapshot = get_snapshot(seeded["conn"], ref.snapshot_id)  # type: ignore[arg-type]
    assert snapshot.ref.config_hash == "hash-v1"
    assert snapshot.ref.factor_versions == {"mom_20": 3, "quality_roe": 2}
    assert snapshot.config["name"] == "红利低波"
    assert snapshot.protocol["seed"] == 42
    assert len(snapshot.ref.data_fingerprint) == 64
    assert len(snapshot.ref.rule_set_hash) == 64


def test_invalid_protocol_is_rejected(seeded: dict[str, object]) -> None:
    with pytest.raises(SnapshotError) as excinfo:
        _create(seeded, seed=True)
    assert excinfo.value.code == "PROTOCOL_INVALID"
    assert excinfo.value.detail["field"] == "seed"
