"""沪深300 成分月度快照入库（baostock 历史任意日期）。

用法：
  .venv/bin/python -m scripts.ingest_index_members --start 2025-01-01 --end 2026-10-31
  .venv/bin/python -m scripts.ingest_index_members --start 2025-01-01 --end 2025-12-31 --force
  .venv/bin/python -m scripts.ingest_index_members --start 2025-01-01 --end 2025-12-31 --dry-run

默认跳过已存在的月份，可重复执行补齐缺失月份。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.index_members import (
    CSI300,
    list_member_snapshots,
    normalize_member_snapshot,
    snapshot_path,
    store_member_snapshot,
)
from quant.data.ingestion.baostock_adapter import BaostockAdapter


def _month_last(day: date) -> date:
    if day.month == 12:
        return date(day.year, 12, 31)
    return date(day.year, day.month + 1, 1) - timedelta(days=1)


def _load_open_days(start: date, end: date) -> list[date]:
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT cal_date FROM trade_calendar
                WHERE cal_date BETWEEN %s AND %s AND is_open
                ORDER BY cal_date
                """,
                (start, end),
            )
            return [row[0] for row in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001 - 无日历时退回自然月末
        logger.warning("读取交易日历失败（{}），按自然月末抓取", exc)
        return []


def monthly_snapshot_dates(
    start: date,
    end: date,
    open_days: Iterable[date] = (),
) -> list[date]:
    """区间内每月一个快照日：取当月最后一个交易日，缺日历时取自然月末。"""
    if start > end:
        raise ValueError(f"开始日 {start} 晚于结束日 {end}")
    by_month: dict[tuple[int, int], date] = {}
    for day in open_days:
        if start <= day <= end:
            key = (day.year, day.month)
            if key not in by_month or day > by_month[key]:
                by_month[key] = day

    dates: list[date] = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        key = (cursor.year, cursor.month)
        fallback = min(_month_last(cursor), end)
        dates.append(by_month.get(key, fallback))
        cursor = _month_last(cursor) + timedelta(days=1)
    return dates


def missing_months(
    data_dir: Path | str,
    expected: Sequence[date],
    index_code: str = CSI300,
) -> list[date]:
    existing = set(list_member_snapshots(Path(data_dir), index_code))
    return [day for day in expected if day not in existing]


def ingest_monthly_snapshots(
    data_dir: Path | str,
    dates: Sequence[date],
    *,
    fetch: Callable[[date], pd.DataFrame],
    force: bool = False,
    index_code: str = CSI300,
) -> dict[str, list[date]]:
    """逐月抓取并落盘，返回 fetched/skipped/failed。"""
    root = Path(data_dir)
    fetched: list[date] = []
    skipped: list[date] = []
    failed: list[date] = []
    for day in dates:
        path = snapshot_path(root, day, index_code)
        if path.exists() and not force:
            skipped.append(day)
            continue
        try:
            snapshot = fetch(day)
            store_member_snapshot(root, snapshot, index_code=index_code, snap_date=day)
            fetched.append(day)
            logger.info("{} 成分快照已写入（{} 只）", day, len(snapshot))
        except Exception as exc:  # noqa: BLE001 - 单月失败不阻塞其余月份
            failed.append(day)
            logger.error("{} 成分快照失败：{}: {}", day, type(exc).__name__, exc)
    return {"fetched": fetched, "skipped": skipped, "failed": failed}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    today = date.today()
    parser = argparse.ArgumentParser(description="沪深300 成分月度快照入库")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2019, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=today)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--index-code", default=CSI300)
    parser.add_argument("--force", action="store_true", help="已存在的月份也重新抓取")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划与缺失月份")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    setup_logger()
    args = _parse_args(argv)
    if args.index_code != CSI300:
        logger.error("baostock 历史成分查询仅支持沪深300，收到 {}", args.index_code)
        return 1

    open_days = _load_open_days(args.start, args.end)
    dates = monthly_snapshot_dates(args.start, args.end, open_days)
    missing = missing_months(args.data_dir, dates, args.index_code)

    if args.dry_run:
        logger.info("计划 {} 个月份，缺失 {} 个月份", len(dates), len(missing))
        for day in missing:
            print(day.isoformat())
        return 0

    adapter = BaostockAdapter()

    def fetch(day: date) -> pd.DataFrame:
        raw = adapter.fetch_index_members(day)
        return normalize_member_snapshot(
            raw, index_code=args.index_code, snap_date=day, source="baostock:hs300"
        )

    try:
        result = ingest_monthly_snapshots(
            args.data_dir,
            dates,
            fetch=fetch,
            force=args.force,
            index_code=args.index_code,
        )
    finally:
        adapter.logout()

    remaining = missing_months(args.data_dir, dates, args.index_code)
    logger.info(
        "完成：新增 {} / 跳过 {} / 失败 {}；区间快照缺失 {} 个月",
        len(result["fetched"]),
        len(result["skipped"]),
        len(result["failed"]),
        len(remaining),
    )
    if remaining:
        print("缺失月份：" + ", ".join(day.isoformat() for day in remaining))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
