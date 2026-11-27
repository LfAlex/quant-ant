"""组合优化器 A/B 报告（票 40）。

用法：
  .venv/bin/python -m scripts.run_portfolio_ab --strategy 龙头战法 \\
      --start 2020-01-01 --end 2025-12-31 --rebalance monthly \\
      --out data/reports/ticket40/龙头战法-ab.json

只生成对比报告，不修改 strategy_config.optimizer。
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from quant.backtest.strategy_runner import StrategyRunSettings
from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.jsonutil import jsonable
from quant.core.logger import logger, setup_logger
from quant.pipeline.backend import DefaultBackend
from quant.portfolio.ab import format_ab_table, optimizer_ab
from quant.strategy.store import list_strategies


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="组合优化器 A/B")
    parser.add_argument("--strategy", required=True, help="策略名（取最新版本）")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 12, 31))
    parser.add_argument("--rebalance", choices=("daily", "weekly", "monthly"), default="monthly")
    parser.add_argument("--out", type=Path, default=Path("data/reports/ticket40/ab.json"))
    return parser.parse_args()


def main() -> int:
    setup_logger()
    args = _parse_args()
    data_dir = get_settings().data_dir
    with get_conn() as conn:
        candidates = [item for item in list_strategies(conn) if item.name == args.strategy]
        if not candidates:
            raise SystemExit(f"未找到策略 {args.strategy!r}")
        stored = max(candidates, key=lambda item: item.version)
        logger.info("策略 {} v{}（{}）", stored.name, stored.version, stored.status)
        backend = DefaultBackend(conn, data_dir)
        panels, meta, bars, benchmark = backend.backtest_inputs(stored.config, args.start, args.end)

    settings = StrategyRunSettings.from_config(stored.config, start=args.start, end=args.end)
    report = optimizer_ab(
        stored.config,
        panels,
        meta,
        bars,
        benchmark,
        settings,
        rebalance=args.rebalance,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(jsonable(report), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.info("A/B 报告：{}", args.out)
    print(format_ab_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
