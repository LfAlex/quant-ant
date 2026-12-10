"""日终常驻调度进程（票 24）：交易日 15:40 触发主链路。

用法：
  .venv/bin/python -m scripts.run_scheduler                    # 常驻（Ctrl-C 退出）
  .venv/bin/python -m scripts.run_scheduler --hour 16 --minute 0
  .venv/bin/python -m scripts.run_scheduler --once --date 2026-10-29  # 立即跑一次

系统挂载：
  systemd --user 单元见 deploy/quant-scheduler.service
  nohup 方式：
    nohup .venv/bin/python -m scripts.run_scheduler >> logs/scheduler.out 2>&1 &

说明：
- 仅周一至周五由 Cron 唤醒；节假日再查 trade_calendar，非交易日直接跳过。
- 每次任务新建 PG 连接与 DailyPipeline；单次异常只记日志/告警，进程继续。
- 重试在 DailyPipeline 内完成（--max-retries）；告警与按策略路由见 .env 的 webhook 配置。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

from quant.core.config import Settings, get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.notify import build_router
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import DailyPipeline, PipelineResult, PipelineSettings
from quant.pipeline.notify import DingTalkNotifier
from quant.pipeline.scheduler import (
    DailyPipelineScheduler,
    PgTradingCalendar,
    SchedulerSettings,
    build_scheduler,
)


def _build_runner(
    data_dir: Path,
    pipeline_settings: PipelineSettings,
    *,
    settings: Settings,
    notifier: DingTalkNotifier,
) -> Callable[[date, str], PipelineResult]:
    def run_pipeline(day: date, mode: str) -> PipelineResult:
        with get_conn() as conn:
            router = build_router(settings, conn=conn)
            backend = DefaultBackend(conn, data_dir, pipeline_settings, notify_router=router)
            pipeline = DailyPipeline(
                backend,
                pipeline_settings,
                conn=conn,
                notifier=notifier,
                notify_router=router,
                log_dir=Path("logs") / "pipeline",
            )
            return pipeline.run(day, mode=mode)

    return run_pipeline


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hour", type=int, default=15)
    parser.add_argument("--minute", type=int, default=40)
    parser.add_argument("--timezone", default=None, help="默认取 QUANT_TIMEZONE")
    parser.add_argument("--strategies", nargs="*", default=None)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--skip-hit-tracking", action="store_true")
    parser.add_argument("--no-snapshot", action="store_true")
    parser.add_argument("--notify", action="store_true", help="成功后推送榜单摘要")
    parser.add_argument("--webhook", default=None, help="覆盖告警/推送 webhook")
    parser.add_argument("--once", action="store_true", help="立即执行一次后退出")
    parser.add_argument("--date", type=date.fromisoformat, default=None, help="配合 --once")
    parser.add_argument("--force", action="store_true", help="配合 --once：非交易日也执行")
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()
    webhook = args.webhook or settings.dingtalk_webhook_url

    pipeline_settings = PipelineSettings(
        strategies=tuple(args.strategies or ()),
        max_retries=args.max_retries,
        hit_tracking=not args.skip_hit_tracking,
        snapshot=not args.no_snapshot,
        alert_webhook_url=webhook,
        strategy_webhooks=settings.strategy_webhooks,
        notify_on_success=args.notify,
        refresh_stock_list=True,
    )
    notifier = DingTalkNotifier()
    runner = _build_runner(
        settings.data_dir, pipeline_settings, settings=settings, notifier=notifier
    )
    calendar = PgTradingCalendar()
    scheduler_settings = SchedulerSettings(
        hour=args.hour,
        minute=args.minute,
        timezone=args.timezone or settings.timezone,
    )
    job = DailyPipelineScheduler(
        runner,
        calendar,
        scheduler_settings,
        notifier=notifier,
        alert_webhook_url=webhook,
    )

    if args.once:
        target = args.date
        if target is not None and args.force:
            result = runner(target, "manual")
            print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
            return 0 if result.ok else 1
        outcome = job.run_once(target, mode="manual")
        if not outcome.triggered:
            print(f"{outcome.trade_date} 非交易日，未执行（--force 可强制）")
            return 2
        print(
            json.dumps(
                outcome.result.to_dict() if outcome.result else {"status": outcome.status},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if outcome.ok else 1

    scheduler = build_scheduler(job, scheduler_settings)
    job_info = scheduler.get_job("daily_pipeline")
    next_run = getattr(job_info, "next_run_time", None) if job_info is not None else None
    logger.info(
        "调度启动：交易日 {}:{:02d}（{}），下一次 {}",
        scheduler_settings.hour,
        scheduler_settings.minute,
        scheduler_settings.timezone,
        next_run or "启动后计算",
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("调度收到退出信号，停止")
        if scheduler.running:
            scheduler.shutdown(wait=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
