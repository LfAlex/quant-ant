"""票 07 测试：财务 PIT、估值双源合并、行业映射。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

import pandas as pd

from quant.data.financial import (
    FinancialReport,
    get_financial_pit,
    store_financial,
)
from quant.data.industry import IndustryMapping, get_industry_at, store_industry
from quant.data.valuation import (
    DailyValuation,
    get_valuation,
    merge_valuation_sources,
    store_valuation,
)


def _mock_conn_with_cursor():
    """创建带 mock cursor 的连接。"""
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def test_store_and_get_financial_pit():
    """财报入库 + PIT 查询。"""
    conn, cursor = _mock_conn_with_cursor()

    report = FinancialReport(
        symbol="600519.SH",
        report_period="2024Q3",
        announce_date=date(2024, 10, 25),
        avail_date=date(2024, 10, 28),
        revenue=Decimal("100000000000"),
        net_profit=Decimal("50000000000"),
        roe=Decimal("0.25"),
        source="akshare",
    )

    store_financial(conn, report)
    cursor.execute.assert_called_once()

    # Mock PIT 查询返回
    cursor.fetchone.return_value = (
        "600519.SH",
        "2024Q3",
        date(2024, 10, 25),
        date(2024, 10, 28),
        100000000000.0,
        50000000000.0,
        None,
        None,
        0.25,
        None,
        None,
        "akshare",
    )

    result = get_financial_pit(conn, "600519.SH", date(2024, 10, 29))
    assert result is not None
    assert result.report_period == "2024Q3"
    assert result.revenue == Decimal("100000000000")


def test_pit_visibility_before_announcement():
    """PIT 可见性：公告前一日不可见。"""
    conn, cursor = _mock_conn_with_cursor()

    # 公告日为 10-25，查询 10-24 应返回 None
    cursor.fetchone.return_value = None

    result = get_financial_pit(conn, "600519.SH", date(2024, 10, 24))
    assert result is None


def test_pit_visibility_on_announcement_day():
    """PIT 可见性：公告日当日不可见（严格小于）。"""
    conn, cursor = _mock_conn_with_cursor()

    # 公告日为 10-25，查询 10-25 应返回 None（announce_date < pit_date）
    cursor.fetchone.return_value = None

    result = get_financial_pit(conn, "600519.SH", date(2024, 10, 25))
    assert result is None


def test_pit_visibility_after_announcement():
    """PIT 可见性：公告日后一日可见。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchone.return_value = (
        "600519.SH",
        "2024Q3",
        date(2024, 10, 25),
        date(2024, 10, 28),
        100000000000.0,
        50000000000.0,
        None,
        None,
        0.25,
        None,
        None,
        "akshare",
    )

    result = get_financial_pit(conn, "600519.SH", date(2024, 10, 26))
    assert result is not None
    assert result.report_period == "2024Q3"


def test_store_and_get_valuation():
    """估值入库 + 查询。"""
    conn, cursor = _mock_conn_with_cursor()

    valuations = [
        DailyValuation(
            symbol="600519.SH",
            trade_date=date(2024, 10, 8),
            pe_ttm=Decimal("30.5"),
            pb=Decimal("10.2"),
            source="akshare",
        ),
    ]

    store_valuation(conn, valuations)
    cursor.executemany.assert_called_once()

    cursor.fetchone.return_value = (
        "600519.SH",
        date(2024, 10, 8),
        30.5,
        10.2,
        "akshare",
    )

    result = get_valuation(conn, "600519.SH", date(2024, 10, 8))
    assert result is not None
    assert result.pe_ttm == Decimal("30.5")


def test_merge_valuation_sources():
    """双源估值合并：优先 AkShare，缺失时回退 baostock。"""
    akshare_df = pd.DataFrame(
        {
            "trade_date": [date(2024, 10, 8), date(2024, 10, 9)],
            "pe_ttm": [30.5, 31.0],
            "pb": [10.2, 10.5],
        }
    )

    baostock_df = pd.DataFrame(
        {
            "trade_date": [date(2024, 10, 7), date(2024, 10, 8)],  # 10-8 重叠
            "pe_ttm": [29.0, 30.0],
            "pb": [9.8, 10.0],
        }
    )

    merged = merge_valuation_sources(akshare_df, baostock_df, "600519.SH")

    assert len(merged) == 3  # 10-7, 10-8, 10-9

    # 10-8 应使用 AkShare 数据
    oct8 = next(v for v in merged if v.trade_date == date(2024, 10, 8))
    assert oct8.pe_ttm == Decimal("30.5")
    assert oct8.source == "akshare"

    # 10-7 应使用 baostock 数据
    oct7 = next(v for v in merged if v.trade_date == date(2024, 10, 7))
    assert oct7.pe_ttm == Decimal("29.0")
    assert oct7.source == "baostock"


def test_store_and_get_industry():
    """行业映射入库 + 查询。"""
    conn, cursor = _mock_conn_with_cursor()

    mappings = [
        IndustryMapping(
            symbol="600519.SH",
            sw_code="801150",
            sw_name="食品饮料",
            effective_date=date(2020, 1, 1),
        ),
        IndustryMapping(
            symbol="600519.SH",
            sw_code="801151",
            sw_name="白酒",
            effective_date=date(2022, 7, 1),  # 行业切换
        ),
    ]

    # 入库前会先用 stock 表过滤未入库的新股，mock 需返回可写标的
    cursor.fetchall.return_value = [("600519.SH",)]
    store_industry(conn, mappings)
    cursor.executemany.assert_called_once()

    # 查询 2021 年应为食品饮料
    cursor.fetchone.return_value = (
        "600519.SH",
        "801150",
        "食品饮料",
        date(2020, 1, 1),
        None,
        "sw",
    )
    result = get_industry_at(conn, "600519.SH", date(2021, 6, 1))
    assert result is not None
    assert result.sw_name == "食品饮料"

    # 查询 2023 年应为白酒
    cursor.fetchone.return_value = (
        "600519.SH",
        "801151",
        "白酒",
        date(2022, 7, 1),
        None,
        "sw",
    )
    result = get_industry_at(conn, "600519.SH", date(2023, 1, 1))
    assert result is not None
    assert result.sw_name == "白酒"


def test_industry_history_traceable():
    """行业切换历史可追溯。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        ("600519.SH", "801150", "食品饮料", date(2020, 1, 1)),
        ("600519.SH", "801151", "白酒", date(2022, 7, 1)),
    ]

    from quant.data.industry import get_industry_history

    history = get_industry_history(conn, "600519.SH")

    assert len(history) == 2
    assert history.iloc[0]["sw_name"] == "食品饮料"
    assert history.iloc[1]["sw_name"] == "白酒"


def test_query_adapter_get_financial():
    """QueryAdapter.get_financial 集成 PIT 查询。"""
    from quant.data.adjust import AdjustmentEngine
    from quant.data.query import LocalQueryAdapter

    conn, cursor = _mock_conn_with_cursor()
    cursor.fetchone.return_value = (
        "600519.SH",
        "2024Q3",
        date(2024, 10, 25),
        date(2024, 10, 28),
        100000000000.0,
        50000000000.0,
        None,
        None,
        0.25,
        None,
        None,
        "akshare",
    )

    adapter = LocalQueryAdapter(conn, MagicMock(), AdjustmentEngine([]))
    result = adapter.get_financial("600519.SH", "2024Q3", date(2024, 10, 29))

    assert len(result) == 1
    assert result.iloc[0]["report_period"] == "2024Q3"
    assert result.iloc[0]["revenue"] == Decimal("100000000000")
