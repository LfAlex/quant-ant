"""策略健康监控（P0-2）：体检规则单测 + PG 落库 / 告警 / API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.notify.base import ChannelResult
from quant.notify.router import NotifyRouter
from quant.strategy.health import (
    HealthSettings,
    NavPoint,
    evaluate_health_metrics,
    evaluate_strategy_health,
)

SETTINGS = HealthSettings()
START = date(2026, 8, 3)


def _days(count: int) -> list[date]:
    result: list[date] = []
    day = START
    while len(result) < count:
        if day.weekday() < 5:
            result.append(day)
        day += timedelta(days=1)
    return result


def _nav(navs: list[float], benchmarks: list[float] | None = None) -> list[NavPoint]:
    peak = 0.0
    points: list[NavPoint] = []
    for index, value in enumerate(navs):
        peak = max(peak, value)
        points.append(
            NavPoint(
                _days(len(navs))[index],
                value,
                (benchmarks or [value] * len(navs))[index],
                value / peak - 1 if peak > 0 else 0.0,
            )
        )
    return points


def _hits(recent: float, baseline: float, *, recent_samples: int = 50, baseline_samples: int = 300):
    return {
        "recent": _bucket(recent, recent_samples),
        "baseline": _bucket(baseline, baseline_samples),
        "ratio": recent / baseline if baseline else None,
    }


def _bucket(rate: float, samples: int) -> dict:
    hits = int(rate * samples)
    return {"hits": hits, "misses": samples - hits, "samples": samples, "rate": rate}


def test_flat_nav_and_stable_hits_are_ok():
    verdict = evaluate_health_metrics(
        _nav([1_000_000] * 30),
        _hits(0.55, 0.55),
        backtest_annualized=0.2,
        settings=SETTINGS,
    )
    assert verdict["status"] == "ok"
    assert verdict["score"] == pytest.approx(100)
    assert "正常范围" in verdict["reasons"][0]


def test_deep_drawdown_triggers_alert():
    navs = [1_000_000] * 10 + [900_000, 800_000, 750_000]
    verdict = evaluate_health_metrics(
        _nav(navs), _hits(0.55, 0.55), backtest_annualized=0.2, settings=SETTINGS
    )
    assert verdict["status"] == "alert"
    assert verdict["score"] <= 60
    assert any("回撤" in reason and "告警线" in reason for reason in verdict["reasons"])


def test_lagging_benchmark_triggers_excess_alert():
    navs = [1_000_000] * 20 + [880_000]
    benchmarks = [1_000_000] * 21
    verdict = evaluate_health_metrics(
        _nav(navs, benchmarks), _hits(0.55, 0.55), backtest_annualized=0.2, settings=SETTINGS
    )
    assert verdict["metrics"]["excess_return_20d"] == pytest.approx(-0.12, abs=1e-6)
    assert verdict["status"] == "alert"
    assert any("跑输基准" in reason for reason in verdict["reasons"])


def test_signal_decay_triggers_alert_when_samples_enough():
    verdict = evaluate_health_metrics(
        _nav([1_000_000] * 30), _hits(0.2, 0.5), backtest_annualized=0.2, settings=SETTINGS
    )
    assert verdict["status"] == "alert"
    assert any("衰减" in reason for reason in verdict["reasons"])


def test_small_samples_skip_decay_judgement():
    verdict = evaluate_health_metrics(
        _nav([1_000_000] * 30),
        _hits(0.0, 0.6, recent_samples=4, baseline_samples=20),
        backtest_annualized=None,
        settings=SETTINGS,
    )
    assert verdict["status"] == "ok"
    assert verdict["metrics"]["hit_decay_note"]


# ---- PG 集成 ----


SCHEMA = "strategy_health_test"
TABLES = (
    "strategy_config",
    "strategy_signal",
    "paper_portfolio",
    "paper_portfolio_nav",
    "backtest_run",
    "strategy_health",
    "alert_event",
)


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
            "strategy_signal, backtest_run, strategy_config RESTART IDENTITY CASCADE"
        )


class _CaptureChannel:
    name = "capture"

    def __init__(self) -> None:
        self.messages = []

    def send(self, message) -> ChannelResult:
        self.messages.append(message)
        return ChannelResult(self.name, True, "ok")


def _seed(conn: psycopg.Connection, *, nav_drop: float = 0.25, recent_hits: int = 0) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO strategy_config (name, version, config, lineage, status) VALUES "
            "('体检样例', 1, '{}'::jsonb, '{}'::jsonb, 'active') RETURNING strategy_id"
        )
        strategy_id = int(cur.fetchone()[0])
        cur.execute(
            "INSERT INTO paper_portfolio (strategy_id, name, status) "
            "VALUES (%s, '体检样例', 'active') RETURNING portfolio_id",
            (strategy_id,),
        )
        portfolio_id = int(cur.fetchone()[0])
        days = _days(30)
        cur.executemany(
            "INSERT INTO paper_portfolio_nav "
            "(portfolio_id, trade_date, nav, benchmark_nav, cash, market_value, drawdown) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    portfolio_id,
                    day,
                    1_000_000 * (1 - nav_drop * index / (len(days) - 1)),
                    1_000_000,
                    0,
                    0,
                    -nav_drop * index / (len(days) - 1),
                )
                for index, day in enumerate(days)
            ],
        )
        signal_days = _days(65)
        rows = []
        for index, day in enumerate(signal_days):
            is_recent = index >= len(signal_days) - 10
            hits = recent_hits if is_recent else 3
            for offset in range(4):
                status = "hit" if offset < hits else "miss"
                rows.append(
                    (
                        strategy_id,
                        day,
                        f"S{offset}",
                        Jsonb({"horizons": {"5": {"status": status}}}),
                    )
                )
        cur.executemany(
            "INSERT INTO strategy_signal (strategy_id, trade_date, symbol, hit_summary) "
            "VALUES (%s, %s, %s, %s)",
            rows,
        )
        cur.execute(
            "INSERT INTO backtest_run (strategy_id, params, status, metrics) "
            "VALUES (%s, '{}'::jsonb, 'done', %s)",
            (strategy_id, Jsonb({"annualized_return": 0.25})),
        )
    return strategy_id


def test_evaluate_persists_health_and_emits_alert_once(pg: psycopg.Connection, clean: None):
    _seed(pg)
    channel = _CaptureChannel()
    router = NotifyRouter([channel], dedupe=False)

    first = evaluate_strategy_health(pg, router=router)
    assert first["evaluated"] == 1
    assert first["alert"] == 1
    assert first["alerts_emitted"] == 1
    assert channel.messages and "体检样例" in channel.messages[0].title

    with pg.cursor() as cur:
        cur.execute("SELECT status, score, metrics FROM strategy_health")
        status, score, metrics = cur.fetchone()
        cur.execute("SELECT title, delivered FROM alert_event")
        alerts = cur.fetchall()
    assert status == "alert"
    assert float(score) < 60
    assert metrics["hit_decay_ratio"] == pytest.approx(0.0)
    assert len(alerts) == 1
    assert alerts[0][1]["ok"] is True

    second = evaluate_strategy_health(pg)
    assert second["alerts_emitted"] == 0


def test_health_api_lists_and_marks_alerts(pg: psycopg.Connection, clean: None):
    _seed(pg)
    evaluate_strategy_health(pg)

    repo = PgRepository(connect_fn=_connect_with_search_path(get_settings().database_url))
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))

    health = client.get("/api/strategy/health")
    assert health.status_code == 200
    items = health.json()
    assert items[0]["strategy_name"] == "体检样例"
    assert items[0]["status"] == "alert"

    listed = client.get("/api/alerts", params={"unread": "true"})
    assert listed.status_code == 200
    body = listed.json()
    assert body["unread"] == 1
    alert = body["items"][0]

    read = client.post(f"/api/alerts/{alert['alert_id']}/read")
    assert read.status_code == 200
    assert read.json()["read_at"] is not None

    assert client.get("/api/alerts").json()["unread"] == 0
