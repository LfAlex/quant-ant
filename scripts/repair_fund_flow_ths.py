"""清理同花顺即时快照写进历史的资金流脏数据，并用东财个股历史接口重补。

2026-09-28 ~ 2026-11-23 期间，东财全市场排行失败时回退到同花顺「即时」快照，
但快照没有日期参数，被统一盖上了目标日期。结果同一批数值连续数十个交易日
重复写入（如 10-08 ~ 11-20 每天都是同一个净额），且 11-24 等日缺失。

处理步骤：
1. 删除 source = 'akshare_ths' 的历史行（仅这些行受影响）；
2. 对受影响标的逐个调用东财个股资金流历史接口，重补区间内缺失日期。

用法：
  .venv/bin/python -m scripts.repair_fund_flow_ths --start 2026-09-28 --end 2026-11-24
"""

from __future__ import annotations

import argparse
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.fund_flow import records_from_frame, store_fund_flow
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.base import RateLimiter

_BAD_SOURCE = "akshare_ths"
_DELETE_SQL = "DELETE FROM fund_flow WHERE source = %s"


class _LockedLimiter(RateLimiter):
    def __init__(self, min_interval: float) -> None:
        super().__init__(min_interval)
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            super().wait()


def _bad_symbols() -> list[str]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT symbol FROM fund_flow WHERE source = %s ORDER BY symbol",
            (_BAD_SOURCE,),
        )
        return [str(row[0]) for row in cur.fetchall()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 9, 28))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 11, 24))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--min-interval", type=float, default=0.15)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    setup_logger()

    symbols = _bad_symbols()
    logger.info("受影响标的 {} 只，区间 {} ~ {}", len(symbols), args.start, args.end)
    if args.dry_run:
        return 0
    if not symbols:
        return 0

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(_DELETE_SQL, (_BAD_SOURCE,))
        deleted = cur.rowcount or 0
    logger.info("已删除 source={} 的历史行 {} 条", _BAD_SOURCE, deleted)

    limiter = _LockedLimiter(args.min_interval)
    adapter = AkShareAdapter(min_interval=0.0)

    def _fetch(symbol: str):
        limiter.wait()
        try:
            frame = adapter.fetch_fund_flow_history(symbol, args.start, args.end)
        except Exception as exc:  # noqa: BLE001 - 单票失败继续
            return symbol, None, f"{type(exc).__name__}: {exc}"
        return symbol, records_from_frame(frame), None

    total = 0
    failed = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for symbol, records, error in pool.map(_fetch, symbols):
            done += 1
            if error is not None:
                failed += 1
                logger.error("[{}/{}] {} 资金流回补失败：{}", done, len(symbols), symbol, error)
                continue
            try:
                with get_conn() as conn:
                    total += store_fund_flow(conn, records or [])
                    conn.commit()
            except Exception as exc:  # noqa: BLE001 - 单票写库失败继续
                failed += 1
                logger.error("[{}/{}] {} 资金流入库失败：{}", done, len(symbols), symbol, exc)
            if done % 100 == 0:
                logger.info("[{}/{}] 已回补 {} 行", done, len(symbols), total)
    logger.info("完成：回补 {} 行，失败 {} 只", total, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
