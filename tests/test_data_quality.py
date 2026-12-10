"""数据质量中心（P1-5）：体检汇总与 API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.data.quality import collect_quality_report

SCHEMA = "data_quality_test"
TABLES = (
    "trade_calendar",
    "limit_pool",
    "fund_flow",
    "margin_trading_detail",
    "etf_share_daily",
    "top_traders",
    "board_snapshot",
    "daily_valuation",
    "strategy_config",
    "strategy_signal",
    "factor_registry",
    "task_run",
    "pipeline_run",
    "news_item",
    "news_fetch_attempt",
    "social_post",
    "social_fetch_attempt",
    "corporate_event_source",
)
TRADE_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
LATEST = TRADE_DAYS[-1]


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
def clean(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY CASCADE")


def _make_data_dir(tmp_path: Path, factors: tuple[str, ...] = ("momentum",)) -> Path:
    root = tmp_path / "data"
    daily = root / "daily" / f"year={LATEST.year}"
    daily.mkdir(parents=True)
    (daily / "symbol=600000.SH.parquet").write_bytes(b"")
    for name in factors:
        folder = root / "factors" / name
        folder.mkdir(parents=True)
        (folder / f"date={LATEST.isoformat()}.parquet").write_bytes(b"")
    return root


def _seed_good(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in TRADE_DAYS] + [(date(2026, 12, 31),)],
        )
        aux = {
            "limit_pool": LATEST,
            "fund_flow": LATEST,
            "margin_trading_detail": TRADE_DAYS[1],
            "etf_share_daily": LATEST,
            "top_traders": LATEST,
            "daily_valuation": LATEST,
        }
        for table, day in aux.items():
            if table == "limit_pool":
                cur.execute(
                    "INSERT INTO limit_pool (trade_date, symbol, pool_type) "
                    "VALUES (%s, '600000.SH', 'limit_up')",
                    (day,),
                )
            elif table == "etf_share_daily":
                cur.execute(
                    "INSERT INTO etf_share_daily (trade_date, symbol, name, shares) "
                    "VALUES (%s, '510300.SH', '沪深300ETF', 100)",
                    (day,),
                )
            elif table == "top_traders":
                cur.execute(
                    "INSERT INTO top_traders (trade_date, symbol, seat_name) "
                    "VALUES (%s, '600000.SH', '样例席位')",
                    (day,),
                )
            else:
                cur.execute(
                    f"INSERT INTO {table} (trade_date, symbol) VALUES (%s, '600000.SH')",
                    (day,),
                )
        cur.execute(
            "INSERT INTO board_snapshot (snap_date, board_type, board_name, symbol) "
            "VALUES (%s, 'industry', '银行', '600000.SH')",
            (LATEST,),
        )
        cur.execute(
            "INSERT INTO factor_registry (name, category, func_name) "
            "VALUES ('momentum', 'momentum', 'momentum')"
        )
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status) "
            "VALUES ('质量样例', 1, '{}'::jsonb, '{}'::jsonb, 'active') RETURNING strategy_id"
        )
        strategy_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO strategy_signal (strategy_id, trade_date, symbol) "
            "VALUES (%s, %s, '600000.SH')",
            (strategy_id, LATEST),
        )
        cur.execute(
            "INSERT INTO pipeline_run (trade_date, data_snapshot_date, mode, status, steps, "
            "finished_at) VALUES (%s, %s, 'scheduled', 'done', '[]'::jsonb, now())",
            (LATEST, LATEST),
        )
        cur.execute(
            "INSERT INTO social_post (platform, post_id, author_id, title, url, "
            "published_at, content_hash, crawled_at) "
            "VALUES ('taoguba', 'p1', 'a1', '样例', 'https://example.com/p1', now(), 'h1', now())"
        )
        cur.execute(
            "INSERT INTO social_fetch_attempt (platform, target_kind, target_id, provider, "
            "biz_date, status) VALUES ('taoguba', 'author', 'a1', 'taoguba', %s, 'ok')",
            (LATEST,),
        )
        cur.executemany(
            "INSERT INTO corporate_event_source (symbol, ex_date, event_type, source) "
            "VALUES ('600000.SH', %s, 'dividend', %s)",
            [(LATEST, "akshare"), (LATEST, "baostock")],
        )


def _by_key(report: dict) -> dict[str, dict]:
    return {check["key"]: check for check in report["checks"]}


def test_quality_report_marks_healthy_datasets(
    pg: psycopg.Connection, clean: None, tmp_path: Path
) -> None:
    _seed_good(pg)
    report = collect_quality_report(pg, _make_data_dir(tmp_path), today=date(2026, 11, 28))
    checks = _by_key(report)

    assert report["trade_date"] == LATEST.isoformat()
    assert report["summary"]["status"] == "fail"  # 新闻表为空，真实缺口
    assert checks["calendar"]["status"] == "ok"
    assert checks["daily"]["status"] == "ok"
    assert checks["factors"]["status"] == "ok"
    assert checks["signals"]["status"] == "ok"
    assert checks["aux_limit_pool"]["status"] == "ok"
    assert checks["aux_margin_trading_detail"]["status"] == "ok"
    assert checks["aux_board_snapshot"]["status"] == "ok"
    assert checks["tasks"]["status"] == "ok"
    assert checks["pipeline"]["status"] == "ok"
    assert checks["social"]["status"] == "ok"
    assert checks["events"]["status"] == "ok"
    assert checks["news"]["status"] == "fail"
    categories = {check["category"] for check in report["checks"]}
    assert {"market", "factor", "signal", "aux", "content", "ops"} <= categories


def test_quality_flags_lag_failures_and_missing_factors(
    pg: psycopg.Connection, clean: None, tmp_path: Path
) -> None:
    _seed_good(pg)
    with pg.cursor() as cur:
        cur.execute("DELETE FROM fund_flow")
        cur.execute("DELETE FROM limit_pool")
        cur.execute(
            "INSERT INTO limit_pool (trade_date, symbol, pool_type) "
            "VALUES (%s, '600000.SH', 'limit_up')",
            (TRADE_DAYS[0],),
        )
        cur.executemany(
            "INSERT INTO task_run (name, kind, template, status) "
            "VALUES (%s, 'daily_ingest', 'daily_ingest', 'failed')",
            [(f"失败{i}",) for i in range(3)],
        )
        cur.execute("UPDATE pipeline_run SET status = 'failed'")
    data_dir = _make_data_dir(tmp_path, factors=("momentum",))
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO factor_registry (name, category, func_name) "
            "VALUES ('missing_factor', 'momentum', 'momentum')"
        )

    report = collect_quality_report(pg, data_dir, today=date(2026, 11, 28))
    checks = _by_key(report)

    assert report["summary"]["status"] == "fail"
    assert checks["aux_fund_flow"]["status"] == "fail"
    assert checks["aux_limit_pool"]["status"] == "warn"
    assert checks["factors"]["status"] == "warn"
    assert "missing_factor" in checks["factors"]["detail"]
    assert checks["tasks"]["status"] == "fail"
    assert checks["pipeline"]["status"] == "fail"


def test_quality_api(pg: psycopg.Connection, clean: None, tmp_path: Path) -> None:
    _seed_good(pg)
    data_dir = _make_data_dir(tmp_path)
    repo = PgRepository(
        data_dir=data_dir,
        connect_fn=_connect_with_search_path(get_settings().database_url),
    )
    client = TestClient(create_app(repo))

    response = client.get("/api/data/quality", params={"today": "2026-11-28"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["trade_date"] == LATEST.isoformat()
    assert payload["categories"]["market"] == "行情数据"
    assert payload["summary"]["status"] == "fail"
    keys = {check["key"] for check in payload["checks"]}
    assert {"calendar", "daily", "factors", "signals", "pipeline", "news"} <= keys
