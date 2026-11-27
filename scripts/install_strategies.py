"""安装全部出厂配置到 strategy_config（幂等，可重复执行）。

安装前先跑阈值可满足性体检（票 53）：阈值组合在全市场无交集的配置**直接拒绝安装**
——这种配置激活后永远空榜，属于写死的错误。体检缺数据只会留痕（未测量 ≠ 通过），
不会冒充合格。

用法：
  .venv/bin/python -m scripts.install_strategies
  .venv/bin/python -m scripts.install_strategies --snapshot-date 2025-10-30
  .venv/bin/python -m scripts.install_strategies --date 2026-10-30
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.pipeline.feasibility import FeasibilityChecker, latest_trade_date
from quant.strategy.factory import install_factory_configs
from quant.strategy.feasibility import ThresholdInfeasible


def main() -> int:
    parser = argparse.ArgumentParser(description="安装出厂策略配置")
    parser.add_argument("--snapshot-date", type=date.fromisoformat, default=None)
    parser.add_argument("--status", default="active")
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=None,
        help="体检基准日（默认取今天及之前最近开市日）",
    )
    args = parser.parse_args()

    setup_logger()
    try:
        with get_conn() as conn:
            feasibility = None
            if args.status == "active":
                checker = FeasibilityChecker(conn)
                trade_date = args.date or latest_trade_date(conn)
                feasibility = checker.check
                logger.info("出厂配置可满足性体检：基准日 {}", trade_date)
            saved = install_factory_configs(
                conn,
                data_snapshot_date=args.snapshot_date,
                status=args.status,
                feasibility=feasibility,
                trade_date=args.date,
            )
    except ThresholdInfeasible as error:
        for report in error.reports:
            logger.error("拒绝安装：{}", report.describe())
        logger.error(
            "出厂阈值组合在全市场无交集 ⇒ 未写入任何配置。"
            "改到可达区间后用 scripts/check_config_feasibility --sweep 验证，再另存新版本。"
        )
        return 1
    for item in saved:
        action = "新建" if item.created else "已存在"
        logger.info(
            "{} {} v{}（strategy_id={}, hash={}）",
            action,
            item.name,
            item.version,
            item.strategy_id,
            item.config_hash[:12],
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
