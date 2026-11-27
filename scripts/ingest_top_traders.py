"""龙虎榜入库脚本。

用法：
  .venv/bin/python -m scripts.ingest_top_traders --date 2024-10-08
  .venv/bin/python -m scripts.ingest_top_traders --range 2024-01-01 2024-01-31
  .venv/bin/python -m scripts.ingest_top_traders --backfill 2015-01-01 2026-10-30

--date/--range 逐日抓席位明细；--backfill 走东财区间接口，只入库个股当日
净买额汇总（seat_name 为空），11 年历史只需约 12 次请求。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.top_traders import (
    LHB_START,
    fetch_top_traders,
    fetch_top_traders_range,
    store_top_traders,
)


def _backfill(start: date, end: date) -> int:
    """按自然年切片调用区间接口：一次返回该区间全部交易日的汇总行。"""
    if end < start:
        logger.error("--backfill 区间非法：{} > {}", start, end)
        return 2

    total = 0
    empty_years: list[int] = []
    for year in range(start.year, end.year + 1):
        chunk_start = max(start, date(year, 1, 1))
        chunk_end = min(end, date(year, 12, 31))
        if chunk_start < LHB_START:
            logger.warning("跳过 {}（早于龙虎榜起始日 {}）", year, LHB_START)
            continue
        records = fetch_top_traders_range(chunk_start, chunk_end)
        with get_conn() as conn:
            total += store_top_traders(conn, records)
        logger.info(
            "{} 回补：{} 条 / {} 个交易日",
            year,
            len(records),
            len({r.trade_date for r in records}),
        )
        if not records:
            empty_years.append(year)

    logger.info("完成：共 {} 条龙虎榜历史汇总入库", total)
    if empty_years:
        logger.error("以下年份空返回：{}——空返回不判定为通过", empty_years)
        return 1
    return 0 if total else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--date", type=date.fromisoformat, help="指定日期")
    group.add_argument("--range", nargs=2, metavar=("START", "END"), help="日期范围")
    group.add_argument(
        "--backfill",
        nargs=2,
        metavar=("START", "END"),
        help="按年走区间接口回补历史（只入库净买额汇总，不逐股抓席位）",
    )
    args = parser.parse_args()

    setup_logger()

    if args.backfill:
        return _backfill(date.fromisoformat(args.backfill[0]), date.fromisoformat(args.backfill[1]))

    if args.date:
        dates = [args.date]
    else:
        start = date.fromisoformat(args.range[0])
        end = date.fromisoformat(args.range[1])
        dates = []
        d = start
        while d <= end:
            dates.append(d)
            d += timedelta(days=1)

    total = 0
    for dt in dates:
        if dt < LHB_START:
            logger.warning("跳过 {}（早于龙虎榜起始日 {}）", dt, LHB_START)
            continue

        logger.info("拉取 {} 龙虎榜...", dt)
        records = fetch_top_traders(dt)
        logger.info("  {} 条记录", len(records))

        with get_conn() as conn:
            n = store_top_traders(conn, records)
            total += n

    logger.info("完成：共 {} 条龙虎榜记录入库", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
