"""多进程并行增量更新全市场日线（双源编排）。

并行实现与日终主链路共用 `sync_symbols_parallel`：每 worker 独立持有
SourceOrchestrator（AkShare 主源 + baostock 补源），无登录态串扰；
单源宕机不影响补采。

用法：
  .venv/bin/python -m scripts.ingest_daily_mp --workers 8
  .venv/bin/python -m scripts.ingest_daily_mp --workers 4 --start 2024-01-01
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.daily_sync import sync_symbols_parallel


def get_all_symbols() -> list[str]:
    """从 stock 表获取全市场 symbol 列表。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol")
        return [row[0] for row in cur.fetchall()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=8, help="并行 worker 数")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--symbols", nargs="+", help="指定 symbol 列表（默认全市场）")
    parser.add_argument("--log-dir", type=Path, default=Path("logs"), help="切换/失败日志目录")
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()

    symbols = args.symbols or get_all_symbols()
    logger.info(
        "多进程增量更新：{} 只股票，{} workers，区间 {} ~ {}",
        len(symbols),
        args.workers,
        args.start,
        args.end,
    )

    summary = sync_symbols_parallel(
        settings.data_dir,
        symbols,
        args.start,
        args.end,
        workers=args.workers,
        log_dir=args.log_dir,
    )
    logger.info(
        "完成：成功 {} / 已最新 {} / 空数据 {} / 失败 {}（落库 {} 行）",
        summary.ok,
        summary.up_to_date,
        summary.empty,
        len(summary.failures),
        summary.written,
    )

    if summary.failures:
        args.log_dir.mkdir(parents=True, exist_ok=True)
        out = args.log_dir / "ingest_daily_mp.failures.json"
        out.write_text(json.dumps(summary.failures, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("失败 {} 只，清单写入 {}", len(summary.failures), out)
        for sym, status in list(summary.failures.items())[:10]:
            logger.error("  {}: {}", sym, status)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
