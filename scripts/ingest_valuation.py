"""历史估值入库脚本（pe_ttm/pb）。

用法：
  .venv/bin/python -m scripts.ingest_valuation --symbols 600519.SH --start 2018-01-01
  .venv/bin/python -m scripts.ingest_valuation --all --source akshare --resume
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.valuation import DailyValuation, merge_valuation_sources, store_valuation

PROGRESS_FILE = Path("data/valuation_progress.json")
_EMPTY = pd.DataFrame(columns=pd.Index(["trade_date", "pe_ttm", "pb"]))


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


def _fetch(
    symbol: str,
    start: date,
    end: date,
    source: str,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if source == "akshare":
        return ak.fetch_valuation(symbol, start, end), _EMPTY
    if source == "baostock":
        return _EMPTY, bs.fetch_valuation(symbol, start, end)
    try:
        frame = ak.fetch_valuation(symbol, start, end)
        if not frame.empty:
            return frame, _EMPTY
    except Exception as exc:  # noqa: BLE001 - 主源失败切备源
        logger.warning("{} AkShare 估值失败（{}），切 baostock", symbol, exc)
    return _EMPTY, bs.fetch_valuation(symbol, start, end)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    group.add_argument("--all", action="store_true", help="全市场（从 stock 表读取）")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2018, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--source", choices=["auto", "akshare", "baostock"], default="auto")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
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

    done = _load_progress() if args.resume else set()
    ak = AkShareAdapter()
    bs = BaostockAdapter()
    total = 0
    failed = 0
    try:
        for index, symbol in enumerate(symbols, start=1):
            if symbol in done:
                continue
            try:
                ak_frame, bs_frame = _fetch(symbol, args.start, args.end, args.source, ak=ak, bs=bs)
                valuations: list[DailyValuation] = merge_valuation_sources(
                    ak_frame, bs_frame, symbol
                )
                if args.dry_run:
                    count = len(valuations)
                else:
                    with get_conn() as conn:
                        count = store_valuation(conn, valuations)
                total += count
                done.add(symbol)
                logger.info("[{}/{}] {} 估值 {} 条", index, len(symbols), symbol, count)
            except Exception as exc:  # noqa: BLE001 - 单票失败继续
                failed += 1
                logger.error("[{}/{}] {} 估值失败：{}", index, len(symbols), symbol, exc)
            if index % 20 == 0:
                _save_progress(done)
    finally:
        bs.logout()
        if not args.dry_run:
            _save_progress(done)

    logger.info("完成：{} 条估值，失败 {} 只", total, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
