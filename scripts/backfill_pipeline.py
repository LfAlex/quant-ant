"""日终主链路历史缺口补跑：把缺失交易日排成单日任务，交给任务中心串行执行。

不把循环塞进 #181 的原因：
- #181 每晚 20:00 跑当天，单日就要 40 分钟以上；再串行补几天会拖到凌晨，
  挤掉当晚的 SLA，而且一旦中间失败整批一起卡住。
- `daily_pipeline` 在 dispatcher 里的并发度是 1，**排 N 个任务本身就是串行的**，
  每个日期还有独立进度、独立失败记录，可以在任务中心单独重试。

所以补跑 = 「发现缺口 → 入队 N 个单日任务」，执行权交给常驻服务的 dispatcher。

用法：
  .venv/bin/python -m scripts.backfill_pipeline --dry-run          # 只看缺口
  .venv/bin/python -m scripts.backfill_pipeline                   # 排队最近 5 天缺口
  .venv/bin/python -m scripts.backfill_pipeline --start 2026-11-01 --end 2026-11-26
  .venv/bin/python -m scripts.backfill_pipeline --limit 2 --wait   # 排 2 天并等跑完
  .venv/bin/python -m scripts.backfill_pipeline --include-degraded # 连降级完成的日子也重跑

注意：任务由常驻 API 服务的 dispatcher 消费，脚本本身不执行链路；服务没起时任务只会排队。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date, timedelta

from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.core.db import connect
from quant.core.logger import logger, setup_logger
from quant.tasks.service import TaskService

FINISHED_STATUSES = ("succeeded", "failed", "cancelled")
# degraded 表示链路跑完了、只是有告警，默认算「已完成」；--redo-degraded 才重跑。
DONE_STATUSES = ("done", "degraded")
STRICT_DONE_STATUSES = ("done",)


def missing_dates(
    conn: Connection,
    start: date,
    end: date,
    *,
    redo_degraded: bool = False,
) -> list[date]:
    """窗口内开市、但没有任何成功主链路运行记录的交易日。"""
    accepted = STRICT_DONE_STATUSES if redo_degraded else DONE_STATUSES
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cal.cal_date
              FROM trade_calendar cal
             WHERE cal.is_open
               AND cal.cal_date BETWEEN %s AND %s
               AND NOT EXISTS (
                   SELECT 1 FROM pipeline_run run
                    WHERE run.trade_date = cal.cal_date
                      AND run.status = ANY(%s)
               )
             ORDER BY cal.cal_date
            """,
            (start, end, list(accepted)),
        )
        return [row[0] for row in cur.fetchall()]


def queued_dates(conn: Connection) -> set[date]:
    """已在队列/运行中的日期，避免重复入队。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT (params->>'trade_date')::date
              FROM task_run
             WHERE kind = 'daily_pipeline'
               AND status IN ('queued', 'running')
               AND params ? 'trade_date'
            """
        )
        return {row[0] for row in cur.fetchall()}


def enqueue(
    tasks: TaskService,
    days: list[date],
    *,
    fund_flow_backfill_days: int,
) -> list[int]:
    created: list[int] = []
    for day in days:
        task = tasks.create(
            name=f"日终链路补跑 {day.isoformat()}",
            kind="daily_pipeline",
            params={
                "trade_date": day.isoformat(),
                "mode": "manual",
                "force": False,
                "fund_flow_backfill_days": fund_flow_backfill_days,
            },
        )
        created.append(int(task["task_id"]))
        logger.info("已入队 {}（task_id={}）", day, task["task_id"])
    return created


def wait_all(
    tasks: TaskService, task_ids: list[int], *, poll_seconds: float = 30.0
) -> dict[int, str]:
    remaining = set(task_ids)
    status: dict[int, str] = {}
    while remaining:
        for task_id in list(remaining):
            task = tasks.get(task_id)
            current = str(task["status"])
            if current in FINISHED_STATUSES:
                status[task_id] = current
                remaining.discard(task_id)
                logger.info("task {} 结束：{}", task_id, current)
        if not remaining:
            break
        time.sleep(poll_seconds)
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="日终主链路历史缺口补跑")
    parser.add_argument("--start", type=date.fromisoformat, help="窗口开始（默认 end 往前 60 天）")
    parser.add_argument(
        "--end",
        type=date.fromisoformat,
        default=date.today() - timedelta(days=1),
        help="窗口结束，默认昨天（当天由定时任务负责，不该算缺口）",
    )
    parser.add_argument("--limit", type=int, default=5, help="本次最多补几个交易日，默认 5")
    parser.add_argument("--dry-run", action="store_true", help="只列出缺口，不入队")
    parser.add_argument(
        "--redo-degraded",
        action="store_true",
        help="把 status=degraded 的日期也当缺口重跑（默认算已完成）",
    )
    parser.add_argument(
        "--fund-flow-backfill-days",
        type=int,
        default=0,
        help="资金流回补窗口；补历史默认 0，沿用库里已有数据",
    )
    parser.add_argument("--wait", action="store_true", help="入队后轮询到全部结束")
    parser.add_argument("--poll", type=float, default=30.0, help="--wait 轮询间隔秒数")
    parser.add_argument(
        "--oldest-first",
        action="store_true",
        help="从最旧的缺口开始补（默认补最近的，近期数据对决策更有价值）",
    )
    args = parser.parse_args()

    start = args.start or (args.end - timedelta(days=60))
    if start > args.end:
        parser.error("--start 不能晚于 --end")
    if args.limit < 1:
        parser.error("--limit 至少为 1")

    setup_logger()
    get_settings()
    conn = connect()
    try:
        gaps = missing_dates(conn, start, args.end, redo_degraded=args.redo_degraded)
        queued = queued_dates(conn)
    finally:
        conn.close()

    pending = [day for day in gaps if day not in queued]
    prepared = [day for day in gaps if day in queued]

    logger.info(
        "窗口 {} ~ {}：缺口 {} 天，其中 {} 天已在队列，可补 {} 天",
        start,
        args.end,
        len(gaps),
        len(prepared),
        len(pending),
    )
    if prepared:
        logger.info("已在队列，跳过：{}", ", ".join(str(day) for day in prepared))
    if not pending:
        logger.info("没有需要补跑的交易日")
        return 0

    selected = pending[: args.limit] if args.oldest_first else pending[::-1][: args.limit]
    selected = sorted(selected)
    logger.info("本次选中 {} 天：{}", len(selected), ", ".join(str(day) for day in selected))
    if args.dry_run:
        logger.info("--dry-run：仅预览，未入队")
        return 0

    tasks = TaskService()
    ids = enqueue(tasks, selected, fund_flow_backfill_days=args.fund_flow_backfill_days)
    logger.info(
        "已入队 {} 个任务：{}；由常驻服务 dispatcher 串行执行（daily_pipeline 并发度 1）",
        len(ids),
        ids,
    )
    if args.wait:
        status = wait_all(tasks, ids, poll_seconds=args.poll)
        failed = [task_id for task_id, state in status.items() if state != "succeeded"]
        if failed:
            logger.error("补跑结束，失败/取消 {} 个：{}", len(failed), failed)
            return 1
        logger.info("补跑结束，全部成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
