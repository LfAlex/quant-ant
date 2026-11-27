"""概念板块成分入库：auto 按东财、同花顺、新浪顺序整源回退。

用法：
  .venv/bin/python -m scripts.ingest_concept --date 2026-10-30
  .venv/bin/python -m scripts.ingest_concept --source ths --limit 20

同一 snap_date 重复运行走 upsert，不会重复计数；不同日期保留独立快照，
用于后续"成分变更保留日期"的时点回放。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.concept import ConceptMember, store_concept_members
from quant.data.ingestion.akshare_adapter import AkShareAdapter


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today())
    parser.add_argument("--source", choices=["auto", "em", "ths", "sina"], default="auto")
    parser.add_argument("--limit", type=int, default=None, help="只抓前 N 个概念")
    args = parser.parse_args()
    setup_logger()

    frame = AkShareAdapter().fetch_concept_members(limit=args.limit, source=args.source)
    members = [
        ConceptMember(
            snap_date=args.date,
            concept_name=str(row["concept_name"])[:64],
            symbol=str(row["symbol"]),
            source=str(row.get("source", "unknown"))[:16],
        )
        for _, row in frame.iterrows()
    ]
    with get_conn() as conn:
        count = store_concept_members(conn, members)

    sources = sorted(set(frame["source"])) if "source" in frame.columns else []
    logger.info(
        "完成：{} 条概念成分，{} 个概念，来源 {}",
        count,
        frame["concept_name"].nunique() if not frame.empty else 0,
        sources,
    )
    return 0 if count else 1


if __name__ == "__main__":
    sys.exit(main())
