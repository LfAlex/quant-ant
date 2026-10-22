"""AkShare 主源适配器。

本票（02）仅实现交易日历；原始日线、财务等在票 03/07 扩充。
"""

import akshare as ak


def fetch_trade_calendar() -> list:
    """新浪交易日历：返回全部交易日（1990 年起，含已公布的未来年份）。"""
    df = ak.tool_trade_date_hist_sina()
    return sorted(df["trade_date"].tolist())
