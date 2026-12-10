"""票 24 测试：APScheduler 常驻调度。"""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from quant.pipeline import (
    DailyPipeline,
    DailyPipelineScheduler,
    InMemoryRunStore,
    PgTradingCalendar,
    PipelineSettings,
    RecordingNotifier,
    SchedulerSettings,
    build_scheduler,
)
from quant.strategy.engine import Signal

TRADING_DAY = date(2026, 10, 29)  # 周四
WEEKEND = date(2026, 10, 31)  # 周六
HOLIDAY = date(2026, 10, 30)  # 周五，测试日历里设为休市


class FakeCalendar:
    def __init__(self, closed: set[date] | None = None) -> None:
        self.closed = set(closed or ())

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.closed


class ScriptedBackend:
    """确定性 9 步替身：写快照文件，可注入失败。"""

    def __init__(
        self,
        out_dir: Path,
        *,
        fail: dict[str, int] | None = None,
    ) -> None:
        self.out = Path(out_dir)
        self.fail = dict(fail or {})
        self.attempts: Counter[str] = Counter()

    def _enter(self, name: str) -> None:
        self.attempts[name] += 1
        limit = self.fail.get(name, 0)
        if limit == -1 or self.attempts[name] <= limit:
            raise RuntimeError(f"{name} boom")

    def ingest(self, ctx):
        self._enter("ingest")
        ctx.symbols = ["600000.SH"]
        return {"symbols": 1}

    def cross_check(self, ctx):
        self._enter("cross_check")
        return {"gaps": 0}

    def adjust(self, ctx):
        self._enter("adjust")
        return {"events": 0}

    def factors(self, ctx):
        self._enter("factors")
        return {"factors": 5}

    def signals(self, ctx):
        self._enter("signals")
        ctx.strategy_names = {1: "alpha"}
        ctx.signals = {
            1: [
                Signal(
                    trade_date=ctx.trade_date,
                    symbol="600000.SH",
                    rank=1,
                    score=0.9,
                    weight=0.3,
                    factor_contributions={"mom20": 0.5},
                    reason_codes=["mom20"],
                )
            ]
        }
        return {"strategies": 1, "signals": 1}

    def publish(self, ctx):
        self._enter("publish")
        self._write("signals.json")
        return {"published": {"alpha": 1}}

    def news(self, ctx):
        self._enter("news")
        return {"skipped": True}

    def confirm(self, ctx):
        self._enter("confirm")
        return {"generated": {"alpha": 1}, "backfilled": {"alpha": 0}}

    def hit_tracking(self, ctx):
        self._enter("hit_tracking")
        return {"n_rows": 4}

    def paper_portfolio(self, ctx):
        self._enter("paper_portfolio")
        return {"portfolios": 1, "nav_days": 90, "failed": 0}

    def strategy_health(self, ctx):
        self._enter("strategy_health")
        return {"evaluated": 1, "ok": 1, "watch": 0, "alert": 0}

    def decision(self, ctx):
        self._enter("decision")
        return {"cards": 1, "changed": True}

    def llm_analysis(self, ctx):
        self._enter("llm_analysis")
        return {"status": "disabled", "skipped": True, "count": 0, "committed": 0}

    def delivery(self, ctx):
        self._enter("delivery")
        self._write("snapshot.json")
        return {"snapshot": str(self.out / "snapshot.json")}

    def alert_rules(self, ctx):
        self._enter("alert_rules")
        return {"evaluated": 3, "emitted": 0, "skipped": 3}

    def _write(self, name: str) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / name).write_text(
            json.dumps({"strategy": "alpha", "symbols": ["600000.SH"]}, sort_keys=True),
            encoding="utf-8",
        )


def make_runner(backend: ScriptedBackend, settings: PipelineSettings | None = None):
    cfg = settings or PipelineSettings(max_retries=1)

    def run_pipeline(day: date, mode: str):
        pipeline = DailyPipeline(
            backend,
            cfg,
            run_store=InMemoryRunStore(),
            notifier=None,
        )
        return pipeline.run(day, mode=mode)

    return run_pipeline


# ---- 配置与 Cron ----


def test_scheduler_settings_defaults():
    cfg = SchedulerSettings()
    assert (cfg.hour, cfg.minute, cfg.timezone) == (15, 40, "Asia/Shanghai")
    assert cfg.coalesce is True
    assert cfg.max_instances == 1


def test_scheduler_settings_validation():
    with pytest.raises(ValueError):
        SchedulerSettings(hour=24)
    with pytest.raises(ValueError):
        SchedulerSettings(minute=60)
    with pytest.raises(ValueError):
        SchedulerSettings(misfire_grace_time=0)
    with pytest.raises(ValueError):
        SchedulerSettings(max_instances=0)
    with pytest.raises(ValueError):
        SchedulerSettings(timezone="Mars/Olympus")


def test_cron_registered_1540_weekdays():
    job = DailyPipelineScheduler(lambda day, mode: None, FakeCalendar())
    scheduler = build_scheduler(job)

    registered = scheduler.get_job("daily_pipeline")
    assert registered is not None
    fields = {
        field.name: [str(e) for e in field.expressions] for field in registered.trigger.fields
    }
    assert fields["hour"] == ["15"]
    assert fields["minute"] == ["40"]
    assert fields["day_of_week"] == ["mon-fri"]
    assert registered.max_instances == 1
    assert registered.coalesce is True


# ---- 日历驱动：交易日触发、周末/节假日不触发 ----


