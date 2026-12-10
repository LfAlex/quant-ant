"""日终锁状态查询与主动释放：僵尸可终止、本进程会话拒绝。"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from quant.api.pipeline_lock import LockReleaseError, lock_status, release_lock
from quant.core.config import get_settings

SCHEMA = "pipeline_lock_test"
TABLE = "pipeline_run"
# 与真实日终锁（0x71706C6E）错开，避免测试干扰运行中的 API
KEY = 0x71706C7F


def _connect() -> psycopg.Connection:
    conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    with conn.cursor() as cur:
        cur.execute(f"SET search_path TO {SCHEMA}")
    return conn


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (f"public.{TABLE}",))
            if cur.fetchone()[0] is None:
                pytest.skip(f"public.{TABLE} 不存在")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            cur.execute(f"CREATE TABLE {SCHEMA}.{TABLE} (LIKE public.{TABLE} INCLUDING ALL)")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture
def conn(pg: psycopg.Connection) -> Iterator[psycopg.Connection]:
    with pg.cursor() as cur:
        cur.execute(f"TRUNCATE {SCHEMA}.{TABLE} RESTART IDENTITY CASCADE")
    connection = _connect()
    try:
        yield connection
    finally:
        connection.close()


def _insert_running(conn: psycopg.Connection, run_id: int = 9001) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {SCHEMA}.{TABLE} "
            "(run_id, trade_date, data_snapshot_date, mode, status, steps) "
            "VALUES (%s, DATE '2026-11-28', DATE '2026-11-28', 'scheduled', 'running', '[]')",
            (run_id,),
        )


@contextlib.contextmanager
def _holding_lock(key: int = KEY) -> Iterator[psycopg.Connection]:
    holder = _connect()
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (key,))
        yield holder
    finally:
        with contextlib.suppress(Exception), holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (key,))
        with contextlib.suppress(Exception):
            holder.close()


def test_lock_status_without_holder_lists_running_runs(conn: psycopg.Connection) -> None:
    _insert_running(conn)
    status = lock_status(conn, key=KEY)
    assert status["held"] is False
    assert status["holder"] is None
    assert [run["run_id"] for run in status["running_runs"]] == [9001]


def test_lock_status_reports_holder(conn: psycopg.Connection) -> None:
    with _holding_lock() as holder:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            pid = cur.fetchone()[0]
        status = lock_status(
            conn, key=KEY, process_started_at=datetime.now(UTC) + timedelta(hours=1)
        )
    assert status["held"] is True
    assert status["holder"]["pid"] == pid
    assert status["holder"]["stale"] is True


def test_release_refuses_holder_from_current_process(conn: psycopg.Connection) -> None:
    with _holding_lock(), pytest.raises(LockReleaseError):
        release_lock(conn, key=KEY, process_started_at=datetime.now(UTC) - timedelta(hours=1))


def test_release_refuses_stale_holder_still_busy(conn: psycopg.Connection) -> None:
    holder = psycopg.connect(get_settings().database_url, connect_timeout=5)
    try:
        with holder.cursor() as cur:
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute("SELECT pg_advisory_lock(%s)", (KEY,))
        assert lock_status(conn, key=KEY)["holder"]["state"] == "idle in transaction"
        with pytest.raises(LockReleaseError):
            release_lock(conn, key=KEY, process_started_at=datetime.now(UTC) + timedelta(hours=1))
    finally:
        with contextlib.suppress(Exception):
            holder.rollback()
        with contextlib.suppress(Exception):
            holder.close()


def test_release_terminates_stale_holder_and_abandons_runs(conn: psycopg.Connection) -> None:
    _insert_running(conn)
    holder = _connect()
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (KEY,))
            cur.execute("SELECT pg_backend_pid()")
            pid = cur.fetchone()[0]
        result = release_lock(
            conn, key=KEY, process_started_at=datetime.now(UTC) + timedelta(hours=1)
        )
    finally:
        with contextlib.suppress(Exception):
            holder.close()

    assert result["terminated"] == [pid]
    assert result["abandoned_runs"] == [9001]
    assert result["released"] is True
    # 终止是异步的，短暂等待锁随会话消失
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not lock_status(conn, key=KEY)["held"]:
            break
        time.sleep(0.05)
    assert lock_status(conn, key=KEY)["held"] is False
    with conn.cursor() as cur:
        cur.execute(f"SELECT status, error FROM {SCHEMA}.{TABLE} WHERE run_id = 9001")
        status, error = cur.fetchone()
    assert status == "failed"
    assert "手动释放日终锁" in error
