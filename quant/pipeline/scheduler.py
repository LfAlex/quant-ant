"""常驻调度：交易日固定时刻触发日终主链路（票 24）。

- 独立进程，不依赖 FastAPI；CronTrigger 只在周一至周五触发，节假日由交易日历二次判定。
- 每次触发新建 PG 连接与 `DailyPipeline`，避免长连接失效；异常只影响当次任务，进程继续。
- 重试在 `DailyPipeline` 内完成（max_retries）；失败/降级告警走钉钉 webhook，
  配置了 `strategy_webhooks` 时按策略一策略一机器人路由。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.base import BaseScheduler
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from psycopg.connection import Connection

from quant.core.db import connect
from quant.core.logger import logger
from quant.pipeline.daily import PipelineResult

JOB_ID = "daily_pipeline"


@dataclass(frozen=True)
class SchedulerSettings:
    """调度参数（时间均为 Asia/Shanghai 本地时间）。"""

    hour: int = 15
    minute: int = 40
    timezone: str = "Asia/Shanghai"
    misfire_grace_time: int = 3600
    coalesce: bool = True
    max_instances: int = 1

    def __post_init__(self) -> None:
        if not 0 <= self.hour <= 23:
            raise ValueError("hour 必须在 0~23 内")
        if not 0 <= self.minute <= 59:
            raise ValueError("minute 必须在 0~59 内")
        if self.misfire_grace_time < 1:
            raise ValueError("misfire_grace_time 至少 1 秒")
        if self.max_instances < 1:
            raise ValueError("max_instances 至少为 1")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"未知时区：{self.timezone}") from exc


class TradingCalendar(Protocol):
    """交易日判定。"""

    def is_trading_day(self, day: date) -> bool: ...


class PgTradingCalendar:
    """基于 trade_calendar 表的交易日历；每次查询独立连接，断线可自愈。"""

    def __init__(self, connect_fn: Callable[[], Connection] = connect) -> None:
        self._connect = connect_fn

    def is_trading_day(self, day: date) -> bool:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT is_open FROM trade_calendar WHERE cal_date = %s", (day,))
                row = cur.fetchone()
            return bool(row[0]) if row is not None else False
        finally:
            conn.close()


@dataclass
class JobOutcome:
    """一次调度触发的结果。"""

    trade_date: date
    triggered: bool
    status: str | None = None
    reason: str | None = None
    result: PipelineResult | None = None

    @property
    def ok(self) -> bool:
        return self.triggered and self.result is not None and self.result.ok


PipelineRunner = Callable[[date, str], PipelineResult]


class DailyPipelineScheduler:
    """把交易日判定 + 主链路执行 + 顶层异常告警串起来，供 APScheduler 调用。"""

    def __init__(
        self,
        run_pipeline: PipelineRunner,
        calendar: TradingCalendar,
        settings: SchedulerSettings | None = None,
        *,
        notifier: Any = None,
        alert_webhook_url: str | None = None,
        today: Callable[[], date] | None = None,
    ) -> None:
        self.run_pipeline = run_pipeline
        self.calendar = calendar
        self.settings = settings or SchedulerSettings()
        self.notifier = notifier
        self.alert_webhook_url = alert_webhook_url
        self._today = today or self._local_today

    def _local_today(self) -> date:
        return datetime.now(ZoneInfo(self.settings.timezone)).date()

    def run_once(self, day: date | None = None, *, mode: str = "scheduled") -> JobOutcome:
        trade_date = day or self._today()
        if not self.calendar.is_trading_day(trade_date):
            logger.info("{} 非交易日，跳过节后终链路", trade_date)
            return JobOutcome(trade_date=trade_date, triggered=False, reason="non-trading-day")

        try:
            result = self.run_pipeline(trade_date, mode)
        except Exception as exc:  # noqa: BLE001 - 常驻进程不能因单次任务异常退出
            logger.exception("{} 日终链路异常：{}", trade_date, exc)
            self._alert(trade_date, exc)
            return JobOutcome(
                trade_date=trade_date,
                triggered=True,
                status="failed",
                reason=f"{type(exc).__name__}: {exc}",
            )

        logger.info("{} 日终链路完成：{}，信号 {}", trade_date, result.status, result.signal_counts)
        return JobOutcome(
            trade_date=trade_date,
            triggered=True,
            status=result.status,
            result=result,
        )

    def _alert(self, trade_date: date, exc: Exception) -> None:
        if self.notifier is None or not self.alert_webhook_url:
            return
        text = f"日终调度 {trade_date} 失败：{type(exc).__name__}: {exc}"
        try:
            self.notifier.send(self.alert_webhook_url, text)
        except Exception as notify_error:  # noqa: BLE001 - 告警失败不影响进程
            logger.error("调度告警发送失败：{}", notify_error)


def build_scheduler(
    scheduler_runner: DailyPipelineScheduler,
    settings: SchedulerSettings | None = None,
) -> BaseScheduler:
    """构造只含日终任务的阻塞调度器（未启动）。"""
    cfg = scheduler_runner.settings if settings is None else settings
    scheduler = BlockingScheduler(timezone=cfg.timezone)
    scheduler.add_job(
        scheduler_runner.run_once,
        CronTrigger(
            day_of_week="mon-fri",
            hour=cfg.hour,
            minute=cfg.minute,
            timezone=cfg.timezone,
        ),
        id=JOB_ID,
        name="日终主链路",
        coalesce=cfg.coalesce,
        max_instances=cfg.max_instances,
        misfire_grace_time=cfg.misfire_grace_time,
        replace_existing=True,
    )
    return scheduler
