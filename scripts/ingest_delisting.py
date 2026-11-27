"""退市信息入库脚本。

用法：
  .venv/bin/python -m scripts.ingest_delisting
"""

from __future__ import annotations

import sys

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.delisting import fetch_delisting_list, store_delisting


def main() -> int:
    setup_logger()

    logger.info("拉取沪深两市退市列表...")
    records = fetch_delisting_list()
    logger.info("拉取到 {} 条退市记录", len(records))
    if not records:
        logger.error("退市列表为空（两个交易所接口均不可用）——不判定为通过")
        return 1

    with get_conn() as conn:
        n = store_delisting(conn, records)

    logger.info("完成：{} 条退市记录入库（含 stock 维度补档）", n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
