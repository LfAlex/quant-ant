"""生成日/周 TCA 报告（票 44）。

用法：
  .venv/bin/python -m scripts.run_tca --start 2026-09-01 --end 2026-10-30
  .venv/bin/python -m scripts.run_tca --period weekly --source paper \\
      --out data/reports/ticket44
"""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from quant.core.logger import logger, setup_logger
from quant.tca import (
    DISCLAIMER,
    PERIODS,
    TCA_SOURCES,
    PgTcaStore,
    aggregate_records,
    format_summary_table,
)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TCA 日/周聚合报告")
    parser.add_argument("--start", type=date.fromisoformat, help="起始日（含）")
    parser.add_argument("--end", type=date.fromisoformat, help="结束日（含）")
    parser.add_argument("--period", choices=PERIODS, default="daily")
    parser.add_argument("--source", choices=TCA_SOURCES, help="paper/live/replay")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/reports/ticket44"),
        help="JSON 输出目录",
    )
    return parser.parse_args()


def main() -> int:
    setup_logger()
    args = _parse_args()
    end = args.end or date.today()
    start = args.start or end - timedelta(days=30)
    if start > end:
        logger.error("起始日 {} 晚于结束日 {}", start, end)
        return 2

    records = PgTcaStore().load(start=start, end=end, source=args.source)
    report = aggregate_records(
        records, period=args.period, start=start, end=end, source=args.source
    )

    suffix = f"_{args.source}" if args.source else ""
    path = args.out / f"tca_{args.period}_{start}_{end}{suffix}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(format_summary_table(report))
    logger.info(
        "TCA {} 报告已生成：{}（{} 条记录，{} 个周期）",
        args.period,
        path,
        report["metrics"]["n_orders"],
        len(report["buckets"]),
    )
    if not report["is_real_execution_quality"]:
        logger.warning("当前非 live 来源，结论仅用于程序行为校准：{}", DISCLAIMER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
