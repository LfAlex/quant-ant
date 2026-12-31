"""票 99：数据指纹台账、修订检测与区间缺口。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pandas as pd
import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.fingerprint import (
    FINGERPRINT_SCOPES,
    FingerprintGapError,
    fingerprint_range,
    update_fingerprints,
)
from quant.data.store import DAILY_COLUMNS, store_daily
from quant.tasks import ingest

SCHEMA = "data_fingerprint_test"
TABLES = (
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
SYMBOL = "000001.SZ"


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
def seeded(pg: psycopg.Connection, tmp_path: Path) -> tuple[psycopg.Connection, Path]:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE trade_calendar, daily_valuation, financial_report, "
            "corporate_event, sw_industry_map, data_fingerprint, "
            "data_fingerprint_revision RESTART IDENTITY"
        )
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(DAY1,), (DAY2,)],
        )
        cur.execute(
            "INSERT INTO daily_valuation (symbol, trade_date, pe_ttm, pb, source) "
            "VALUES (%s, %s, 12.5, 1.2, 'test')",
            (SYMBOL, DAY1),
        )
    _write_bar(tmp_path, DAY1, close=10.0)
    _write_bar(tmp_path, DAY2, close=10.5)
    return pg, tmp_path


def _write_bar(root: Path, day: date, *, close: float) -> None:
    frame = pd.DataFrame(
        [
            {
                "date": day,
                "open": close - 0.2,
                "high": close + 0.3,
                "low": close - 0.4,
                "close": close,
                "volume": 1000,
                "amount": 10000.0,
                "turnover_rate": 0.01,
                "amplitude": 0.07,
                "pct_change": 0.01,
                "change": 0.1,
                "tradestatus": 1,
                "isST": 0,
            }
        ],
        columns=DAILY_COLUMNS,
    )
    store_daily(root, SYMBOL, frame)


def test_fingerprints_cover_all_scopes_and_are_stable(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    conn, root = seeded
    first = update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    assert first["status"] == "ok"
    assert first["days"] == 2
    assert first["written"] == len(FINGERPRINT_SCOPES) * 2
    assert first["revisions"] == []

    with conn.cursor() as cur:
        cur.execute("SELECT scope, count(*) FROM data_fingerprint GROUP BY scope")
        assert dict(cur.fetchall()) == {scope: 2 for scope in FINGERPRINT_SCOPES}

    second = update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    assert second["revisions"] == []
    assert all(item["row_count"] >= 0 for item in fingerprint_range(conn, "daily_bars", DAY1, DAY2))


def test_bar_revision_keeps_old_hash_in_revision_log(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    conn, root = seeded
    update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content_hash FROM data_fingerprint "
            "WHERE scope = 'daily_bars' AND fingerprint_date = %s",
            (DAY2,),
        )
        old_hash = cur.fetchone()[0]

    _write_bar(root, DAY2, close=11.0)
    result = update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    assert len(result["revisions"]) == 1
    revision = result["revisions"][0]
    assert revision["scope"] == "daily_bars"
    assert revision["fingerprint_date"] == DAY2
    assert revision["old_hash"] == old_hash
    assert revision["new_hash"] != old_hash
    assert revision["detail"]["row_delta"] == 0

    with conn.cursor() as cur:
        cur.execute(
            "SELECT content_hash FROM data_fingerprint "
            "WHERE scope = 'daily_bars' AND fingerprint_date = %s",
            (DAY2,),
        )
        assert cur.fetchone()[0] == revision["new_hash"]
        cur.execute(
            "SELECT old_hash, new_hash, row_delta FROM data_fingerprint_revision "
            "WHERE scope = 'daily_bars' AND fingerprint_date = %s",
            (DAY2,),
        )
        rows = cur.fetchall()
    assert rows == [(old_hash, revision["new_hash"], 0)]


def test_fingerprint_range_reports_missing_trade_day(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    conn, root = seeded
    update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM data_fingerprint "
            "WHERE scope = 'daily_valuation' AND fingerprint_date = %s",
            (DAY1,),
        )
    with pytest.raises(FingerprintGapError) as excinfo:
        fingerprint_range(conn, "daily_valuation", DAY1, DAY2)
    assert excinfo.value.missing == [DAY1]
    assert DAY1.isoformat() in str(excinfo.value)


def test_baseline_backfills_to_protocol_start(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    conn, root = seeded
    update_fingerprints(conn, root, DAY1, DAY2, protocol_start=DAY1)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM data_fingerprint")
    result = update_fingerprints(conn, root, DAY2, DAY2, protocol_start=DAY1)
    assert result["days"] == 1
    with conn.cursor() as cur:
        cur.execute(
            "SELECT min(fingerprint_date), max(fingerprint_date), count(*) "
            "FROM data_fingerprint WHERE scope = 'daily_bars'"
        )
        assert cur.fetchone() == (DAY1, DAY2, 2)


def test_task_entry_writes_fingerprints(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    _conn, root = seeded

    class FakeTask:
        def __init__(self) -> None:
            self.logs: list[tuple[str, str]] = []

        def log(self, _task_id: int, level: str, message: str) -> None:
            self.logs.append((level, message))

    factory = _connect_with_search_path(get_settings().database_url)
    service = FakeTask()
    detail = ingest._record_fingerprints(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=factory,
        data_dir=root,
        start=DAY1,
        end=DAY2,
    )
    assert detail["status"] == "ok"
    assert detail["written"] == len(FINGERPRINT_SCOPES) * 2
    assert detail["revisions"] == []
    assert any("完成" in message for level, message in service.logs if level == "info")


def test_task_fingerprint_failure_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeTask:
        def __init__(self) -> None:
            self.logs: list[tuple[str, str]] = []

        def log(self, _task_id: int, level: str, message: str) -> None:
            self.logs.append((level, message))

    class FakeConn:
        def close(self) -> None:
            pass

    def boom(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise RuntimeError("fingerprint boom")

    monkeypatch.setattr(ingest, "record_daily_fingerprints", boom)
    service = FakeTask()
    detail = ingest._record_fingerprints(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=FakeConn,  # type: ignore[arg-type]
        data_dir=Path("/tmp/not-used"),
        start=DAY1,
        end=DAY2,
    )
    assert detail == {"status": "degraded", "error": "RuntimeError: fingerprint boom"}
    assert any(level == "warning" and "降级" in message for level, message in service.logs)
