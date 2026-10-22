"""拉取双源交易日历并落库（幂等，可重复执行）。

用法：.venv/bin/python -m scripts.ingest_calendar
"""

import sys

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.calendar import store_calendar, union_calendar
from quant.data.ingestion import akshare_adapter, baostock_adapter

BAOSTOCK_START = "2006-01-01"  # 需覆盖 2007-01-01 的 pretrade_date
BAOSTOCK_END = "2027-12-31"


def main() -> int:
    setup_logger()
    ak_dates = akshare_adapter.fetch_trade_calendar()
    logger.info("akshare 交易日 {} 天（{} ~ {}）", len(ak_dates), ak_dates[0], ak_dates[-1])
    bao_df = baostock_adapter.fetch_trade_calendar(BAOSTOCK_START, BAOSTOCK_END)
    logger.info("baostock 日历格 {} 行", len(bao_df))
    cal = union_calendar(ak_dates, bao_df)
    with get_conn() as conn:
        n = store_calendar(conn, cal)
    logger.info(
        "trade_calendar 落库 {} 行（{} ~ {}）", n, cal["cal_date"].min(), cal["cal_date"].max()
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
