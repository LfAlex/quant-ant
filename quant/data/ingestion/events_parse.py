"""除权除息事件解析：AkShare 分红送转、baostock 分红数据。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd


def _as_date(value: Any) -> date | None:
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nat", "nan", "none", "--"}:
        return None
    try:
        return pd.to_datetime(text).date()
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if number != number else number


def parse_akshare_events(
    df: pd.DataFrame,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """东财分红送转 → 标准事件行；比例从每 10 股换算为每股。"""
    columns = pd.Index(
        [
            "symbol",
            "ex_date",
            "event_type",
            "cash_per_share",
            "share_ratio",
            "alloc_price",
            "alloc_ratio",
            "announce_date",
            "source",
        ]
    )
    if df is None or df.empty or "除权除息日" not in df.columns:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        ex_date = _as_date(row.get("除权除息日"))
        if ex_date is None:
            continue
        if start is not None and ex_date < start:
            continue
        if end is not None and ex_date > end:
            continue
        announce = _as_date(row.get("预案公告日")) or _as_date(row.get("最新公告日期"))
        cash = _number(row.get("现金分红-现金分红比例")) / 10
        share = _number(row.get("送转股份-送股比例")) / 10
        transfer = _number(row.get("送转股份-转股比例")) / 10
        if cash > 0:
            rows.append(_row(symbol, ex_date, "cash_div", cash, 0.0, announce, "akshare"))
        if share > 0:
            rows.append(_row(symbol, ex_date, "share_div", 0.0, share, announce, "akshare"))
        if transfer > 0:
            rows.append(_row(symbol, ex_date, "transfer", 0.0, transfer, announce, "akshare"))
    return pd.DataFrame(rows, columns=columns)


def parse_baostock_events(
    rows: list[dict[str, str]],
    symbol: str,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    columns = pd.Index(
        [
            "symbol",
            "ex_date",
            "event_type",
            "cash_per_share",
            "share_ratio",
            "alloc_price",
            "alloc_ratio",
            "announce_date",
            "source",
        ]
    )
    records: list[dict[str, Any]] = []
    for row in rows:
        ex_date = _as_date(row.get("dividOperateDate"))
        if ex_date is None:
            continue
        if start is not None and ex_date < start:
            continue
        if end is not None and ex_date > end:
            continue
        announce = (
            _as_date(row.get("dividPlanAnnounceDate"))
            or _as_date(row.get("dividAgmPumDate"))
            or _as_date(row.get("dividRegistDate"))
        )
        cash = _number(row.get("dividCashPsBeforeTax"))
        share = _number(row.get("dividStocksPs"))
        transfer = _number(row.get("dividReserveToStockPs"))
        if cash > 0:
            records.append(_row(symbol, ex_date, "cash_div", cash, 0.0, announce, "baostock"))
        if share > 0:
            records.append(_row(symbol, ex_date, "share_div", 0.0, share, announce, "baostock"))
        if transfer > 0:
            records.append(_row(symbol, ex_date, "transfer", 0.0, transfer, announce, "baostock"))
    return pd.DataFrame(records, columns=columns)


def _row(
    symbol: str,
    ex_date: date,
    event_type: str,
    cash: float,
    share: float,
    announce: date | None,
    source: str,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "ex_date": ex_date,
        "event_type": event_type,
        "cash_per_share": round(cash, 6),
        "share_ratio": round(share, 6),
        "alloc_price": None,
        "alloc_ratio": None,
        "announce_date": announce,
        "source": source,
    }
