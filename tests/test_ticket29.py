"""票 29 测试：分红送转事件解析、双源单位换算、事件转换。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd

from quant.data.events import events_from_frame
from quant.data.ingestion.events_parse import parse_akshare_events, parse_baostock_events


def test_parse_akshare_events_units() -> None:
    df = pd.DataFrame(
        {
            "除权除息日": ["2024-06-19", "2023-06-30", "2022-06-30"],
            "预案公告日": ["2024-04-03", "2023-03-31", "2022-03-31"],
            "最新公告日期": ["2024-06-14", "2023-06-26", "2022-06-24"],
            "现金分红-现金分红比例": [308.76, 259.11, 216.75],
            "送转股份-送股比例": [0.0, 0.0, 1.0],
            "送转股份-转股比例": [0.0, 2.0, 0.0],
        }
    )
    frame = parse_akshare_events(df, "600519.SH", date(2023, 1, 1), date(2024, 12, 31))
    cashes = frame[frame["event_type"] == "cash_div"]
    assert len(cashes) == 2
    assert cashes["cash_per_share"].tolist() == [30.876, 25.911]
    transfers = frame[frame["event_type"] == "transfer"]
    assert len(transfers) == 1
    assert transfers.iloc[0]["share_ratio"] == 0.2
    assert set(frame["source"]) == {"akshare"}


def test_parse_akshare_events_skips_missing_ex_date() -> None:
    df = pd.DataFrame(
        {
            "除权除息日": [None, "2024-06-19"],
            "预案公告日": ["2024-04-03", "2024-04-03"],
            "现金分红-现金分红比例": [10.0, 10.0],
            "送转股份-送股比例": [0.0, 0.0],
            "送转股份-转股比例": [0.0, 0.0],
        }
    )
    frame = parse_akshare_events(df, "600519.SH")
    assert len(frame) == 1


def test_parse_baostock_events() -> None:
    rows = [
        {
            "dividOperateDate": "2024-06-19",
            "dividPlanAnnounceDate": "2024-04-03",
            "dividCashPsBeforeTax": "30.876",
            "dividStocksPs": "0.000000",
            "dividReserveToStockPs": "0.000000",
        },
        {
            "dividOperateDate": "",
            "dividPlanAnnounceDate": "2023-04-03",
            "dividCashPsBeforeTax": "25.0",
            "dividStocksPs": "0",
            "dividReserveToStockPs": "0",
        },
    ]
    frame = parse_baostock_events(rows, "600519.SH")
    assert len(frame) == 1
    assert frame.iloc[0]["cash_per_share"] == 30.876
    assert frame.iloc[0]["announce_date"] == date(2024, 4, 3)
    assert frame.iloc[0]["source"] == "baostock"


def test_to_events_from_frame() -> None:
    frame = pd.DataFrame(
        [
            {
                "symbol": "600519.SH",
                "ex_date": date(2024, 6, 19),
                "event_type": "cash_div",
                "cash_per_share": 30.876,
                "share_ratio": 0.0,
                "alloc_price": None,
                "alloc_ratio": None,
                "announce_date": date(2024, 4, 3),
                "source": "akshare",
            },
            {
                "symbol": "600519.SH",
                "ex_date": date(2023, 6, 30),
                "event_type": "cash_div",
                "cash_per_share": 25.911,
                "share_ratio": 0.0,
                "alloc_price": None,
                "alloc_ratio": None,
                "announce_date": pd.NaT,
                "source": "akshare",
            },
        ]
    )
    events = events_from_frame(frame)
    assert len(events) == 2
    assert events[1].announce_date is None
    assert events[0].cash_per_share == Decimal("30.876")
