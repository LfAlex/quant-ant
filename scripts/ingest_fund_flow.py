"""资金流入库脚本。

默认抓当日全市场排行（东财排行，失败切同花顺即时）：
  .venv/bin/python -m scripts.ingest_fund_flow --date 2026-10-30

历史回补（逐票，东财个股资金流，近 100 日）：
  .venv/bin/python -m scripts.ingest_fund_flow --history --symbols 600519.SH
  .venv/bin/python -m scripts.ingest_fund_flow --history --all --resume
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.fund_flow import records_from_frame, store_fund_flow
from quant.data.ingestion.akshare_adapter import AkShareAdapter

PROGRESS_FILE = Path("data/fund_flow_progress.json")


def _load_progress() -> set[str]:
    if not PROGRESS_FILE.exists():
        return set()
    try:
        payload = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return set(payload) if isinstance(payload, list) else set()


def _save_progress(done: set[str]) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_FILE.write_text(
        json.dumps(sorted(done), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--history", action="store_true", help="逐票历史回补")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--symbols", nargs="+")
    group.add_argument("--all", action="store_true")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2025, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    setup_logger()

    ak = AkShareAdapter()

    if not args.history:
        frame = ak.fetch_fund_flow_rank(args.date)
        records = records_from_frame(frame)
        if args.dry_run:
            logger.info("资金流排行（dry-run）：{} 条", len(records))
            return 0
        with get_conn() as conn:
            written = store_fund_flow(conn, records)
        logger.info("资金流排行入库：{} 条（{}）", written, args.date)
        return 0

    if args.all:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol FROM stock ORDER BY symbol")
            symbols = [str(row[0]) for row in cur.fetchall()]
    elif args.symbols:
        symbols = args.symbols
    else:
        parser.error("--history 需要 --symbols 或 --all")
    if args.limit:
        symbols = symbols[: args.limit]

    done = _load_progress() if args.resume else set()
    total = 0
    failed = 0
    for index, symbol in enumerate(symbols, start=1):
        if symbol in done:
            continue
        try:
            frame = ak.fetch_fund_flow_history(symbol, args.start, args.end)
            records = records_from_frame(frame)
            if args.dry_run:
                count = len(records)
            else:
                with get_conn() as conn:
                    count = store_fund_flow(conn, records)
            total += count
            done.add(symbol)
            logger.info("[{}/{}] {} 资金流 {} 条", index, len(symbols), symbol, count)
        except Exception as exc:  # noqa: BLE001 - 单票失败继续
            failed += 1
            logger.error("[{}/{}] {} 资金流失败：{}", index, len(symbols), symbol, exc)
        if index % 20 == 0:
            _save_progress(done)
    _save_progress(done)
    logger.info("完成：{} 条资金流，失败 {} 只", total, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
