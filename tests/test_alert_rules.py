"""提醒中心（P1-4）：规则评估、订阅投递与 API。"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from quant.alerts.rules import evaluate_rules, load_rules, set_rule_enabled
from quant.api.app import create_app
from quant.api.repository import PgRepository
from quant.core.config import get_settings
from quant.notify.base import ChannelResult, NotifyMessage
from quant.notify.router import NotifyRouter

SCHEMA = "alert_rules_test"
TABLES = (
    "alert_event",
    "alert_rule",
    "alert_subscription",
    "task_run",
    "pipeline_run",
    "trade_calendar",
    "social_stock_daily",
)
TRADE_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))


class FakeChannel:
    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[NotifyMessage] = []

    def send(self, message: NotifyMessage) -> ChannelResult:
        self.sent.append(message)
        return ChannelResult(self.name, True)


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
            "TRUNCATE alert_event, alert_rule, alert_subscription, task_run, "
            "pipeline_run, trade_calendar, social_stock_daily RESTART IDENTITY CASCADE"
        )
        cur.executemany(
            "INSERT INTO alert_rule (rule_key, name, kind, severity, params) VALUES "
            "(%s, %s, %s, %s, %s::jsonb)",
            [
                ("task_failure", "任务失败", "task", "warning", '{"window_hours": 24}'),
                (
                    "pipeline_issue",
                    "日终链路降级/失败",
                    "system",
                    "critical",
                    '{"max_running_hours": 6}',
                ),
                ("data_stale", "行情数据滞后", "data_quality", "warning", '{"max_lag_days": 1}'),
            ],
        )


def _seed_task_failure(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO task_run (name, kind, template, status, error) "
            "VALUES ('失败任务', 'social_watch', 'social_watch', 'failed', 'boom')"
        )


def _seed_calendar(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in TRADE_DAYS],
        )


def _seed_pipeline(pg: psycopg.Connection, *, day: date, status: str, hours_ago: int = 0) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO pipeline_run (trade_date, data_snapshot_date, mode, status, steps, "
            "finished_at, started_at) VALUES (%s, %s, 'scheduled', %s, '[]'::jsonb, now(), "
            "now() - (%s * interval '1 hour'))",
            (day, day, status, hours_ago),
        )


def test_rules_loaded_with_defaults(pg: psycopg.Connection, clean: None) -> None:
    rules = {rule["rule_key"]: rule for rule in load_rules(pg)}

    assert set(rules) == {"task_failure", "pipeline_issue", "data_stale"}
    assert rules["data_stale"]["params"] == {"max_lag_days": 1}
    assert all(rule["enabled"] for rule in rules.values())


def test_task_failure_emits_once_per_task(pg: psycopg.Connection, clean: None) -> None:
    _seed_task_failure(pg)

    first = evaluate_rules(pg)
    second = evaluate_rules(pg)

    assert first == {"evaluated": 1, "emitted": 1, "skipped": 0}
    assert second == {"evaluated": 1, "emitted": 0, "skipped": 1}
    with pg.cursor() as cur:
        cur.execute("SELECT kind, severity, source, title, body FROM alert_event")
        row = cur.fetchone()
    assert row[0] == "task"
    assert row[1] == "warning"
    assert row[2] == "task_run"
    assert row[3] == "任务失败：失败任务"
    assert row[4] == "boom"


def test_disabled_rule_is_skipped(pg: psycopg.Connection, clean: None) -> None:
    _seed_task_failure(pg)
    assert set_rule_enabled(pg, "task_failure", False) is not None

    summary = evaluate_rules(pg)

    assert summary["evaluated"] == 0
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM alert_event")
        assert cur.fetchone()[0] == 0


def test_pipeline_issue_only_alerts_on_latest_run(pg: psycopg.Connection, clean: None) -> None:
    _seed_pipeline(pg, day=TRADE_DAYS[0], status="failed", hours_ago=5)
    _seed_pipeline(pg, day=TRADE_DAYS[1], status="degraded", hours_ago=3)
    _seed_pipeline(pg, day=TRADE_DAYS[2], status="done", hours_ago=1)

    assert evaluate_rules(pg)["evaluated"] == 0

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE pipeline_run SET status = 'degraded', started_at = now() WHERE trade_date = %s",
            (TRADE_DAYS[2],),
        )
    summary = evaluate_rules(pg)

    assert summary == {"evaluated": 1, "emitted": 1, "skipped": 0}
    with pg.cursor() as cur:
        cur.execute("SELECT title, severity FROM alert_event")
        assert cur.fetchone() == ("日终链路降级：2026-11-27", "critical")


def test_pipeline_stuck_running_alerts(pg: psycopg.Connection, clean: None) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO pipeline_run (trade_date, data_snapshot_date, mode, status, steps, "
            "started_at) VALUES (%s, %s, 'scheduled', 'running', '[]'::jsonb, "
            "now() - interval '10 hours')",
            (TRADE_DAYS[0], TRADE_DAYS[0]),
        )

    summary = evaluate_rules(pg)

    assert summary == {"evaluated": 1, "emitted": 1, "skipped": 0}
    with pg.cursor() as cur:
        cur.execute("SELECT title FROM alert_event")
        assert cur.fetchone() == ("日终链路疑似中断：2026-11-25",)


def test_stale_data_respects_max_lag(pg: psycopg.Connection, clean: None) -> None:
    _seed_calendar(pg)
    _seed_pipeline(pg, day=TRADE_DAYS[0], status="done")

    lagging = evaluate_rules(pg, today=date(2026, 11, 28))

    assert lagging == {"evaluated": 1, "emitted": 1, "skipped": 0}
    with pg.cursor() as cur:
        cur.execute("SELECT kind, title FROM alert_event")
        assert cur.fetchone() == ("data_quality", "行情数据落后 2 个交易日")

    _seed_pipeline(pg, day=TRADE_DAYS[2], status="done")
    fresh = evaluate_rules(pg, today=date(2026, 11, 28))

    assert fresh["evaluated"] == 0


def test_emission_follows_channel_subscription(pg: psycopg.Connection, clean: None) -> None:
    _seed_task_failure(pg)
    feishu, dingtalk = FakeChannel("feishu"), FakeChannel("dingtalk")
    router = NotifyRouter([feishu, dingtalk], dedupe=False)
    with pg.cursor() as cur:
        cur.executemany(
            "INSERT INTO alert_subscription (kind, channel, enabled) VALUES ('task', %s, %s)",
            [("feishu", True), ("dingtalk", False)],
        )

    summary = evaluate_rules(pg, router=router)

    assert summary["emitted"] == 1
    assert len(feishu.sent) == 1
    assert feishu.sent[0].kind == "alert"
    assert dingtalk.sent == []
    with pg.cursor() as cur:
        cur.execute("SELECT delivered FROM alert_event")
        delivered = cur.fetchone()[0]
    assert [item["channel"] for item in delivered["results"]] == ["feishu"]


def test_no_subscription_falls_back_to_default_routes(pg: psycopg.Connection, clean: None) -> None:
    _seed_task_failure(pg)
    feishu, dingtalk = FakeChannel("feishu"), FakeChannel("dingtalk")
    router = NotifyRouter([feishu, dingtalk], dedupe=False)

    evaluate_rules(pg, router=router)

    assert len(feishu.sent) == 1
    assert len(dingtalk.sent) == 1


def test_alert_center_api(pg: psycopg.Connection, clean: None, tmp_path: Path) -> None:
    _seed_task_failure(pg)
    feishu, dingtalk = FakeChannel("feishu"), FakeChannel("dingtalk")
    router = NotifyRouter([feishu, dingtalk], dedupe=False)
    repo = PgRepository(
        data_dir=tmp_path,
        connect_fn=_connect_with_search_path(get_settings().database_url),
    )
    client = TestClient(create_app(repo, notify_router=router))

    rules = client.get("/api/alerts/rules")
    assert rules.status_code == 200
    assert {row["rule_key"] for row in rules.json()} == {
        "task_failure",
        "pipeline_issue",
        "data_stale",
    }

    toggled = client.post("/api/alerts/rules/pipeline_issue", json={"enabled": False})
    assert toggled.status_code == 200
    assert toggled.json()["enabled"] is False
    assert client.post("/api/alerts/rules/unknown", json={"enabled": True}).status_code == 404

    fetched = client.get("/api/alerts/subscriptions").json()
    assert fetched["available_channels"] == ["dingtalk", "feishu"]
    assert "task" in fetched["kinds"]
    assert fetched["subscriptions"] == {}

    updated = client.put("/api/alerts/subscriptions/task", json={"channels": ["feishu"]})
    assert updated.status_code == 200
    assert updated.json()["subscriptions"] == {"task": ["feishu"]}
    assert client.put("/api/alerts/subscriptions/nope", json={"channels": []}).status_code == 422
    bad = client.put("/api/alerts/subscriptions/task", json={"channels": ["sms"]})
    assert bad.status_code == 422

    run = client.post("/api/alerts/rules/run")
    assert run.status_code == 200
    assert run.json()["emitted"] == 1
    assert len(feishu.sent) == 1
    assert dingtalk.sent == []

    alerts = client.get("/api/alerts", params={"kind": "task"}).json()
    assert len(alerts["items"]) == 1


def test_social_surge_alerts_top_movers(pg: psycopg.Connection, clean: None) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO alert_rule (rule_key, name, kind, severity, params) VALUES "
            "('social_surge', '舆情热度异动', 'social', 'info', "
            '\'{"min_posts": 5, "top_n": 3}\'::jsonb)'
        )
        cur.executemany(
            "INSERT INTO social_stock_daily "
            "(trade_date, symbol, name, posts, authors, views, replies, author_weight, "
            "heat, heat_change, heat_z, pct_rank, surge) "
            "VALUES (%s, %s, %s, %s, 3, 1000, 10, 1.2, %s, %s, %s, 0.9, %s)",
            [
                (TRADE_DAYS[2], "000001.SZ", "平安银行", 8, 30.0, 2.0, 3.1, True),
                # posts 不足 min_posts：即便标了 surge 也不进提醒
                (TRADE_DAYS[2], "600000.SH", "浦发银行", 3, 12.0, 1.0, None, True),
                (TRADE_DAYS[2], "000002.SZ", "万科A", 6, 20.0, 1.2, None, False),
            ],
        )

    summary = evaluate_rules(pg)

    assert summary == {"evaluated": 1, "emitted": 1, "skipped": 0}
    with pg.cursor() as cur:
        cur.execute("SELECT kind, severity, source, title, body FROM alert_event")
        kind, severity, source, title, body = cur.fetchone()
    assert (kind, severity, source) == ("social", "info", "social_stock_daily")
    assert title == "舆情热度异动：2026-11-27"
    assert "平安银行" in body and "+200%" in body
    assert "浦发银行" not in body
    assert evaluate_rules(pg)["emitted"] == 0
