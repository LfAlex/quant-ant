"""财务数据解析：AkShare 文本数值、报告期、法定披露截止日、baostock 行。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pandas as pd

from quant.data.ingestion.base import FinancialReport

_FALSE_TOKENS = {"", "-", "--", "false", "nan", "none", "null", "nat"}


def parse_cn_number(value: Any) -> float | None:
    """解析中文财务数值：'1.47亿' → 1.47e8，'23.38%' → 0.2338。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number  # NaN
    text = str(value).strip().replace(",", "")
    if text.lower() in _FALSE_TOKENS:
        return None
    percent = text.endswith("%")
    text = text.rstrip("%")
    multiplier = 1.0
    for suffix, factor in (("万亿", 1e12), ("亿", 1e8), ("万", 1e4)):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            multiplier = factor
            break
    try:
        number = float(text)
    except ValueError:
        return None
    if number != number:
        return None
    number *= multiplier
    return round(number / 100, 10) if percent else number


def parse_report_period(value: Any) -> str | None:
    """报告期 → 'YYYYQn'；支持 20231231 / 2023-12-31 / 2023Q4。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in _FALSE_TOKENS:
        return None
    if "Q" in text.upper():
        year, _, quarter = text.upper().partition("Q")
        if year.isdigit() and quarter in {"1", "2", "3", "4"}:
            return f"{year}Q{quarter}"
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 8:
        return None
    month = int(digits[4:6])
    quarter = {3: 1, 6: 2, 9: 3, 12: 4}.get(month)
    if quarter is None:
        return None
    return f"{digits[:4]}Q{quarter}"


def quarter_end_date(report_period: str) -> str:
    """'YYYYQn' → 季度末 'YYYYMMDD'（源侧报表日期口径）。"""
    suffix = {"1": "0331", "2": "0630", "3": "0930", "4": "1231"}[report_period[-1]]
    return f"{report_period[:4]}{suffix}"


def statutory_announce_date(report_period: str) -> date:
    """法定披露截止日：AkShare 缺公告日时的保守 PIT 回退。"""
    year = int(report_period[:4])
    quarter = report_period[-1]
    if quarter == "1":
        return date(year, 4, 30)
    if quarter == "2":
        return date(year, 8, 31)
    if quarter == "3":
        return date(year, 10, 31)
    return date(year + 1, 4, 30)


def _first_column(df: pd.DataFrame, *names: str) -> str | None:
    for name in names:
        if name in df.columns:
            return name
    return None


def parse_akshare_financials(
    df: pd.DataFrame,
    symbol: str,
    *,
    source: str = "akshare_est",
) -> list[FinancialReport]:
    """解析同花顺财务摘要（按报告期）为 PIT 报告列表。"""
    if df is None or df.empty:
        return []
    period_col = _first_column(df, "报告期", "报告日", "日期")
    if period_col is None:
        return []
    net_profit_col = _first_column(df, "净利润")
    revenue_col = _first_column(df, "营业总收入", "营业收入")
    roe_col = _first_column(df, "净资产收益率", "净资产收益率-摊薄")
    yoy_col = _first_column(df, "净利润同比增长率", "净利润增长率")

    reports: list[FinancialReport] = []
    for _, row in df.iterrows():
        period = parse_report_period(row.get(period_col))
        if period is None:
            continue
        reports.append(
            FinancialReport(
                symbol=symbol,
                report_period=period,
                announce_date=statutory_announce_date(period),
                revenue=parse_cn_number(row.get(revenue_col)) if revenue_col else None,
                net_profit=parse_cn_number(row.get(net_profit_col)) if net_profit_col else None,
                roe=parse_cn_number(row.get(roe_col)) if roe_col else None,
                yoy_profit=parse_cn_number(row.get(yoy_col)) if yoy_col else None,
                source=source,
            )
        )
    return sorted(reports, key=lambda item: item.report_period)


def parse_cn_date(value: Any) -> date | None:
    """源侧日期文本 → date；空值或无法识别时返回 None（不猜测、不取当日）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if text.lower() in _FALSE_TOKENS:
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) < 8:
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError:
        return None


def parse_baostock_financials(
    profit_rows: list[dict[str, str]],
    balance_rows: list[dict[str, str]],
    growth_rows: list[dict[str, str]],
    symbol: str,
) -> list[FinancialReport]:
    """合并 baostock 利润/资产负债/成长三表，公告日取 pubDate。"""
    balance_by_date = {row.get("statDate", ""): row for row in balance_rows}
    growth_by_date = {row.get("statDate", ""): row for row in growth_rows}

    reports: dict[str, FinancialReport] = {}
    for row in profit_rows:
        announce_text = (row.get("pubDate") or "").strip()
        period = parse_report_period(row.get("statDate"))
        if not announce_text or period is None:
            continue
        try:
            announce_date = date.fromisoformat(announce_text)
        except ValueError:
            continue
        balance = balance_by_date.get(row.get("statDate", ""), {})
        growth = growth_by_date.get(row.get("statDate", ""), {})
        report = FinancialReport(
            symbol=symbol,
            report_period=period,
            announce_date=announce_date,
            revenue=parse_cn_number(row.get("MBRevenue")),
            net_profit=parse_cn_number(row.get("netProfit")),
            roe=parse_cn_number(row.get("roeAvg")),
            yoy_profit=parse_cn_number(growth.get("YOYNI")),
            debt_ratio=parse_cn_number(balance.get("liabilityToAsset")),
            source="baostock",
        )
        current = reports.get(period)
        if current is None or report.announce_date >= current.announce_date:
            reports[period] = report
    return sorted(reports.values(), key=lambda item: item.report_period)
