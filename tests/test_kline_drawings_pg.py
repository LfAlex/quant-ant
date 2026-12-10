from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest

from quant.api.repository import NotFound, PgRepository
from quant.core.config import get_settings

SCHEMA = "kline_drawing_test"
TABLES = ("kline_training_session", "kline_training_action", "kline_drawing")

DRAWINGS = [
    {
        "name": "straightLine",
        "points": [
            {"timestamp": 1700000000000, "value": 10.5},
            {"timestamp": 1700100000000, "value": 11.2},
        ],
    },
    {"name": "horizontalStraightLine", "points": [{"timestamp": 1700000000000, "value": 10.1}]},
]


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - PG 不可用时明确跳过集成测试
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先执行画线迁移")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(pg: psycopg.Connection) -> Iterator[None]:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE "
            + ", ".join(f"{SCHEMA}.{table}" for table in TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        cur.execute(
            f"""
            INSERT INTO {SCHEMA}.kline_training_session
                (session_id, owner_key, snapshot, config, current_index, cash)
            VALUES
                ('11111111-1111-1111-1111-111111111111', '7',
                 '{{"version": 2, "symbol": "600000.SH", "period": "day",
                   "bars": [{{"date": "2024-01-02", "open": 10, "high": 11,
                             "low": 9, "close": 10}}]}}'::jsonb,
                 '{{"period": "day", "initial_cash": "10000"}}'::jsonb, 0, 10000)
            """
        )
    yield


@pytest.fixture
def connect() -> Callable[[], psycopg.Connection]:
    def _connect() -> psycopg.Connection:
        return psycopg.connect(
            get_settings().database_url,
            options=f"-c search_path={SCHEMA}",
            connect_timeout=5,
        )

    return _connect


@pytest.fixture
def repo(connect: Callable[[], psycopg.Connection], tmp_path: Path) -> PgRepository:
    return PgRepository(data_dir=tmp_path, connect_fn=connect)


def test_stock_drawings_roundtrip_and_scope_isolation(repo: PgRepository) -> None:
    assert repo.get_stock_drawings("600000.SH", "day", "qfq", owner_key="7") == []
    repo.save_stock_drawings("600000.SH", "day", "qfq", DRAWINGS, owner_key="7")

    assert repo.get_stock_drawings("600000.SH", "day", "qfq", owner_key="7") == DRAWINGS
    # 周期 / 复权 / 用户都拆成独立 scope，互不读取
    assert repo.get_stock_drawings("600000.SH", "week", "qfq", owner_key="7") == []
    assert repo.get_stock_drawings("600000.SH", "day", "hfq", owner_key="7") == []
    assert repo.get_stock_drawings("600000.SH", "day", "qfq", owner_key="8") == []

    updated = [DRAWINGS[1]]
    repo.save_stock_drawings("600000.SH", "day", "qfq", updated, owner_key="7")
    assert repo.get_stock_drawings("600000.SH", "day", "qfq", owner_key="7") == updated


def test_training_drawings_are_bound_to_session_owner_and_period(repo: PgRepository) -> None:
    session_id = "11111111-1111-1111-1111-111111111111"
    repo.save_kline_training_drawings(session_id, "day", DRAWINGS, owner_key="7")

    assert repo.get_kline_training_drawings(session_id, "day", owner_key="7") == DRAWINGS
    assert repo.get_kline_training_drawings(session_id, "week", owner_key="7") == []
    # 同一份数据不会出现在个股 scope，也不会被其他用户读取
    assert repo.get_stock_drawings("600000.SH", "day", "qfq", owner_key="7") == []
    with pytest.raises(NotFound):
        repo.get_kline_training_drawings(session_id, "day", owner_key="8")
    with pytest.raises(NotFound):
        repo.save_kline_training_drawings(session_id, "day", DRAWINGS, owner_key="8")
