"""全量回溯脚本：2007-01-01 至今，断点续传。

进度文件：data/backfill_progress.jsonl（每完成一个 symbol 追加一行）
失败清单：data/backfill_failures.jsonl

用法：
  .venv/bin/python -m scripts.backfill_all
  .venv/bin/python -m scripts.backfill_all --start 2020-01-01 --end 2024-12-31
  .venv/bin/python -m scripts.backfill_all --category daily  # 只跑日线
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.calendar import store_calendar
from quant.data.delisting import fetch_delisting_list, store_delisting
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.orchestrator import SourceOrchestrator
from quant.data.reconcile import (
    check_calendar_gaps,
    fill_calendar_gaps,
    run_full_missing_report,
    save_report,
    summarize_reports,
)
from quant.data.status import extract_status_from_daily, store_status
from quant.data.store import store_daily

BACKFILL_START = date(2007, 1, 1)
DATA_DIR = Path("data")
PROGRESS_FILE = DATA_DIR / "backfill_progress.jsonl"
FAILURE_FILE = DATA_DIR / "backfill_failures.jsonl"
REPORT_FILE = DATA_DIR / "backfill_report.json"

CATEGORIES = [
    "calendar",
    "stock_list",
    "daily",
    "status",
    "delisting",
    "reconcile",
    "financials",
    "events",
    "valuation",
    "industry",
    "fund_flow",
]


def _load_completed_symbols() -> set[str]:
    if not PROGRESS_FILE.exists():
        return set()
    completed = set()
    for line in PROGRESS_FILE.read_text().strip().splitlines():
        if line:
            try:
                entry = json.loads(line)
                if entry.get("status") == "done":
                    completed.add(entry["symbol"])
            except (json.JSONDecodeError, KeyError):
                continue
    return completed


def _log_progress(symbol: str, category: str, status: str, elapsed: float = 0) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "symbol": symbol,
        "category": category,
        "status": status,
        "elapsed_sec": round(elapsed, 2),
        "timestamp": datetime.now().isoformat(),
    }
    with PROGRESS_FILE.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _log_failure(symbol: str, category: str, error: str) -> None:
    FAILURE_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "symbol": symbol,
        "category": category,
        "error": error,
        "timestamp": datetime.now().isoformat(),
    }
    with FAILURE_FILE.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _get_all_symbols(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol")
        return [row[0] for row in cur.fetchall()]


def run_calendar_backfill(start: date, end: date) -> None:
    """回溯交易日历。"""
    logger.info("== 交易日历回溯 ==")
    t0 = time.monotonic()

    bao = BaostockAdapter()
    try:
        from quant.data.ingestion.akshare_adapter import AkShareAdapter

        ak = AkShareAdapter()

        ak_cal = ak.fetch_calendar()
        bao_cal = bao.fetch_calendar()

        from quant.data.calendar import union_calendar

        merged = union_calendar(ak_cal["trade_date"].tolist(), bao_cal)

        with get_conn() as conn:
            n = store_calendar(conn, merged)

            gaps = check_calendar_gaps(conn, start, end)
            if gaps:
                logger.warning("发现 {} 个日历缺口，自动补拉", len(gaps))
                fill_calendar_gaps(conn, gaps)

        logger.info("日历回溯完成：{} 行，耗时 {:.1f}s", n, time.monotonic() - t0)
    finally:
        bao.logout()


def run_daily_backfill(
    symbols: list[str],
    start: date,
    end: date,
    completed: set[str],
) -> None:
    """回溯日线数据（断点续传）。"""
    logger.info("== 日线回溯：{} 只股票 ==", len(symbols))
    t0 = time.monotonic()

    orchestrator = SourceOrchestrator()
    done = 0
    failed = 0

    for symbol in symbols:
        if symbol in completed:
            continue

        st = time.monotonic()
        try:
            df, source = orchestrator.fetch_daily(symbol, start, end)
            if df.empty:
                logger.warning("{} 无数据", symbol)
            else:
                store_daily(DATA_DIR, symbol, df)
                _log_progress(symbol, "daily", "done", time.monotonic() - st)
                done += 1
                if done % 100 == 0:
                    pct = done / len(symbols) * 100
                    logger.info("  进度：{}/{} ({:.1f}%)", done, len(symbols), pct)
        except Exception as e:
            logger.error("{} 日线拉取失败: {}", symbol, e)
            _log_failure(symbol, "daily", str(e))
            failed += 1

    elapsed = time.monotonic() - t0
    logger.info("日线回溯完成：成功 {}，失败 {}，耗时 {:.1f}s", done, failed, elapsed)


def run_status_backfill(
    symbols: list[str],
    start: date,
    end: date,
) -> None:
    """回溯状态宽表（从 baostock 日线提取 tradestatus/isST）。"""
    logger.info("== 状态宽表回溯 ==")
    t0 = time.monotonic()

    bao = BaostockAdapter()
    total = 0
    try:
        with get_conn() as conn:
            for symbol in symbols:
                try:
                    df = bao.fetch_daily(symbol, start, end)
                    if df.empty:
                        continue
                    records = extract_status_from_daily(df, symbol)
                    n = store_status(conn, records)
                    total += n
                except Exception as e:
                    logger.warning("{} 状态拉取失败: {}", symbol, e)
                    _log_failure(symbol, "status", str(e))
    finally:
        bao.logout()

    logger.info("状态回溯完成：{} 条记录，耗时 {:.1f}s", total, time.monotonic() - t0)


def run_delisting_backfill() -> None:
    """回溯退市列表。"""
    logger.info("== 退市列表回溯 ==")
    t0 = time.monotonic()

    records = fetch_delisting_list()
    with get_conn() as conn:
        n = store_delisting(conn, records)

    logger.info("退市回溯完成：{} 条记录，耗时 {:.1f}s", n, time.monotonic() - t0)


def run_reconcile(symbols: list[str], start: date, end: date) -> None:
    """运行对账报告。"""
    logger.info("== 对账报告 ==")
    t0 = time.monotonic()

    with get_conn() as conn:
        reports = run_full_missing_report(conn, DATA_DIR, symbols, start, end)

    summary = summarize_reports(reports)
    save_report(REPORT_FILE, summary, reports)

    logger.info(
        "对账完成：通过率 {:.1f}%（{}/{}），耗时 {:.1f}s",
        summary["pass_rate"] * 100,
        summary["passed"],
        summary["total"],
        time.monotonic() - t0,
    )

    if summary["failed_count"] > 0:
        logger.warning("不达标股票 {} 只，详见 {}", summary["failed_count"], REPORT_FILE)


def _run_module(args: list[str], label: str) -> None:
    """复用既有入库脚本（各自持有断点续传进度文件）。"""
    logger.info("== {} ==", label)
    t0 = time.monotonic()
    proc = subprocess.run([sys.executable, "-m", *args], check=False)
    if proc.returncode != 0:
        logger.warning("{} 退出码 {}（详见子进程日志）", label, proc.returncode)
    else:
        logger.info("{} 完成，耗时 {:.1f}s", label, time.monotonic() - t0)


def run_financials_backfill(start: date) -> None:
    _run_module(
        [
            "scripts.ingest_financials",
            "--all",
            "--source",
            "auto",
            "--since-year",
            str(start.year),
            "--resume",
        ],
        "财务回溯",
    )


def run_events_backfill(start: date, end: date) -> None:
    _run_module(
        [
            "scripts.ingest_events",
            "--all",
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--resume",
        ],
        "除权除息回溯",
    )


def run_valuation_backfill(start: date, end: date) -> None:
    _run_module(
        [
            "scripts.ingest_valuation",
            "--all",
            "--source",
            "auto",
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--resume",
        ],
        "估值回溯",
    )


def run_industry_backfill() -> None:
    _run_module(
        ["scripts.ingest_industry", "--source", "auto"],
        "行业映射回溯",
    )


def run_fund_flow_backfill(start: date, end: date) -> None:
    _run_module(
        [
            "scripts.ingest_fund_flow",
            "--history",
            "--all",
            "--start",
            start.isoformat(),
            "--end",
            end.isoformat(),
            "--resume",
        ],
        "资金流回溯",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=BACKFILL_START)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--category", choices=CATEGORIES, help="只跑指定品类")
    args = parser.parse_args()

    setup_logger()
    logger.info("全量回溯：{} → {}", args.start, args.end)

    t_total = time.monotonic()

    with get_conn() as conn:
        symbols = _get_all_symbols(conn)
    completed = _load_completed_symbols()

    if args.category is None or args.category == "calendar":
        run_calendar_backfill(args.start, args.end)

    if args.category is None or args.category == "daily":
        run_daily_backfill(symbols, args.start, args.end, completed)

    if args.category is None or args.category == "status":
        run_status_backfill(symbols, args.start, args.end)

    if args.category is None or args.category == "delisting":
        run_delisting_backfill()

    if args.category is None or args.category == "reconcile":
        run_reconcile(symbols, args.start, args.end)

    if args.category is None or args.category == "financials":
        run_financials_backfill(args.start)

    if args.category is None or args.category == "events":
        run_events_backfill(args.start, args.end)

    if args.category is None or args.category == "valuation":
        run_valuation_backfill(args.start, args.end)

    if args.category is None or args.category == "industry":
        run_industry_backfill()

    if args.category is None or args.category == "fund_flow":
        run_fund_flow_backfill(args.start, args.end)

    logger.info("全量回溯完成，总耗时 {:.1f}s", time.monotonic() - t_total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
