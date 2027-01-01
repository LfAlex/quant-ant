"""票 102：因子值物化、回填作业、覆盖门禁与漂移保护。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date

import pandas as pd
import psycopg
import pytest
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.factor.values import (
    BackfillIncomplete,
    BackfillRunning,
    FactorValueError,
    FactorValueExists,
    cancel_backfill,
    coverage,
    factor_value_path,
    get_backfill_job,
    materialize,
    pause_backfill,
    read_panel,
    require_full_coverage,
    resume_backfill,
    run_backfill,
    start_backfill,
)
from quant.lineage import FactorValuesDrift

SCHEMA = "factor_values_test"
TABLES = (
    "trade_calendar",
    "factor_version",
    "factor_value_manifest",
    "factor_backfill_job",
)
DAY1 = date(2024, 1, 2)
DAY2 = date(2024, 1, 3)
DAY3 = date(2024, 1, 4)
DAY4 = date(2024, 1, 5)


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
            "TRUNCATE factor_value_manifest, factor_backfill_job, factor_version, "
            "trade_calendar RESTART IDENTITY CASCADE"
        )
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(DAY1,), (DAY2,), (DAY3,), (DAY4,)],
        )
    _version(pg, 3, "active")
    return pg


def _version(conn: psycopg.Connection, version: int, status: str, name: str = "mom_20") -> None:
    spec = {
        "name": name,
        "category": "tech",
        "func_name": name,
        "display_name": name,
        "description": "",
        "params": {},
        "preprocess": [],
        "metadata": {},
    }
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO factor_version "
            "(factor_name, version, source, spec, dsl_hash, status, created_by) "
            "VALUES (%s, %s, 'manual', %s, %s, %s, 'tester')",
            (name, version, Jsonb(spec), f"hash-v{version}", status),
        )


def _panel(days: list[date], rows: list[list[float]]) -> pd.DataFrame:
    return pd.DataFrame(rows, index=pd.to_datetime(days), columns=["A", "B"])


def _row_count(conn: psycopg.Connection, factor_name: str, version: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM factor_value_manifest WHERE factor_name = %s AND version = %s",
            (factor_name, version),
        )
        return cur.fetchone()[0]


def test_versioned_history_uses_open_days_and_never_falls_back(conn, tmp_path):
    from quant.pipeline.backend import DefaultBackend
    from quant.strategy.config import StrategyConfig

    config = StrategyConfig.from_dict(
        {"name": "版本隔离", "factors": [{"name": "mom_20", "weight": 1.0}]},
        known_factors={"mom_20"},
    )
    backend = DefaultBackend(conn, tmp_path)
    days = [DAY1, DAY2, DAY3, DAY4]
    panel = _panel(days, [[1.0, 2.0]] * len(days))
    for day in days:
        materialize(
            conn, factor_name="mom_20", version=3, trade_date=day, panel=panel, data_dir=tmp_path
        )

    def load():
        return backend._load_panels(
            config, DAY1, date(2024, 1, 7), versions={"mom_20": 3}, historical=True
        )

    assert len(load()["mom_20"]) == 4
    conn.execute("UPDATE factor_value_manifest SET status='drift' WHERE trade_date=%s", (DAY2,))
    with pytest.raises(BackfillIncomplete):
        load()


def test_materialize_roundtrip_and_version_isolation(conn: psycopg.Connection, tmp_path) -> None:
    panel = _panel([DAY1, DAY2], [[1.0, 2.0], [1.5, 2.5]])
    first = materialize(
        conn, factor_name="mom_20", version=3, trade_date=DAY1, panel=panel, data_dir=tmp_path
    )
    materialize(
        conn, factor_name="mom_20", version=3, trade_date=DAY2, panel=panel, data_dir=tmp_path
    )
    wide = read_panel(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY2,
        data_dir=tmp_path,
    )
    assert wide.loc[pd.Timestamp(DAY1), "A"] == pytest.approx(1.0)
    assert wide.loc[pd.Timestamp(DAY2), "B"] == pytest.approx(2.5)

    _version(conn, 4, "active")
    new_panel = _panel([DAY1], [[9.0, 8.0]])
    second = materialize(
        conn, factor_name="mom_20", version=4, trade_date=DAY1, panel=new_panel, data_dir=tmp_path
    )
    assert second != first
    assert _row_count(conn, "mom_20", 3) == 2
    assert _row_count(conn, "mom_20", 4) == 1
    v3_path = factor_value_path(tmp_path, "mom_20", 3, DAY1)
    v4_path = factor_value_path(tmp_path, "mom_20", 4, DAY1)
    assert "v3" in v3_path.parts and "v4" in v4_path.parts
    assert v3_path != v4_path

    old = read_panel(
        conn, factor_name="mom_20", version=3, date_from=DAY1, date_to=DAY1, data_dir=tmp_path
    )
    assert old.loc[pd.Timestamp(DAY1), "A"] == pytest.approx(1.0)


def test_same_hash_idempotent_and_drift_does_not_overwrite(
    conn: psycopg.Connection, tmp_path
) -> None:
    panel = _panel([DAY1], [[1.0, 2.0]])
    first = materialize(
        conn, factor_name="mom_20", version=3, trade_date=DAY1, panel=panel, data_dir=tmp_path
    )
    assert (
        materialize(
            conn, factor_name="mom_20", version=3, trade_date=DAY1, panel=panel, data_dir=tmp_path
        )
        == first
    )
    assert _row_count(conn, "mom_20", 3) == 1

    changed = _panel([DAY1], [[7.0, 8.0]])
    with pytest.raises(FactorValuesDrift) as excinfo:
        materialize(
            conn,
            factor_name="mom_20",
            version=3,
            trade_date=DAY1,
            panel=changed,
            data_dir=tmp_path,
        )
    assert excinfo.value.old_hash == first

    with conn.cursor() as cur:
        cur.execute(
            "SELECT output_hash, status FROM factor_value_manifest "
            "WHERE factor_name = 'mom_20' AND version = 3 AND trade_date = %s",
            (DAY1,),
        )
        assert cur.fetchone() == (first, "drift")
    stored = pd.read_parquet(factor_value_path(tmp_path, "mom_20", 3, DAY1))
    assert stored.set_index("symbol").loc["A", "value"] == pytest.approx(1.0)

    with pytest.raises(FactorValueExists):
        materialize(
            conn,
            factor_name="mom_20",
            version=3,
            trade_date=DAY1,
            panel=_panel([DAY1], [[6.0, 5.0]]),
            data_dir=tmp_path,
        )


def test_start_backfill_guards(conn: psycopg.Connection) -> None:
    _version(conn, 2, "retired")
    job_id = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY4,
        actor="tester",
    )
    job = get_backfill_job(conn, job_id)
    assert job is not None
    assert job["status"] == "queued"
    assert job["progress_total"] == 4

    with pytest.raises(BackfillRunning):
        start_backfill(
            conn,
            factor_name="mom_20",
            version=3,
            date_from=DAY2,
            date_to=DAY3,
            actor="tester",
        )

    with pytest.raises(FactorValueError):
        start_backfill(
            conn,
            factor_name="mom_20",
            version=2,
            date_from=DAY1,
            date_to=DAY4,
            actor="tester",
        )

    with pytest.raises(FactorValueError):
        start_backfill(
            conn,
            factor_name="mom_20",
            version=3,
            date_from=date(2006, 12, 1),
            date_to=DAY4,
            actor="tester",
        )

    with pytest.raises(FactorValueError):
        start_backfill(
            conn,
            factor_name="mom_20",
            version=3,
            date_from=DAY1,
            date_to=DAY4,
            actor="tester",
            today=DAY3,
        )


def test_run_backfill_resumes_and_is_idempotent(conn: psycopg.Connection, tmp_path) -> None:
    panel = _panel([DAY1, DAY2, DAY3, DAY4], [[1, 2], [2, 3], [3, 4], [4, 5]])
    materialize(
        conn, factor_name="mom_20", version=3, trade_date=DAY1, panel=panel, data_dir=tmp_path
    )
    job_id = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY4,
        actor="tester",
    )
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_backfill_job SET status = 'running', progress_done = 1 "
            "WHERE job_id = %s",
            (job_id,),
        )

    calls: list[tuple[date, date]] = []

    def compute(name: str, version: int, start: date, end: date) -> pd.DataFrame:
        calls.append((start, end))
        return panel

    result = run_backfill(conn, job_id, compute=compute, data_dir=tmp_path)
    assert result["status"] == "done"
    assert result["progress_done"] == 4
    assert result["progress_total"] == 4
    assert calls == [(DAY2, DAY4)]
    assert _row_count(conn, "mom_20", 3) == 4

    result = run_backfill(conn, job_id, compute=compute, data_dir=tmp_path)
    assert result["status"] == "done"
    assert len(calls) == 1

    again = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY4,
        actor="tester",
    )
    assert again == job_id


def test_backfill_drift_marks_job_failed(conn: psycopg.Connection, tmp_path) -> None:
    panel = _panel([DAY1, DAY2], [[1, 2], [2, 3]])
    job_id = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY2,
        actor="tester",
    )
    first_run = run_backfill(conn, job_id, compute=lambda *_: panel, data_dir=tmp_path)
    assert first_run["status"] == "done"

    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_backfill_job SET status = 'queued', progress_done = 0 WHERE job_id = %s",
            (job_id,),
        )
    revised = _panel([DAY1, DAY2], [[9, 9], [9, 9]])
    with pytest.raises(FactorValuesDrift):
        run_backfill(conn, job_id, compute=lambda *_: revised, data_dir=tmp_path)
    failed = get_backfill_job(conn, job_id)
    assert failed is not None and failed["status"] == "failed"


def test_coverage_and_release_gate(conn: psycopg.Connection, tmp_path) -> None:
    panel = _panel([DAY1, DAY2, DAY3, DAY4], [[1, 2], [2, 3], [3, 4], [4, 5]])
    for day in (DAY1, DAY3):
        materialize(
            conn, factor_name="mom_20", version=3, trade_date=day, panel=panel, data_dir=tmp_path
        )

    report = coverage(conn, factor_name="mom_20", version=3, date_from=DAY1, date_to=DAY4)
    assert report.expected_days == 4
    assert report.available_days == 2
    assert report.missing_dates == [DAY2, DAY4]
    assert report.coverage == pytest.approx(0.5)

    with pytest.raises(BackfillIncomplete) as excinfo:
        require_full_coverage(
            conn,
            factor_name="mom_20",
            version=3,
            protocol_start=DAY1,
            protocol_end=DAY4,
        )
    assert excinfo.value.detail["missing_count"] == 2

    for day in (DAY2, DAY4):
        materialize(
            conn, factor_name="mom_20", version=3, trade_date=day, panel=panel, data_dir=tmp_path
        )
    full = require_full_coverage(
        conn, factor_name="mom_20", version=3, protocol_start=DAY1, protocol_end=DAY4
    )
    assert full.coverage == pytest.approx(1.0)
    assert full.missing_dates == []


def test_run_backfill_rejects_second_concurrent_job(conn: psycopg.Connection, tmp_path) -> None:
    _version(conn, 1, "active", name="rsi_14")
    first = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY1,
        actor="tester",
    )
    second = start_backfill(
        conn,
        factor_name="rsi_14",
        version=1,
        date_from=DAY1,
        date_to=DAY1,
        actor="tester",
    )
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_backfill_job SET status = 'running' WHERE job_id = %s",
            (first,),
        )
    with pytest.raises(BackfillRunning):
        run_backfill(
            conn,
            second,
            compute=lambda *_: _panel([DAY1], [[1, 2]]),
            data_dir=tmp_path,
        )


def test_pause_resume_cancel(conn: psycopg.Connection, tmp_path) -> None:
    panel = _panel([DAY1], [[1, 2]])
    job_id = start_backfill(
        conn,
        factor_name="mom_20",
        version=3,
        date_from=DAY1,
        date_to=DAY4,
        actor="tester",
    )
    pause_backfill(conn, job_id)
    assert get_backfill_job(conn, job_id)["status"] == "paused"
    result = run_backfill(conn, job_id, compute=lambda *_: panel, data_dir=tmp_path)
    assert result["status"] == "paused"
    assert _row_count(conn, "mom_20", 3) == 0

    resume_backfill(conn, job_id)
    assert get_backfill_job(conn, job_id)["status"] == "queued"
    cancel_backfill(conn, job_id)
    assert get_backfill_job(conn, job_id)["status"] == "cancelled"
    assert run_backfill(conn, job_id, compute=lambda *_: panel, data_dir=tmp_path)["status"] == (
        "cancelled"
    )
