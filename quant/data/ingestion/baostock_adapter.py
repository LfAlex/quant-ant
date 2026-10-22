"""baostock 补源适配器。

本票（02）仅实现交易日历；日 K（adjustflag=3）、退市股历史等在票 04/08 扩充。
"""

import baostock as bs
import pandas as pd


def fetch_trade_calendar(start: str, end: str) -> pd.DataFrame:
    """交易日信息：返回 [calendar_date, is_trading_day] 宽格（含非交易日）。"""
    bs.login()
    try:
        rs = bs.query_trade_dates(start_date=start, end_date=end)
        if rs.error_code != "0":
            raise RuntimeError(f"baostock query_trade_dates 失败: {rs.error_code} {rs.error_msg}")
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        return pd.DataFrame(rows, columns=pd.Index(rs.fields))
    finally:
        bs.logout()
