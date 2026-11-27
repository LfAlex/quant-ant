"""东财个股板块归属入库：行业（L2 主口径）+ 概念。

数据源：东财数据中心 `RPT_F10_CORETHEME_BOARDTYPE`（个股→板块正查，全市场约 10.5 万行）。
比逐个板块拉成分快得多，而且 push2 的板块接口在部分网络下不可达，这条通道更稳。

归属口径（与任务中心 board_refresh 共用 quant.data.boards）：
- 行业：优先取**二级**（半导体 / 消费电子…），没有二级的退一级（电子）→ board_snapshot
- 概念：board_type 为空的条目（存储芯片 / MCU芯片…）→ concept_member
- 地域（board_type='板块'，如「北京板块」）不入库

用法：
  .venv/bin/python -m scripts.ingest_em_boards
  .venv/bin/python -m scripts.ingest_em_boards --skip-concepts
  .venv/bin/python -m scripts.ingest_em_boards --date 2026-11-27
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.boards import pick_industry, refresh_boards

__all__ = ["main", "pick_industry"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--skip-concepts", action="store_true")
    parser.add_argument("--skip-industry", action="store_true")
    args = parser.parse_args()
    setup_logger()

    logger.info("拉取东财板块归属全表（约 210 页）...")
    with get_conn() as conn:
        summary = refresh_boards(
            conn,
            args.date,
            include_sw=False,
            include_em=not args.skip_industry,
            include_concepts=not args.skip_concepts,
        )

    if summary.failures:
        logger.error("东财板块归属失败：{}", summary.failures)
        return 1
    logger.info(
        "完成：{} 条东财行业（快照 {}），{} 条概念成分",
        summary.em_industry_rows,
        args.date,
        summary.concept_rows,
    )
    return 0 if (summary.em_industry_rows or summary.concept_rows) else 1


if __name__ == "__main__":
    sys.exit(main())
