"""双源交叉校验脚本：抽样对比 AkShare 与 baostock 不复权日线。

用法：
  .venv/bin/python -m scripts.cross_validate --symbols 600519.SH 000001.SZ
  .venv/bin/python -m scripts.cross_validate --symbols 600519.SH --dates 2024-10-08 2024-10-09
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from quant.core.logger import logger, setup_logger
from quant.data.ingestion.cross_validation import run_cross_validation


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", required=True, help="校验 symbol 列表")
    parser.add_argument(
        "--dates",
        nargs="+",
        type=date.fromisoformat,
        help="校验日期列表（默认最近 5 个交易日）",
    )
    args = parser.parse_args()

    setup_logger()

    sample_dates = args.dates or [
        date(2024, 10, 8),
        date(2024, 10, 9),
        date(2024, 10, 10),
        date(2024, 10, 11),
        date(2024, 10, 14),
    ]

    logger.info("交叉校验：{} 只股票 × {} 个交易日", len(args.symbols), len(sample_dates))

    report = run_cross_validation(args.symbols, sample_dates)

    if report.empty:
        logger.info("双源数据一致，无差异")
        return 0

    logger.warning("发现 {} 处差异：", len(report))
    for _, row in report.iterrows():
        logger.warning(
            "  {} {} {} 主源={} 补源={} 差异={:.2f}%",
            row["symbol"],
            row["date"],
            row["field"],
            row["primary"],
            row["fallback"],
            row["diff_pct"],
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
