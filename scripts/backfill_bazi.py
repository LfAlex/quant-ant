"""回填存量个股八字（上市日 09:00 四柱）。

用法：.venv/bin/python scripts/backfill_bazi.py [--batch-size 200]
"""

from __future__ import annotations

import argparse
import sys

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.bazi import backfill_bazi


def main() -> int:
    parser = argparse.ArgumentParser(description="回填存量个股上市日八字")
    parser.add_argument("--batch-size", type=int, default=200)
    args = parser.parse_args()
    setup_logger()
    with get_conn() as conn:
        result = backfill_bazi(conn, batch_size=max(1, args.batch_size))
        conn.commit()
    logger.info("八字回填完成：{}", result)
    print(f"updated={result['updated']} skipped={result['skipped']} failed={result['failed']}")
    return 0 if result["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
