"""基准指数日线入库（默认 000300.SH，**整体覆盖**）。

注意：本脚本是覆盖写入，传入区间之外的已有历史会被丢弃。
日常增量刷新已并入全市场日线任务；历史回补请用
`scripts/backfill_index_kline.py`（合并写入，不截断历史）。

用法：
  .venv/bin/python -m scripts.ingest_index_daily
  .venv/bin/python -m scripts.ingest_index_daily --start 2007-01-01 --end 2026-10-30
"""

import argparse
import sys
from datetime import date

from quant.core.config import get_settings
from quant.core.logger import logger, setup_logger
from quant.data.index_members import CSI300, ingest_index_daily, load_index_daily


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", default=CSI300, help="指数代码，如 000300.SH")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()
    path = ingest_index_daily(settings.data_dir, args.index, args.start, args.end)
    daily = load_index_daily(settings.data_dir, args.index)
    rows = 0 if daily is None else len(daily)
    logger.info("{} 指数日线落盘 {}（{} 行）", args.index, path, rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
