"""按上市日回补个股日线历史缺口（含北交所）。

本地日线长期存在两类缺口：
- 部分沪深个股只从 2025 起有数据，上市日至 2024 年的历史缺失；
- 北交所全部标的只从 2026-09-21 起有数据，上市以来历史缺失。

本脚本以 stock.list_date 为起点重新拉取全历史，`store_daily` 按日期去重合并，
已有数据不会被删除。默认只处理「本地最早日线明显晚于上市日」的标的。

用法：
  .venv/bin/python -m scripts.backfill_daily_history --dry-run
  .venv/bin/python -m scripts.backfill_daily_history --workers 4
  .venv/bin/python -m scripts.backfill_daily_history --symbols 920564.BJ 000001.SZ

退出码：0 全部成功；1 有失败项。
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.orchestrator import SourceOrchestrator
from quant.data.store import store_daily

DEFAULT_START = date(2007, 1, 1)
LAG_TOLERANCE = timedelta(days=45)

_worker_orch: SourceOrchestrator | None = None
_worker_data_dir = Path("data")


def _init_worker(data_dir: str, log_dir: str) -> None:
    global _worker_orch, _worker_data_dir
    switch_dir = Path(log_dir) / f"switches-pid{mp.current_process().pid}"
    _worker_orch = SourceOrchestrator(log_dir=switch_dir)
    _worker_data_dir = Path(data_dir)


def _earliest_date(data_dir: Path, symbol: str) -> date | None:
    for year_dir in sorted((data_dir / "daily").glob("year=*")):
        path = year_dir / f"symbol={symbol}.parquet"
        if not path.exists():
            continue
        days = pd.to_datetime(pd.read_parquet(path, columns=["date"])["date"], errors="coerce")
        earliest = days.min()
        if pd.notna(earliest):
            return earliest.date()
    return None


def _stock_symbols(today: date) -> list[tuple[str, date | None]]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT symbol, list_date FROM stock ORDER BY symbol")
        return [(row[0], row[1]) for row in cur.fetchall()]


def _candidates(data_dir: Path, symbols: list[str] | None, today: date) -> list[tuple[str, date]]:
    rows = _stock_symbols(today)
    wanted = set(symbols) if symbols else None
    result: list[tuple[str, date]] = []
    for symbol, list_date in rows:
        if wanted is not None and symbol not in wanted:
            continue
        earliest = _earliest_date(data_dir, symbol)
        if earliest is None:
            # 从未入库的标的（多为退市）不猜测，跳过；显式 --symbols 时仍尝试。
            if wanted is None:
                continue
            start = max(list_date or DEFAULT_START, DEFAULT_START)
            result.append((symbol, start))
            continue
        expected_start = max(list_date or DEFAULT_START, DEFAULT_START)
        if earliest - expected_start <= LAG_TOLERANCE:
            continue
        result.append((symbol, expected_start))
    return result


def _pool_fetch(args: tuple[str, date, date]) -> tuple[str, int, str]:
    return _fetch_one(*args)


def _fetch_one(symbol: str, start: date, end: date) -> tuple[str, int, str]:
    global _worker_orch
    if _worker_orch is None:
        raise RuntimeError("worker 未初始化")
    try:
        frame, source = _worker_orch.fetch_daily(symbol, start, end)
        if frame.empty:
            return symbol, 0, "empty"
        first = pd.to_datetime(frame["date"], errors="coerce").min().date()
        total = store_daily(_worker_data_dir, symbol, frame)
        return symbol, total, f"ok {source} {first}~{date.today()}"
    except Exception as exc:  # noqa: BLE001 - 单票失败不阻断批次
        return symbol, 0, f"error: {type(exc).__name__}: {exc}"


@dataclass
class Summary:
    ok: int = 0
    empty: int = 0
    rows: int = 0
    failures: dict[str, str] = field(default_factory=dict)

    def consume(self, symbol: str, written: int, status: str) -> None:
        if status.startswith("ok"):
            self.ok += 1
            self.rows += written
        elif status == "empty":
            self.empty += 1
        else:
            self.failures[symbol] = status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--symbols", nargs="+", help="指定 symbol（默认自动检测缺口）")
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--log-dir", type=Path, default=Path("logs"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, help="只处理前 N 只（调试用）")
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()
    data_dir = Path(settings.data_dir)
    today = args.end
    candidates = _candidates(data_dir, args.symbols, today)
    if args.limit:
        candidates = candidates[: args.limit]
    logger.info("待回补 {} 只（截至 {}）", len(candidates), today)
    if args.dry_run:
        for symbol, start in candidates:
            print(symbol, start)
        return 0

    summary = Summary()
    total = len(candidates)
    if args.workers <= 1 or total <= 1:
        orch = SourceOrchestrator(log_dir=args.log_dir)
        try:
            for index, (symbol, start) in enumerate(candidates, start=1):
                item = _fetch_one_with(orch, data_dir, symbol, start, today)
                summary.consume(*item)
                if index % 25 == 0 or index == total:
                    logger.info(
                        "回补进度 {}/{}：成功 {} / 空 {} / 失败 {}",
                        index,
                        total,
                        summary.ok,
                        summary.empty,
                        len(summary.failures),
                    )
        finally:
            orch.close()
    else:
        args.log_dir.mkdir(parents=True, exist_ok=True)
        with mp.get_context("spawn").Pool(
            processes=args.workers,
            initializer=_init_worker,
            initargs=(str(data_dir), str(args.log_dir)),
        ) as pool:
            tasks = [(symbol, start, today) for symbol, start in candidates]
            for index, item in enumerate(pool.imap_unordered(_pool_fetch, tasks), start=1):
                summary.consume(*item)
                if index % 25 == 0 or index == total:
                    logger.info(
                        "回补进度 {}/{}：成功 {} / 空 {} / 失败 {}",
                        index,
                        total,
                        summary.ok,
                        summary.empty,
                        len(summary.failures),
                    )

    logger.info(
        "完成：成功 {} / 空 {} / 失败 {}（落库累计 {} 行）",
        summary.ok,
        summary.empty,
        len(summary.failures),
        summary.rows,
    )
    if summary.failures:
        out = args.log_dir / "backfill_daily_history.failures.json"
        out.write_text(json.dumps(summary.failures, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("失败清单：{}", out)
        return 1
    return 0


def _fetch_one_with(
    orch: SourceOrchestrator, data_dir: Path, symbol: str, start: date, end: date
) -> tuple[str, int, str]:
    try:
        frame, source = orch.fetch_daily(symbol, start, end)
        if frame.empty:
            return symbol, 0, "empty"
        first = pd.to_datetime(frame["date"], errors="coerce").min().date()
        return symbol, store_daily(data_dir, symbol, frame), f"ok {source} {first}~{end}"
    except Exception as exc:  # noqa: BLE001 - 单票失败不阻断批次
        return symbol, 0, f"error: {type(exc).__name__}: {exc}"


if __name__ == "__main__":
    sys.exit(main())
