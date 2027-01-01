"""资金流数据解析：东财个股资金流、同花顺资金流排行。

东财接口：
- stock_individual_fund_flow_rank(indicator="今日")：全市场当日排行，净额单位元
- stock_individual_fund_flow(stock, market)：个股历史，净额单位元

同花顺接口（东财不可达时的备源）：
- stock_fund_flow_individual(symbol="即时")：全市场即时排行，净额形如 "-4144.43万"
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd

RANK_COLUMNS = pd.Index(["trade_date", "symbol", "main_net_amount", "source"])


def parse_amount(value: Any) -> float | None:
    """金额解析：兼容数值与「1.35亿 / -4144.43万 / 5,963.29万」文本。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number
    text = str(value).strip().replace(",", "")
    if not text or text in {"-", "--", "—", "None", "nan"}:
        return None
    unit = 1.0
    for suffix, factor in (("亿", 1e8), ("万", 1e4), ("元", 1.0)):
        if text.endswith(suffix):
            unit = factor
            text = text[: -len(suffix)]
            break
    try:
        return round(float(text) * unit, 2)
    except ValueError:
        return None


def _to_symbol(code: Any) -> str | None:
    text = str(code).strip()
    if not text:
        return None
    if "." in text:
        return text
    text = text.zfill(6)
    if text.startswith(("60", "68")):
        return f"{text}.SH"
    if text.startswith(("00", "30")):
        return f"{text}.SZ"
    if text.startswith(("43", "83", "87", "92")):
        return f"{text}.BJ"
    return None


def _net_column(columns: list[str]) -> str:
    for column in columns:
        if "主力净流入" in column and "净额" in column:
            return column
    for column in columns:
        if column == "净额":
            return column
    raise ValueError(f"资金流数据缺少净额列（现有列：{columns[:12]}）")


def parse_fund_flow_rank(
    df: pd.DataFrame,
    trade_date: date,
    source: str,
) -> pd.DataFrame:
    """全市场资金流排行 → [trade_date, symbol, main_net_amount, source]。"""
    if df is None or df.empty:
        return pd.DataFrame(columns=RANK_COLUMNS)
    columns = [str(col) for col in df.columns]
    symbol_col = next((col for col in ("代码", "股票代码") if col in columns), None)
    if symbol_col is None:
        raise ValueError(f"资金流排行缺少代码列（现有列：{columns[:12]}）")
    net_col = _net_column(columns)

    records: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        symbol = _to_symbol(row.get(symbol_col))
        amount = parse_amount(row.get(net_col))
        if symbol is None or amount is None:
            continue
        records.append(
            {
                "trade_date": trade_date,
                "symbol": symbol,
                "main_net_amount": amount,
                "source": source,
            }
        )
    return pd.DataFrame(records, columns=RANK_COLUMNS)


def parse_fund_flow_history(
    df: pd.DataFrame,
    symbol: str,
    start: date | None = None,
    end: date | None = None,
    source: str = "akshare",
) -> pd.DataFrame:
    """个股历史资金流 → [trade_date, symbol, main_net_amount, source]。"""
    if df is None or df.empty or "日期" not in df.columns:
        return pd.DataFrame(columns=RANK_COLUMNS)
    net_col = _net_column([str(col) for col in df.columns])

    records: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        trade_date = pd.to_datetime(str(row.get("日期", "")), errors="coerce")
        if pd.isna(trade_date):
            continue
        day = trade_date.date()
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        amount = parse_amount(row.get(net_col))
        if amount is None:
            continue
        records.append(
            {
                "trade_date": day,
                "symbol": symbol,
                "main_net_amount": amount,
                "source": source,
            }
        )
    return pd.DataFrame(records, columns=RANK_COLUMNS)
