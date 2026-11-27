"""三交易所股票列表 → stock 表（幂等）。

用法：.venv/bin/python -m scripts.ingest_stock_list
"""

import sys

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.store import store_stock_list


def main() -> int:
    setup_logger()
    stocks = AkShareAdapter().fetch_stock_list()
    logger.info(
        "股票列表 {} 只（SH {} / SZ {} / BJ {}）",
        len(stocks),
        (stocks["exchange"] == "SH").sum(),
        (stocks["exchange"] == "SZ").sum(),
        (stocks["exchange"] == "BJ").sum(),
    )
    with get_conn() as conn:
        store_stock_list(conn, stocks)
    logger.info("stock 表落库完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