def test_weekend_and_holiday_do_not_trigger(tmp_path):
    runner = MagicMock()
    calendar = FakeCalendar(closed={HOLIDAY})
    job = DailyPipelineScheduler(runner, calendar)

    weekend = job.run_once(WEEKEND)
    holiday = job.run_once(HOLIDAY)
    trading = job.run_once(TRADING_DAY)

    assert weekend.triggered is False and weekend.reason == "non-trading-day"
    assert holiday.triggered is False
    assert weekend.ok is False
    assert trading.triggered is True
    assert runner.call_count == 1
    assert runner.call_args.args[0] == TRADING_DAY


def test_run_once_uses_local_today_by_default():
    runner = MagicMock()
    calendar = FakeCalendar()
    job = DailyPipelineScheduler(runner, calendar, today=lambda: TRADING_DAY)

    outcome = job.run_once()

    assert outcome.trade_date == TRADING_DAY
    runner.assert_called_once_with(TRADING_DAY, "scheduled")


# ---- 定时触发与手动触发结果一致 ----


def test_scheduled_matches_manual(tmp_path):
    manual_backend = ScriptedBackend(tmp_path / "manual")
    manual = make_runner(manual_backend)(TRADING_DAY, "manual")
    manual_bytes = (tmp_path / "manual" / "snapshot.json").read_bytes()

    scheduled_backend = ScriptedBackend(tmp_path / "scheduled")
    job = DailyPipelineScheduler(make_runner(scheduled_backend), FakeCalendar())
    outcome = job.run_once(TRADING_DAY)

    assert outcome.triggered is True
    assert outcome.result is not None
    assert outcome.result.status == manual.status == "done"
    assert outcome.result.signal_counts == manual.signal_counts == {1: 1}
    assert outcome.result.strategy_names == manual.strategy_names == {1: "alpha"}
    assert (tmp_path / "scheduled" / "snapshot.json").read_bytes() == manual_bytes
    assert outcome.ok is True


# ---- 失败重试 + 告警 + 进程稳定 ----


def test_pipeline_failure_retries_and_alerts(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(max_retries=2, alert_webhook_url="https://hook/global")
    backend = ScriptedBackend(tmp_path / "out", fail={"ingest": -1})

    def run_pipeline(day: date, mode: str):
        pipeline = DailyPipeline(
            backend,
            settings,
            run_store=InMemoryRunStore(),
            notifier=notifier,
        )
        return pipeline.run(day, mode=mode)

    job = DailyPipelineScheduler(run_pipeline, FakeCalendar())
    outcome = job.run_once(TRADING_DAY)

    assert outcome.triggered is True
    assert outcome.status == "failed"
    assert backend.attempts["ingest"] == 2
    assert len(notifier.messages) == 1
    webhook, text = notifier.messages[0]
    assert webhook == "https://hook/global"
    assert "failed" in text and "ingest" in text


def test_job_exception_is_caught_and_process_survives():
    notifier = RecordingNotifier()

    def boom(day: date, mode: str):
        raise RuntimeError("db down")

    job = DailyPipelineScheduler(
        boom,
        FakeCalendar(),
        notifier=notifier,
        alert_webhook_url="https://hook/global",
    )

    first = job.run_once(TRADING_DAY)
    second = job.run_once(TRADING_DAY)

    assert first.triggered is True and first.result is None
    assert first.status == "failed"
    assert "db down" in (first.reason or "")
    assert second.status == "failed"
    assert len(notifier.messages) == 2


def test_alert_failure_does_not_raise():
    notifier = RecordingNotifier()
    notifier.fail = True

    def boom(day: date, mode: str):
        raise RuntimeError("db down")

    job = DailyPipelineScheduler(
        boom,
        FakeCalendar(),
        notifier=notifier,
        alert_webhook_url="https://hook/global",
    )

    outcome = job.run_once(TRADING_DAY)
    assert outcome.status == "failed"


def test_failure_alert_routes_per_strategy(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(
        max_retries=1,
        alert_webhook_url="https://hook/global",
        strategy_webhooks={"alpha": "https://hook/a", "beta": "https://hook/b"},
    )
    backend = ScriptedBackend(tmp_path / "out", fail={"signals": -1})

    def run_pipeline(day: date, mode: str):
        pipeline = DailyPipeline(
            backend,
            settings,
            run_store=InMemoryRunStore(),
            notifier=notifier,
        )
        return pipeline.run(day, mode=mode)

    job = DailyPipelineScheduler(run_pipeline, FakeCalendar())
    outcome = job.run_once(TRADING_DAY)

    assert outcome.status == "degraded"
    hooks = [webhook for webhook, _ in notifier.messages]
    assert hooks == ["https://hook/global", "https://hook/a", "https://hook/b"]
    assert all("signals" in text for _, text in notifier.messages)


# ---- PG 交易日历 ----


def test_pg_calendar_reads_open_flag():
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

    cursor.fetchone.return_value = (True,)
    calendar = PgTradingCalendar(lambda: conn)
    assert calendar.is_trading_day(TRADING_DAY) is True
    conn.close.assert_called_once()

    cursor.fetchone.return_value = (False,)
    assert calendar.is_trading_day(WEEKEND) is False

    cursor.fetchone.return_value = None
    assert calendar.is_trading_day(date(1990, 1, 2)) is False


def test_missing_calendar_day_is_not_trading():
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    cursor.fetchone.return_value = None

    assert PgTradingCalendar(lambda: conn).is_trading_day(date(2039, 1, 1)) is False


# ---- 拉起物料 ----


def test_systemd_unit_exists():
    unit = Path(__file__).resolve().parents[1] / "deploy" / "quant-scheduler.service"
    text = unit.read_text(encoding="utf-8")
    assert "scripts.run_scheduler" in text
    assert "Restart=always" in text
    assert "EnvironmentFile" in text
