"""涨停池/炸板池入库脚本。

用法：
  .venv/bin/python -m scripts.ingest_limit_pool --date 2024-10-08
  .venv/bin/python -m scripts.ingest_limit_pool --range 2024-01-01 2024-01-31
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.limit_pool import fetch_limit_pool, store_limit_pool


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--date", type=date.fromisoformat, help="指定日期")
    group.add_argument("--range", nargs=2, metavar=("START", "END"), help="日期范围")
    args = parser.parse_args()

    setup_logger()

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
        logger.info("拉取 {} 涨停池/炸板池...", dt)
        records = fetch_limit_pool(dt)
        logger.info("  {} 条记录", len(records))

        with get_conn() as conn:
            n = store_limit_pool(conn, records)
            total += n

    logger.info("完成：共 {} 条涨停/炸板记录入库", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
