"""M2 验收一键运行：300 锚点 + 验证九条 + 三配置对比。

用法：
  .venv/bin/python -m scripts.run_m2_validation --start 2025-01-01 --end 2026-10-31
  .venv/bin/python -m scripts.run_m2_validation --quick --json

数据不足时报告标记 insufficient_data 并列出缺失项，退出码 2；
报告齐全但验收未全部通过时退出码 1；全部通过为 0。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from quant.backtest.m2_cli import run_m2_cli
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="M2 验收一键运行")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2019, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--output", default="data/reports")
    parser.add_argument("--anchor-threshold", type=float, default=0.95)
    parser.add_argument("--quick", action="store_true", help="缩短滚动/随机标签规模")
    parser.add_argument("--json", action="store_true", help="打印报告摘要 JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    setup_logger()
    args = _parse_args(argv)

    with get_conn() as conn:
        result = run_m2_cli(
            conn,
            args.data_dir,
            start=args.start,
            end=args.end,
            output_dir=args.output,
            anchor_threshold=args.anchor_threshold,
            quick=args.quick,
        )

    summary = {
        "status": result.status,
        "exit_code": result.exit_code,
        "report_path": str(result.report_path),
        "readiness": result.payload.get("readiness"),
        "anchor": result.payload.get("anchor"),
        "validation_passed": (
            result.payload.get("validation", {}).get("passed")
            if result.payload.get("validation")
            else None
        ),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"M2 状态：{result.status}，报告：{result.report_path}")
        missing = (result.payload.get("readiness") or {}).get("missing") or []
        for item in missing:
            print(f"  缺失：{item}")
        anchor = result.payload.get("anchor")
        if anchor:
            print(
                f"  锚点相关性 {anchor['correlation']:.4f}"
                f"（阈值 {anchor['threshold']:.2f}，passed={anchor['passed']}）"
            )
        validation = result.payload.get("validation")
        if validation is not None:
            print(f"  九条/验收清单 passed={validation.get('passed')}")
        else:
            logger.warning("数据不足，未执行锚点与验证九条")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
