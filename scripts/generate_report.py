"""生成周报/月报 PDF（票 39）。

用法：
  .venv/bin/python -m scripts.generate_report --kind weekly --date 2026-10-30
  .venv/bin/python -m scripts.generate_report --kind monthly --date 2026-10-30 \\
      --out data/reports/ticket39
"""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.reporting.pdf import render_report_pdf
from quant.reporting.report import REPORT_KINDS, build_report


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="周报/月报 PDF")
    parser.add_argument("--kind", required=True, choices=REPORT_KINDS)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data/reports/ticket39"),
        help="PDF 输出目录",
    )
    return parser.parse_args()


def main() -> int:
    setup_logger()
    args = _parse_args()
    data_dir = get_settings().data_dir
    with get_conn() as conn:
        report = build_report(conn, data_dir, args.kind, args.date)
    pdf = render_report_pdf(report)
    out_dir = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{args.kind}-{report['period']['end']}.pdf"
    path.write_bytes(pdf)
    logger.info(
        "{} 已生成：{}（{} 字节，策略 {} 条，因子 {} 条）",
        report["label"],
        path,
        len(pdf),
        len(report.get("strategies") or []),
        len(report.get("factors") or []),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
