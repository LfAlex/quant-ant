"""票 67 回归：股票池与时间窗接缝。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg
import pytest

from quant.core.config import get_settings
from quant.data.social.pool import resolve_symbol_pool
from scripts.ingest_social import within_window

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA = "ticket67_pool_test"
BIZ_DATE = date(2026, 11, 27)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in ("watchlist_group", "watchlist_item", "strategy_signal", "stock"):
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在")
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
            cur.execute("TRUNCATE watchlist_item, watchlist_group, strategy_signal")
            cur.execute("INSERT INTO watchlist_group (group_id, name) VALUES (999, 'test')")
            cur.execute("INSERT INTO watchlist_item (symbol, group_id) VALUES ('000001.SZ', 999)")
            cur.execute(
                "INSERT INTO strategy_signal (trade_date, symbol) VALUES (%s, '600519.SH')",
                (BIZ_DATE,),
            )
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


def test_window_rejects_night_hours() -> None:
    assert within_window(datetime(2026, 11, 27, 15, 0, tzinfo=SHANGHAI), "08:00-23:30")
    assert not within_window(datetime(2026, 11, 27, 2, 0, tzinfo=SHANGHAI), "08:00-23:30")
    assert not within_window(datetime(2026, 11, 27, 23, 59, tzinfo=SHANGHAI), "08:00-23:30")
    assert within_window(datetime(2026, 11, 27, 2, 0, tzinfo=SHANGHAI), "invalid")


def test_pool_prioritizes_watchlist_and_signals(pg: psycopg.Connection) -> None:
    # data_dir=None → 跳过成交额来源，只验证优先级与去重
    pool = resolve_symbol_pool(pg, BIZ_DATE, limit=5, data_dir=None)
    assert pool[:2] == ["000001.SZ", "600519.SH"]
    assert len(pool) == len(set(pool))
    assert len(pool) <= 5


def test_pool_respects_limit(pg: psycopg.Connection) -> None:
    pool = resolve_symbol_pool(pg, BIZ_DATE, limit=1, data_dir=None)
    assert pool == ["000001.SZ"]
