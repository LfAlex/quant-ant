"""按上榜原因修复龙虎榜历史数据（一次性/可重跑）。

2026-11-28 起 ``top_traders`` 主键改为 (trade_date, symbol, reason, seat_name)。
迁移前的入库会把同日多张榜（如「日换手 20%」+「连续三日累计 20%」）按席位
合并成一行，金额失真；本脚本重抓区间内「同日命中多张榜」的个股，按原因
重新写入汇总与席位（单张榜的个股不受旧合并影响，跳过以节省请求）。

用法：
  .venv/bin/python -m scripts.repair_lhb_multi_reason --start 2026-11-01 --end 2026-11-27
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from datetime import date

import akshare as ak

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.base import RateLimiter, call_with_backoff
from quant.data.top_traders import (
    _safe_str,
    _summary_record,
    fetch_seat_records,
    store_top_traders,
)


def _trade_days(conn, start: date, end: date) -> list[date]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cal_date FROM trade_calendar
            WHERE cal_date BETWEEN %s AND %s AND is_open
            ORDER BY cal_date
            """,
            (start, end),
        )
        return [row[0] for row in cur.fetchall()]


def repair_day(day: date, limiter: RateLimiter) -> tuple[int, int]:
    def _fetch():
        limiter.wait()
        return ak.stock_lhb_detail_em(
            start_date=day.strftime("%Y%m%d"), end_date=day.strftime("%Y%m%d")
        )

    frame = call_with_backoff(_fetch)
    if frame is None or frame.empty:
        return 0, 0

    summaries = defaultdict(list)
    for _, row in frame.iterrows():
        record = _summary_record(row, day)
        if record is not None:
            summaries[record.symbol].append(record)

    touched = 0
    stored = 0
    for symbol, records in summaries.items():
        reasons = {(_safe_str(record.reason) or "") for record in records}
        if len(reasons) < 2:
            continue
        seats = fetch_seat_records(symbol, day, limiter=limiter)
        with get_conn() as conn:
            stored += store_top_traders(conn, records + seats.records)
            conn.commit()
        touched += 1
    return touched, stored


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    setup_logger()

    with get_conn() as conn:
        days = _trade_days(conn, args.start, args.end)
    limiter = RateLimiter(0.5)
    total_stocks = 0
    total_rows = 0
    for day in days:
        try:
            stocks, rows = repair_day(day, limiter)
        except Exception as exc:  # noqa: BLE001 - 单日失败继续
            logger.error("{} 修复失败：{}", day, exc)
            continue
        total_stocks += stocks
        total_rows += rows
        logger.info("{} 多榜个股 {} 只，写入 {} 行", day, stocks, rows)
    logger.info("完成：{} 只多榜个股，写入 {} 行", total_stocks, total_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
