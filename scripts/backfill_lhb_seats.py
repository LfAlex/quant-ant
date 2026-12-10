"""龙虎榜席位明细历史补采（可中断、可续跑）。

用法：
  .venv/bin/python -m scripts.backfill_lhb_seats --dry-run
  .venv/bin/python -m scripts.backfill_lhb_seats --start 2015-01-01 --end 2026-11-27
  .venv/bin/python -m scripts.backfill_lhb_seats --date 2016-01-05
  nohup .venv/bin/python -m scripts.backfill_lhb_seats > data/lhb_seat_backfill.log 2>&1 &

补采只写入席位明细行（seat_name 非空，按主键 upsert），不删除已有汇总行；
进度记录在 ``lhb_seat_backfill``，中断后直接重跑即可从断点继续。按交易日
分批提交，单日抓取失败只写台账，不影响其他日期。

历史增量曾把东财买卖两榜的同一席位金额相加（金额翻倍）；修复聚合口径后，
用 ``--recheck --start 2026-09-28 --end 2026-11-27`` 重抓这批已有席位行。
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter, defaultdict
from datetime import date

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.lhb_seat_backfill import (
    BackfillStats,
    SeatJob,
    count_pending,
    pending_jobs,
    reset_errors,
    run_backfill,
)
from quant.data.top_traders import LHB_START


def _group_by_day(jobs: list[SeatJob]) -> dict[date, list[SeatJob]]:
    grouped: dict[date, list[SeatJob]] = defaultdict(list)
    for job in jobs:
        grouped[job.trade_date].append(job)
    return dict(sorted(grouped.items()))


def _format_eta(seconds: float) -> str:
    if seconds <= 0:
        return "-"
    hours, rem = divmod(int(seconds), 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m"


def _dry_run(start: date, end: date, *, include_existing: bool = False, qps: float = 8.0) -> int:
    with get_conn() as conn:
        total = count_pending(conn, start, end, include_existing=include_existing)
        jobs = pending_jobs(conn, start, end, include_existing=include_existing)
    by_year = Counter(job.trade_date.year for job in jobs)
    by_day = Counter(job.trade_date for job in jobs)
    logger.info("待补采席位：{} 个 (日期, 个股)，覆盖 {} 个交易日", total, len(by_day))
    if total:
        logger.info("日期范围：{} ~ {}", min(by_day), max(by_day))
        for year in sorted(by_year):
            logger.info("  {}: {} 个", year, by_year[year])
        estimate = total * 2 / max(qps, 0.1) / 3600
        logger.info("按 {:.0f} qps 估算约 {:.1f} 小时", qps, estimate)
    return 0


def _run(
    start: date,
    end: date,
    *,
    limit: int,
    workers: int,
    qps: float,
    max_attempts: int,
    include_existing: bool = False,
) -> int:
    with get_conn() as conn:
        jobs = pending_jobs(
            conn,
            start,
            end,
            max_attempts=max(1, max_attempts),
            include_existing=include_existing,
        )
        if not jobs:
            logger.info("没有待补采任务（{} ~ {}）", start, end)
            return 0
        grouped = _group_by_day(jobs)
        logger.info(
            "待补采席位：{} 个，覆盖 {} 个交易日；workers={} qps={}",
            len(jobs),
            len(grouped),
            workers,
            qps,
        )

        budget = limit if limit > 0 else len(jobs)
        done_jobs = 0
        totals = BackfillStats()
        started = time.monotonic()
        for index, (day, day_jobs) in enumerate(grouped.items(), start=1):
            remaining = budget - done_jobs
            if remaining <= 0:
                break
            batch = day_jobs[:remaining]
            stats = run_backfill(
                conn,
                batch,
                workers=workers,
                min_interval=1.0 / qps if qps > 0 else 0.125,
            )
            conn.commit()
            done_jobs += stats.jobs
            totals.merge(stats)

            elapsed = time.monotonic() - started
            rate = done_jobs / elapsed if elapsed > 0 else 0.0
            eta = (budget - done_jobs) / rate if rate > 0 else 0.0
            logger.info(
                "[{}/{}] {}：任务 {}，入库 {}，无席位 {}，失败 {}，席位行 {}；"
                "累计 {}/{}，{:.1f} 个/秒，预计剩余 {}",
                index,
                len(grouped),
                day,
                stats.jobs,
                stats.stored,
                stats.no_seat,
                stats.errors,
                stats.rows,
                done_jobs,
                budget,
                rate,
                _format_eta(eta),
            )

        logger.info(
            "完成本轮：任务 {}，成功 {}，无席位 {}，失败 {}，席位行 {}；"
            "未完成任务重跑本命令即可续采",
            totals.jobs,
            totals.stored,
            totals.no_seat,
            totals.errors,
            totals.rows,
        )
        if totals.errors:
            return 1
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=LHB_START)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--date", type=date.fromisoformat, help="只补采单个交易日")
    parser.add_argument("--limit", type=int, default=0, help="本轮最多处理的任务数，0 表示不限")
    parser.add_argument("--workers", type=int, default=8, help="并发抓取线程数")
    parser.add_argument("--qps", type=float, default=8.0, help="全作业请求速率上限")
    parser.add_argument("--max-attempts", type=int, default=3, help="失败任务的最大尝试次数")
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="把区间内已标记 error 的任务重置为可重试",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="重抓「已有席位行但台账无记录」的任务（修复历史聚合口径后使用）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计待补采任务")
    args = parser.parse_args()
    setup_logger()

    start = args.date or args.start
    end = args.date or args.end
    if end < start:
        logger.error("区间非法：{} > {}", start, end)
        return 2
    if start < LHB_START:
        start = LHB_START
    if args.qps <= 0 or args.workers < 1 or args.max_attempts < 0:
        logger.error("参数非法：qps / workers / max-attempts")
        return 2

    if args.dry_run:
        return _dry_run(start, end, include_existing=args.recheck, qps=args.qps)

    if args.retry_errors:
        with get_conn() as conn:
            reset = reset_errors(conn, start, end)
            conn.commit()
        logger.info("已重置 {} 个 error 任务为可重试", reset)

    return _run(
        start,
        end,
        limit=args.limit,
        workers=args.workers,
        qps=args.qps,
        max_attempts=args.max_attempts,
        include_existing=args.recheck,
    )


if __name__ == "__main__":
    sys.exit(main())
