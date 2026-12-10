"""每日简报（P0-3）：PG 聚合与 API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.brief import build_daily_brief
from quant.core.config import get_settings

SCHEMA = "daily_brief_test"
TABLES = (
    "trade_calendar",
    "limit_pool",
    "sw_industry_map",
    "margin_trading_detail",
    "fund_flow",
    "etf_share_daily",
    "strategy_config",
    "paper_portfolio",
    "paper_portfolio_nav",
    "strategy_health",
    "alert_event",
    "pipeline_run",
    "task_run",
)
TRADE_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))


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
        cur.execute(
            "TRUNCATE alert_event, strategy_health, paper_portfolio_nav, paper_portfolio, "
            "strategy_config, pipeline_run, task_run, trade_calendar, limit_pool, "
            "margin_trading_detail, fund_flow, etf_share_daily, sw_industry_map "
            "RESTART IDENTITY CASCADE"
        )


def _seed(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in TRADE_DAYS],
        )
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status) VALUES "
            "('简报样例', 1, '{}'::jsonb, '{}'::jsonb, 'active') RETURNING strategy_id"
        )
        strategy_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO paper_portfolio (strategy_id, name, status) "
            "VALUES (%s, '简报样例', 'active') RETURNING portfolio_id",
            (strategy_id,),
        )
        portfolio_id = int(cur.fetchone()[0])
        cur.executemany(
            "INSERT INTO paper_portfolio_nav (portfolio_id, trade_date, nav, drawdown) "
            "VALUES (%s, %s, %s, %s)",
            [
                (portfolio_id, TRADE_DAYS[1], 1_000_000, 0.0),
                (portfolio_id, TRADE_DAYS[2], 1_010_000, 0.0),
            ],
        )
        cur.execute(
            "INSERT INTO strategy_health (strategy_id, portfolio_id, as_of, status, score, "
            "metrics, reasons) VALUES (%s, %s, %s, 'alert', 30, '{}'::jsonb, %s)",
            (
                strategy_id,
                portfolio_id,
                TRADE_DAYS[2],
                Jsonb(["当前回撤 -26.2%，已跌破 -18% 告警线"]),
            ),
        )
        cur.executemany(
            "INSERT INTO alert_event (kind, severity, source, title, dedupe_key) "
            "VALUES (%s, %s, 'test', %s, %s)",
            [
                ("strategy_health", "critical", "策略健康告警：简报样例", "brief-a"),
                ("task", "warning", "任务失败：博主监听", "brief-b"),
            ],
        )
        cur.execute(
            "INSERT INTO pipeline_run (trade_date, data_snapshot_date, mode, status, steps, "
            "finished_at) VALUES (%s, %s, 'scheduled', 'done', %s, now())",
            (
                TRADE_DAYS[0],
                TRADE_DAYS[0],
                Jsonb(
                    [
                        {"name": "ingest", "status": "ok"},
                        {"name": "news", "status": "warn"},
                    ]
                ),
            ),
        )
        cur.execute(
            "INSERT INTO task_run (name, kind, template, status) "
            "VALUES ('失败任务', 'social_watch', 'social_watch', 'failed')"
        )


def test_brief_aggregates_sections(pg: psycopg.Connection, clean: None, tmp_path: Path):
    _seed(pg)

    brief = build_daily_brief(pg, str(tmp_path), today=date(2026, 11, 28))

    assert brief["trade_date"] == "2026-11-27"
    assert brief["market"]["empty"] is True
    assert brief["market"]["headline"] == "暂无行情数据"
    assert brief["portfolios"]["count"] == 1
    assert brief["portfolios"]["avg_day_return"] == pytest.approx(0.01)
    assert brief["health"]["counts"] == {"ok": 0, "watch": 0, "alert": 1}
    assert brief["health"]["items"][0]["strategy_name"] == "简报样例"
    assert brief["pipeline"]["warn_steps"] == ["news"]
    assert brief["pipeline"]["lag_days"] == 2
    assert brief["pipeline"]["failed_tasks_24h"] == 1
    assert brief["alerts"]["unread"] == 2
    assert brief["alerts"]["unread_other"] == 1

    todo_ids = [item["todo_id"] for item in brief["todos"]]
    assert todo_ids[0].startswith("health-alert-")
    assert "pipeline-warn" in todo_ids
    assert "pipeline-lag" in todo_ids
    assert "alerts-unread" in todo_ids
    assert "tasks-failed" in todo_ids
    severities = [item["severity"] for item in brief["todos"]]
    assert severities == sorted(severities, key=["critical", "warning", "info"].index)


def test_brief_api_returns_payload(pg: psycopg.Connection, clean: None, tmp_path: Path):
    _seed(pg)
    repo = PgRepository(
        data_dir=tmp_path,
        connect_fn=_connect_with_search_path(get_settings().database_url),
    )
    client = TestClient(create_app(repo))

    response = client.get("/api/brief", params={"today": "2026-11-28"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["trade_date"] == "2026-11-27"
    assert payload["health"]["counts"]["alert"] == 1
    assert payload["todos"][0]["severity"] == "critical"
