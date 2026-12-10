"""日终主链路 8 步手动触发（票 23）。

用法：
  .venv/bin/python -m scripts.run_pipeline --date 2026-10-29
  .venv/bin/python -m scripts.run_pipeline --date 2026-10-29 --mode scheduled --notify

说明：
- 同日重跑会覆盖 `pipeline_run` 中 (trade_date, data_snapshot_date) 记录，结果按快照日确定性重算。
- 非交易日默认拒绝执行；--force 可强制执行。
- 退出码：0 成功/降级；1 失败；2 非交易日或参数问题。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.notify import NotifyRouter, PgNotifyLog, build_router
from quant.notify.channels import DingTalkChannel
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import DailyPipeline, PipelineSettings
from quant.pipeline.notify import DingTalkNotifier


def _is_trading_day(conn, day: date) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT is_open FROM trade_calendar WHERE cal_date = %s", (day,))
        row = cur.fetchone()
    return bool(row[0]) if row is not None else False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today(), help="交易日")
    parser.add_argument("--mode", choices=("manual", "scheduled"), default="manual")
    parser.add_argument("--strategies", nargs="*", default=None, help="只跑指定策略名")
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument(
        "--daily-sync-workers",
        type=int,
        default=6,
        help="日线增量同步并行度；1 = 进程内串行（测试用）",
    )
    parser.add_argument("--skip-hit-tracking", action="store_true")
    parser.add_argument("--no-snapshot", action="store_true")
    parser.add_argument("--notify", action="store_true", help="成功后推送榜单摘要")
    parser.add_argument("--webhook", default=None, help="覆盖告警/推送 webhook")
    parser.add_argument("--force", action="store_true", help="非交易日也执行")
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()

    with get_conn() as conn:
        if not args.force and not _is_trading_day(conn, args.date):
            logger.error("{} 不是交易日（或日历缺该日期）；--force 可强制执行", args.date)
            return 2

        pipeline_settings = PipelineSettings(
            strategies=tuple(args.strategies or ()),
            max_retries=args.max_retries,
            hit_tracking=not args.skip_hit_tracking,
            snapshot=not args.no_snapshot,
            daily_sync_workers=args.daily_sync_workers,
            refresh_stock_list=True,
            alert_webhook_url=args.webhook or settings.dingtalk_webhook_url,
            strategy_webhooks=settings.strategy_webhooks,
            notify_on_success=args.notify,
        )
        if args.webhook:
            router = NotifyRouter(
                [DingTalkChannel(args.webhook)],
                log=PgNotifyLog(conn),
                dedupe=settings.notify_dedupe,
            )
        else:
            router = build_router(settings, conn=conn)
        backend = DefaultBackend(conn, settings.data_dir, pipeline_settings, notify_router=router)
        pipeline = DailyPipeline(
            backend,
            pipeline_settings,
            conn=conn,
            notifier=DingTalkNotifier(),
            notify_router=router,
            log_dir=Path("logs") / "pipeline",
        )
        result = pipeline.run(args.date, mode=args.mode)

    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
