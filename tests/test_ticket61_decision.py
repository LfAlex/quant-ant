"""票 61：决策仪表盘（确定性结论 + source_refs + 幂等落库 + 门禁降级 + API）。

沿用票 59 的约束：打真实 PG（独立 schema，`LIKE public.* INCLUDING ALL`）+ 真实 parquet，
jsonb 与日线形状都走真实读写，不用 MagicMock 伪造返回形状。
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import NotFound
from quant.core.config import get_settings
from quant.factor.storage import store_factor_values
from quant.notify import InMemoryNotifyLog, NotifyMessage, NotifyRouter
from quant.notify.base import ChannelResult
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import (
    DailyPipeline,
    InMemoryRunStore,
    PipelineContext,
    PipelineSettings,
)
from quant.reporting.decision import (
    CONCLUSION_AVOID,
    CONCLUSION_FOCUS,
    CONCLUSION_WATCH,
    TREND_BULL,
    TREND_UNKNOWN,
    build_decision,
    decision_content_hash,
    decision_history,
    load_decision,
    save_decision,
    summarize_decision,
)

SCHEMA = "ticket61_test"
TABLES = (
    "stock",
    "trade_calendar",
    "stock_status",
    "delisting_info",
    "limit_pool",
    "top_traders",
    "corporate_event",
    "corporate_event_source",
    "corporate_event_ruling",
    "corporate_event_attempt",
    "factor_registry",
    "strategy_config",
    "strategy_signal",
    "pipeline_run",
    "decision_report",
    "decision_report_history",
    "news_item",
)
T = date(2026, 11, 11)
GOOD = "600000.SH"
STOPPED = "000001.SZ"
BREAK = "600519.SH"
SYMBOLS = (GOOD, STOPPED, BREAK)
STAMP = datetime(2026, 11, 11, 18, 0, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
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
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


def _daily(path: Path, symbol: str, *, periods: int = 80) -> None:
    days = pd.bdate_range(end=T.isoformat(), periods=periods)
    closes = [5.0 + index * 0.05 for index in range(periods)]
    frame = pd.DataFrame(
        {
            "date": [day.date() for day in days],
            "open": closes,
            "high": [value + 0.1 for value in closes],
            "low": [value - 0.1 for value in closes],
            "close": closes,
        }
    )
    target = path / "daily" / "year=2026" / f"symbol={symbol}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(target, index=False)


def _factors(path: Path) -> None:
    values = pd.DataFrame(
        [[3.0, 2.0, 1.0], [0.5, 0.1, 0.2]],
        index=pd.DatetimeIndex([pd.Timestamp(T)] * 2),
        columns=pd.Index(list(SYMBOLS)),
    )
    store_factor_values(path, "mom20", values.iloc[[0]])
    store_factor_values(path, "sector_heat", values.iloc[[1]])


def _seed(conn: psycopg.Connection, path: Path, *, extra_factor: bool = False) -> None:
    _daily(path, GOOD)
    _factors(path)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO stock (symbol, name, exchange, board, list_date) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (GOOD, "浦发银行", "SH", "主板", date(1999, 11, 10)),
                (STOPPED, "平安银行", "SZ", "主板", date(1991, 4, 3)),
                (BREAK, "贵州茅台", "SH", "主板", date(2001, 8, 27)),
            ],
        )
        days = pd.bdate_range("2026-01-01", T.isoformat()).date
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true)",
            [(day,) for day in days],
        )
        cur.execute(
            "INSERT INTO strategy_config (strategy_id, name, version, config, lineage, status) "
            "VALUES (1, 'RPS 动量突破', 1, %s, %s, 'active')",
            (
                Jsonb({"name": "RPS 动量突破"}),
                Jsonb({"data_snapshot_date": T.isoformat()}),
            ),
        )
        signals = [
            (GOOD, 1.0, 0.05, {"mom20": 0.5, "sector_heat": 0.2}),
            (STOPPED, 0.9, 0.04, {"mom20": 0.4}),
            (BREAK, 0.8, 0.03, {"mom20": 0.3}),
        ]
        if extra_factor:
            signals[0][3]["value_ep"] = 0.1
        for symbol, score, weight, contributions in signals:
            cur.execute(
                "INSERT INTO strategy_signal "
                "(strategy_id, trade_date, symbol, score, weight, reason_codes, "
                " factor_contributions, entry_date, entry_price, hit_summary) "
                "VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    T,
                    symbol,
                    score,
                    weight,
                    Jsonb(["mom20"]),
                    Jsonb(contributions),
                    T + timedelta(days=1),
                    10.0 if symbol == GOOD else (20.0 if symbol == STOPPED else 100.0),
                    Jsonb({"horizons": {"5": {"status": "hit"}}}),
                ),
            )
        cur.executemany(
            "INSERT INTO stock_status (symbol, trade_date, tradestatus, is_st, source) "
            "VALUES (%s, %s, %s, %s, %s)",
            [
                (GOOD, T, 1, 0, "baostock"),
                (STOPPED, T, 0, 1, "baostock"),
            ],
        )
        cur.execute(
            "INSERT INTO limit_pool (trade_date, symbol, pool_type, consec_boards, source) "
            "VALUES (%s, %s, 'zb', 1, 'akshare')",
            (T, BREAK),
        )
        cur.execute(
            "INSERT INTO top_traders "
            "(trade_date, symbol, reason, seat_name, buy_amount, sell_amount, net_amount, source) "
            "VALUES (%s, %s, '涨幅偏离', '机构专用', 120000000, 20000000, 100000000, 'akshare')",
            (T, GOOD),
        )
        # 生效事件 + 逐源台账（双源一致，不含分歧）
        cur.execute(
            "INSERT INTO corporate_event "
            "(symbol, ex_date, event_type, cash_per_share, share_ratio, announce_date, source) "
            "VALUES (%s, %s, 'cash_div', 0.5, 0, %s, 'akshare')",
            (GOOD, date(2026, 11, 10), date(2026, 10, 1)),
        )
        for source in ("akshare", "baostock"):
            cur.execute(
                "INSERT INTO corporate_event_source "
                "(symbol, ex_date, event_type, source, cash_per_share, share_ratio, announce_date) "
                "VALUES (%s, %s, 'cash_div', %s, 0.5, 0, %s)",
                (GOOD, date(2026, 11, 10), source, date(2026, 10, 1)),
            )
        # 零事件标的的抓取答复：两源都确认空
        for symbol in (STOPPED, BREAK):
            for source in ("akshare", "baostock"):
                cur.execute(
                    "INSERT INTO corporate_event_attempt "
                    "(symbol, source, status, event_rows, start_date, end_date, batch) "
                    "VALUES (%s, %s, 'empty', 0, %s, %s, 'ticket61')",
                    (symbol, source, date(2025, 1, 1), T),
                )
        cur.executemany(
            "INSERT INTO factor_registry (name, category, func_name, status) "
            "VALUES (%s, %s, %s, 'active')",
            [
                ("mom20", "tech", "quant.factor.factors.mom20"),
                ("sector_heat", "sector", "quant.factor.factors.sector_heat"),
            ]
            + (
                [("value_ep", "fundamental", "quant.factor.factors.value_ep")]
                if extra_factor
                else []
            ),
        )


def _card(payload: dict, symbol: str) -> dict:
    return next(card for card in payload["cards"] if card["symbol"] == symbol)


def test_cards_match_rules_and_source_refs(pg, tmp_path) -> None:
    _seed(pg, tmp_path)

    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)

    assert payload["trade_date"] == T.isoformat()
    assert [item["name"] for item in payload["strategies"]] == ["RPS 动量突破"]
    assert len(payload["cards"]) == 3

    good = _card(payload, GOOD)
    assert good["rank"] == 1
    assert good["score_percentile"] == 100.0
    assert good["conclusion"] == CONCLUSION_FOCUS
    assert good["trend"] == TREND_BULL
    assert good["levels"]["entry"] == 10.0
    assert good["levels"]["stop"] == pytest.approx(7.9)
    assert good["levels"]["target"] == pytest.approx(14.2)
    assert "20日低点" in good["levels"]["basis"]
    assert good["evidence"]["factor_percentiles"]["mom20"] == pytest.approx(100.0)
    assert good["evidence"]["factor_percentiles"]["sector_heat"] == pytest.approx(100.0)
    assert {item["code"] for item in good["catalysts"]} >= {
        "LHB_NET_BUY",
        "LHB_INSTITUTION",
        "EVENT_DIVIDEND",
        "FACTOR_SECTOR",
    }
    expected_refs = {
        f"strategy_signal:{GOOD}@{T.isoformat()}",
        f"stock:{GOOD}",
        f"stock_status:{GOOD}@{T.isoformat()}",
        f"daily:{GOOD}@{T.isoformat()}",
        f"top_traders:{GOOD}@{T.isoformat()}#net_amount",
        f"factor:sector_heat@{T.isoformat()}",
    }
    assert expected_refs <= set(good["source_refs"])

    stopped = _card(payload, STOPPED)
    assert stopped["conclusion"] == CONCLUSION_AVOID
    codes = {item["code"]: item for item in stopped["risks"]}
    assert {"ST", "SUSPENDED"} <= set(codes)
    assert codes["ST"]["severity"] == "high"
    assert codes["ST"]["source_refs"] == [f"stock_status:{STOPPED}@#is_st"]

    broken = _card(payload, BREAK)
    assert broken["conclusion"] == CONCLUSION_WATCH
    assert broken["trend"] == TREND_UNKNOWN
    assert broken["levels"]["entry"] == 100.0
    assert broken["levels"]["stop"] is None
    assert broken["levels"]["target"] is None
    assert "daily" in broken["missing"]
    assert any(item["code"] == "LIMIT_BREAK" for item in broken["risks"])

    gates = {gate["name"]: gate for gate in payload["data_quality"]["gates"]}
    assert gates["event_freshness"]["status"] == "pass"
    assert gates["factors"]["status"] == "pass"
    assert gates["signals"]["status"] == "pass"
    assert payload["data_quality"]["degraded_cards"] == []
    assert payload["market"]["limit_up"] is not None


def test_short_history_keeps_close_but_marks_trend_unknown(pg, tmp_path) -> None:
    """新股不足 60 根：趋势写未知，但收盘价是已知事实，不能跟着变成 null。"""
    _seed(pg, tmp_path)
    _daily(tmp_path, BREAK, periods=30)

    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)

    broken = _card(payload, BREAK)
    assert broken["trend"] == TREND_UNKNOWN
    assert broken["close"] == pytest.approx(5.0 + 29 * 0.05)
    assert "daily" not in broken["missing"]
    assert "price_history_60" in broken["missing"]
    assert "price_history_20" not in broken["missing"]


def test_no_signal_day_still_builds_empty_dashboard(pg, tmp_path) -> None:
    _seed(pg, tmp_path)

    payload = build_decision(pg, tmp_path, T + timedelta(days=1), generated_at=STAMP)

    assert payload["cards"] == []
    assert payload["strategies"] == []
    assert payload["data_quality"]["degraded_cards"] == []
    assert any(line.startswith("决策仪表盘") for line in summarize_decision(payload))


def test_factor_gate_warn_degrades_only_affected_cards(pg, tmp_path) -> None:
    _seed(pg, tmp_path, extra_factor=True)

    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)

    gates = {gate["name"]: gate for gate in payload["data_quality"]["gates"]}
    assert gates["factors"]["status"] == "warn"
    assert "value_ep" in gates["factors"]["detail"]["detail"]
    good = _card(payload, GOOD)
    assert "factor:value_ep" in good["missing"]
    assert good["degraded_reasons"] == ["factors"]
    assert payload["data_quality"]["degraded_cards"] == [GOOD]


def test_stale_event_ledger_degrades_every_card(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    with pg.cursor() as cur:
        cur.execute("DELETE FROM corporate_event_source")

    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)

    gates = {gate["name"]: gate for gate in payload["data_quality"]["gates"]}
    assert gates["event_freshness"]["status"] == "fail"
    assert "events_lag" in gates["event_freshness"]["detail"]["failed"]
    assert payload["data_quality"]["degraded_cards"] == list(SYMBOLS)
    assert all(card["degraded_reasons"] == ["event_freshness"] for card in payload["cards"])


def test_pending_event_coverage_degrades_that_symbol(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    with pg.cursor() as cur:
        cur.execute("DELETE FROM corporate_event_attempt WHERE symbol = %s", (BREAK,))

    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)

    gates = {gate["name"]: gate for gate in payload["data_quality"]["gates"]}
    assert gates["event_freshness"]["status"] == "fail"
    assert "events_coverage" in gates["event_freshness"]["detail"]["failed"]
    assert payload["data_quality"]["degraded_cards"] == [BREAK]
    broken = _card(payload, BREAK)
    assert broken["degraded_reasons"] == ["event_freshness"]
    assert any(item["code"] == "EVENT_COVERAGE" for item in broken["risks"])


def test_save_is_idempotent_and_history_counts(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    first = build_decision(pg, tmp_path, T, generated_at=STAMP)

    assert save_decision(pg, first) is True
    assert save_decision(pg, first) is False
    later = build_decision(pg, tmp_path, T, generated_at=STAMP + timedelta(hours=2))
    assert decision_content_hash(later) == decision_content_hash(first)
    assert save_decision(pg, later) is False

    with pg.cursor() as cur:
        cur.execute("SELECT count(*), max(generated_at) FROM decision_report")
        count, generated = cur.fetchone()
    assert count == 1
    assert generated == STAMP

    stored = load_decision(pg, T)
    assert stored is not None
    assert stored["data_quality"] == first["data_quality"]
    history = decision_history(pg, limit=5)
    assert history[0]["trade_date"] == T.isoformat()
    assert history[0]["cards"] == 3
    assert history[0]["focus"] == 1
    assert history[0]["watch"] == 1
    assert history[0]["avoid"] == 1
    assert load_decision(pg, date(2026, 11, 12)) is None


class _SoftFailBackend:
    def ingest(self, ctx: PipelineContext) -> dict:
        ctx.symbols = list(SYMBOLS)
        return {"symbols": len(SYMBOLS)}

    def cross_check(self, ctx: PipelineContext) -> dict:
        return {}

    def adjust(self, ctx: PipelineContext) -> dict:
        return {}

    def factors(self, ctx: PipelineContext) -> dict:
        return {}

    def signals(self, ctx: PipelineContext) -> dict:
        return {}

    def publish(self, ctx: PipelineContext) -> dict:
        return {}

    def news(self, ctx: PipelineContext) -> dict:
        return {"skipped": True}

    def confirm(self, ctx: PipelineContext) -> dict:
        return {}

    def hit_tracking(self, ctx: PipelineContext) -> dict:
        return {}

    def paper_portfolio(self, ctx: PipelineContext) -> dict:
        return {"portfolios": 1, "nav_days": 90, "failed": 0}

    def strategy_health(self, ctx: PipelineContext) -> dict:
        return {"evaluated": 1, "ok": 1, "watch": 0, "alert": 0}

    def decision(self, ctx: PipelineContext) -> dict:
        raise RuntimeError("decision boom")

    def llm_analysis(self, ctx: PipelineContext) -> dict:
        return {"status": "disabled", "skipped": True, "count": 0, "committed": 0}

    def delivery(self, ctx: PipelineContext) -> dict:
        return {"report_sent": False}

    def alert_rules(self, ctx: PipelineContext) -> dict:
        return {"evaluated": 3, "emitted": 0, "skipped": 3}


def test_decision_failure_degrades_without_blocking_delivery() -> None:
    pipeline = DailyPipeline(
        _SoftFailBackend(),
        PipelineSettings(max_retries=1),
        run_store=InMemoryRunStore(),
        notifier=None,
    )

    result = pipeline.run(T)

    assert result.status == "degraded"
    statuses = {step.name: step.status for step in result.steps}
    assert statuses["decision"] == "failed"
    assert statuses["delivery"] == "ok"


class _RecordingChannel:
    name = "recording"

    def __init__(self) -> None:
        self.calls: list[NotifyMessage] = []

    def send(self, message: NotifyMessage) -> ChannelResult:
        self.calls.append(message)
        return ChannelResult(self.name, True)


def test_delivery_pushes_dashboard_through_router(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    channel = _RecordingChannel()
    router = NotifyRouter([channel], log=InMemoryNotifyLog())
    backend = DefaultBackend(
        pg,
        tmp_path,
        PipelineSettings(snapshot=False),
        notify_router=router,
    )
    ctx = PipelineContext(T, T, details={"run_id": 7})

    detail = backend.decision(ctx)
    assert detail["cards"] == 3
    assert detail["conclusions"] == {CONCLUSION_FOCUS: 1, CONCLUSION_WATCH: 1, CONCLUSION_AVOID: 1}
    assert detail["gates"]["event_freshness"] == "pass"

    sent = backend.delivery(ctx)
    assert sent["report_sent"] is True
    assert len(channel.calls) == 1
    message = channel.calls[0]
    assert message.kind == "report"
    assert message.title == f"决策仪表盘 {T}"
    assert f"决策仪表盘 {T}" in message.text
    assert GOOD in message.text
    assert message.dedupe_key == f"report:{T}:7"

    backend.delivery(ctx)
    assert len(channel.calls) == 1  # 同一 run 的重复投递被去重
    assert load_decision(pg, T) is not None


class _DecisionRepo:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[tuple[str, object]] = []

    def decision(self, trade_date: date) -> dict:
        self.calls.append(("decision", trade_date))
        if trade_date.isoformat() != self.payload["trade_date"]:
            raise NotFound(f"{trade_date} 无决策仪表盘")
        return dict(self.payload)

    def decision_history(self, limit: int = 30) -> list[dict]:
        self.calls.append(("history", limit))
        return [
            {
                "trade_date": self.payload["trade_date"],
                "cards": len(self.payload["cards"]),
                "degraded": len(self.payload["data_quality"]["degraded_cards"]),
                "focus": 1,
                "watch": 1,
                "avoid": 1,
            }
        ]


def test_api_decision_report_history_and_404(pg, tmp_path) -> None:
    _seed(pg, tmp_path)
    payload = build_decision(pg, tmp_path, T, generated_at=STAMP)
    client = TestClient(create_app(_DecisionRepo(payload), static_dir=Path("/nonexistent-dist")))

    response = client.get(f"/api/reports/decision/{T.isoformat()}")
    assert response.status_code == 200
    body = response.json()
    assert body["trade_date"] == T.isoformat()
    assert len(body["cards"]) == 3
    assert body["cards"][0]["source_refs"]
    assert body["data_quality"]["gates"]

    history = client.get("/api/reports/decision/history", params={"limit": 5})
    assert history.status_code == 200
    assert history.json()[0]["cards"] == 3

    missing = client.get("/api/reports/decision/2026-11-12")
    assert missing.status_code == 404
    assert "无决策仪表盘" in missing.json()["detail"]
