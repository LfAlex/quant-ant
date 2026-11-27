"""票 27 测试：财务真实抓取解析、法定截止日回退、精确公告日入库。"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pandas as pd

from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.financial_parse import (
    parse_akshare_financials,
    parse_baostock_financials,
    parse_cn_number,
    parse_report_period,
    statutory_announce_date,
)
from scripts.ingest_financials import _store_symbol


def test_parse_cn_number_units_and_percent() -> None:
    assert parse_cn_number("1.47亿") == 147_000_000.0
    assert parse_cn_number("3,500万") == 35_000_000.0
    assert parse_cn_number("23.38%") == 0.2338
    assert parse_cn_number(False) is None
    assert parse_cn_number("--") is None
    assert parse_cn_number(float("nan")) is None


def test_parse_report_period_formats() -> None:
    assert parse_report_period("20231231") == "2023Q4"
    assert parse_report_period("2023-06-30") == "2023Q2"
    assert parse_report_period("2023Q1") == "2023Q1"
    assert parse_report_period("2023-05-31") is None


def test_statutory_announce_date() -> None:
    assert statutory_announce_date("2023Q1") == date(2023, 4, 30)
    assert statutory_announce_date("2023Q2") == date(2023, 8, 31)
    assert statutory_announce_date("2023Q3") == date(2023, 10, 31)
    assert statutory_announce_date("2023Q4") == date(2024, 4, 30)


def test_parse_akshare_financials() -> None:
    df = pd.DataFrame(
        {
            "报告期": ["2023-12-31", "2024-03-31", "bad"],
            "净利润": ["775.21亿", "240.65亿", "1亿"],
            "营业总收入": ["1472.19亿", "464.85亿", "2亿"],
            "净资产收益率": ["36.18%", "10.00%", "1%"],
            "净利润同比增长率": ["18.58%", "15.00%", "1%"],
        }
    )
    reports = parse_akshare_financials(df, "600519.SH")
    assert [item.report_period for item in reports] == ["2023Q4", "2024Q1"]
    assert reports[0].net_profit == 77_521_000_000.0
    assert reports[0].roe == 0.3618
    assert reports[0].announce_date == date(2024, 4, 30)
    assert reports[0].source == "akshare_est"


def test_parse_baostock_financials_prefers_latest_announcement() -> None:
    profit = [
        {
            "pubDate": "2024-04-03",
            "statDate": "2023-12-31",
            "MBRevenue": "147218996281.04",
            "netProfit": "77521476277.8",
            "roeAvg": "0.361755",
        },
        {
            "pubDate": "2024-04-10",
            "statDate": "2023-12-31",
            "MBRevenue": "147218996281.04",
            "netProfit": "77521476277.8",
            "roeAvg": "0.361755",
        },
    ]
    balance = [{"statDate": "2023-12-31", "liabilityToAsset": "0.179843"}]
    growth = [{"statDate": "2023-12-31", "YOYNI": "0.185778"}]
    reports = parse_baostock_financials(profit, balance, growth, "600519.SH")
    assert len(reports) == 1
    assert reports[0].report_period == "2023Q4"
    assert reports[0].announce_date == date(2024, 4, 10)
    assert reports[0].yoy_profit == 0.185778
    assert reports[0].debt_ratio == 0.179843
    assert reports[0].source == "baostock"


def test_akshare_adapter_fetch_financials(monkeypatch) -> None:
    adapter = AkShareAdapter()
    frame = pd.DataFrame(
        {
            "报告期": ["2019-12-31", "2023-12-31"],
            "净利润": ["1亿", "2亿"],
            "营业总收入": ["10亿", "20亿"],
            "净资产收益率": ["10%", "20%"],
            "净利润同比增长率": ["5%", "6%"],
        }
    )
    monkeypatch.setattr(adapter, "_call", lambda *args, **kwargs: frame)
    reports = adapter.fetch_financials("600519.SH", start_year=2020)
    assert [item.report_period for item in reports] == ["2023Q4"]


def test_store_symbol_uses_next_trading_day() -> None:
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    cursor.fetchone.return_value = None  # 无日历 → 公告日 + 1 天

    fetched = MagicMock(
        spec=[
            "symbol",
            "report_period",
            "announce_date",
            "revenue",
            "net_profit",
            "total_assets",
            "total_liab",
            "roe",
            "yoy_profit",
            "is_audited",
            "source",
            "debt_ratio",
        ]
    )
    fetched.symbol = "600519.SH"
    fetched.report_period = "2023Q4"
    fetched.announce_date = date(2024, 4, 3)
    fetched.revenue = 1.0
    fetched.net_profit = 2.0
    fetched.total_assets = None
    fetched.total_liab = None
    fetched.roe = 0.3
    fetched.yoy_profit = 0.1
    fetched.is_audited = None
    fetched.source = "baostock"

    written = _store_symbol(conn, [fetched], "baostock")
    assert written == 1
    insert_sql, insert_params = cursor.execute.call_args_list[-1].args
    assert "INSERT INTO financial_report" in insert_sql
    assert insert_params[3] == date(2024, 4, 4)  # avail_date = 公告日 + 1
    assert insert_params[8] is not None  # roe
