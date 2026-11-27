"""财务报告入库脚本（PIT）。

默认自动选源：股票数 ≤ 30 用 baostock（公告日精确），否则用 AkShare 全历史
（公告日按法定披露截止日保守回退，source=akshare_est）。

用法：
  .venv/bin/python -m scripts.ingest_financials --symbols 600519.SH --since-year 2020
  .venv/bin/python -m scripts.ingest_financials --all --source akshare --resume
  .venv/bin/python -m scripts.ingest_financials --all --source baostock --resume
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.financial import store_fetched_reports
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.base import FinancialReport as FetchedReport

PROGRESS_FILE = Path("data/financials_progress.json")


def _load_progress() -> dict[str, list[str]]:
    if not PROGRESS_FILE.exists():
        return {}
    try:
        payload = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_progress(progress: dict[str, list[str]]) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_FILE.write_text(json.dumps(progress, ensure_ascii=False, indent=2), encoding="utf-8")


def _fetch_reports(
    symbol: str,
    source: str,
    since_year: int,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
) -> tuple[list[FetchedReport], str]:
    if source == "baostock":
        return bs.fetch_financials(symbol, start_year=since_year), "baostock"
    if source == "akshare":
        return ak.fetch_financials(symbol, start_year=since_year), "akshare_est"
    try:
        return bs.fetch_financials(symbol, start_year=since_year), "baostock"
    except Exception as exc:  # noqa: BLE001 - 主源失败切备源
        logger.warning("{} baostock 财务失败（{}），切 AkShare", symbol, exc)
        return ak.fetch_financials(symbol, start_year=since_year), "akshare_est"


def _store_symbol(conn: Any, reports: list[FetchedReport], source: str) -> int:
    return store_fetched_reports(conn, reports, source)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    group.add_argument("--all", action="store_true", help="全市场（从 stock 表读取）")
    parser.add_argument("--source", choices=["auto", "akshare", "baostock"], default="auto")
    parser.add_argument("--since-year", type=int, default=date.today().year - 10)
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少只（调试）")
    parser.add_argument("--resume", action="store_true", help="跳过进度文件里已完成的股票")
    parser.add_argument("--dry-run", action="store_true", help="只抓取不写库")
    args = parser.parse_args()
    setup_logger()

    if args.all:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol FROM stock ORDER BY symbol")
            symbols = [str(row[0]) for row in cur.fetchall()]
    else:
        symbols = args.symbols
    if args.limit:
        symbols = symbols[: args.limit]

    source = args.source
    if source == "auto":
        source = "baostock" if len(symbols) <= 30 else "akshare"
    logger.info("财务入库：{} 只，源 {}，起始年 {}", len(symbols), source, args.since_year)

    progress = _load_progress()
    done = set(progress.get(source, []))
    ak = AkShareAdapter()
    bs = BaostockAdapter()
    total = 0
    failed = 0
    try:
        for index, symbol in enumerate(symbols, start=1):
            if args.resume and symbol in done:
                continue
            try:
                reports, used_source = _fetch_reports(symbol, source, args.since_year, ak=ak, bs=bs)
                if args.dry_run:
                    written = len(reports)
                else:
                    with get_conn() as conn:
                        written = _store_symbol(conn, reports, used_source)
                total += written
                done.add(symbol)
                logger.info(
                    "[{}/{}] {} 写入 {} 条（{}）",
                    index,
                    len(symbols),
                    symbol,
                    written,
                    used_source,
                )
            except Exception as exc:  # noqa: BLE001 - 单票失败继续
                failed += 1
                logger.error("[{}/{}] {} 失败：{}", index, len(symbols), symbol, exc)
            if index % 20 == 0:
                progress[source] = sorted(done)
                _save_progress(progress)
    finally:
        bs.logout()
        progress[source] = sorted(done)
        _save_progress(progress)

    logger.info("完成：{} 条财报，失败 {} 只", total, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
