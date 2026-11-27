"""行业与概念归属入库：申万二级 + 东财行业 + 东财概念。

- 申万二级（131 个，含「半导体」）→ sw_industry_map，带计入日期，可做时点回放
- 东财行业（L2 优先）→ board_snapshot(board_type='industry')，与行情软件口径对照
- 东财概念（553 个，含「存储芯片」）→ concept_member

三者都走 `quant.data.boards.refresh_boards`，与任务中心 board_refresh 同一套实现。

用法：
  .venv/bin/python -m scripts.ingest_industry                    # 申万二级 + 东财行业
  .venv/bin/python -m scripts.ingest_industry --concepts         # 同时抓概念
  .venv/bin/python -m scripts.ingest_industry --no-em            # 只跑申万
  .venv/bin/python -m scripts.ingest_industry --only-em          # 只跑东财（行业+概念）
  .venv/bin/python -m scripts.ingest_industry --source baostock --date 2026-10-26
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.boards import refresh_boards
from quant.data.industry import IndustryMapping, store_industry
from quant.data.ingestion.baostock_adapter import BaostockAdapter


def _to_mappings(frame: pd.DataFrame, *, source: str = "csrc") -> list[IndustryMapping]:
    return [
        IndustryMapping(
            symbol=str(row["symbol"]),
            sw_code=str(row["sw_code"])[:16],
            sw_name=str(row["sw_name"])[:32],
            effective_date=row["effective_date"],
            parent_name=(str(row["parent_name"])[:32] if row.get("parent_name") else None),
            source=source,
        )
        for _, row in frame.iterrows()
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=["auto", "sw", "baostock"], default="auto")
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--concepts", action="store_true", help="同时抓取东财概念成分")
    parser.add_argument("--no-em", action="store_true", help="不抓东财行业板块")
    parser.add_argument("--only-em", action="store_true", help="只抓东财（行业 + 概念），跳过申万")
    args = parser.parse_args()
    setup_logger()

    with get_conn() as conn:
        summary = refresh_boards(
            conn,
            args.date,
            include_sw=not args.only_em,
            include_em=not args.no_em,
            include_concepts=args.concepts,
        )
        # 申万不可用时退回证监会行业，保证 sw_industry_map 至少有口径
        if summary.sw_rows == 0 and not args.only_em and args.source != "sw":
            logger.warning("申万行业不可用，回退 baostock 证监会行业")
            frame = BaostockAdapter().fetch_industry(args.date)
            summary.sw_rows = store_industry(conn, _to_mappings(frame, source="csrc"))

    logger.info(
        "完成：{} 条申万映射，{} 条东财行业，{} 条概念成分",
        summary.sw_rows,
        summary.em_industry_rows,
        summary.concept_rows,
    )
    if summary.failures:
        logger.error("失败来源：{}", summary.failures)
    return 0 if (summary.sw_rows or summary.em_industry_rows or summary.concept_rows) else 1


if __name__ == "__main__":
    sys.exit(main())
