"""对账：日历补缺、缺失率 SLA 报告、日线连续性校验。

SLA 阈值（详细设计 §5.1）：
- 正常股缺失率 < 0.5%
- ST/次新股缺失率 < 2%
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

import pandas as pd
from psycopg.connection import Connection

NORMAL_THRESHOLD = 0.005
ST_THRESHOLD = 0.02


@dataclass
class MissingReport:
    symbol: str
    start: date
    end: date
    expected_days: int
    actual_days: int
    missing_days: int
    missing_rate: float
    missing_dates: list[date] = field(default_factory=list)
    is_st: bool = False
    is_sub_new: bool = False

    @property
    def threshold(self) -> float:
        if self.is_st or self.is_sub_new:
            return ST_THRESHOLD
        return NORMAL_THRESHOLD

    @property
    def passed(self) -> bool:
        return self.missing_rate < self.threshold


def check_calendar_gaps(conn: Connection, start: date, end: date) -> list[date]:
    """检查本地交易日历在 [start, end] 内是否有缺失。

    返回应存在但缺失的交易日列表。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date, is_open FROM trade_calendar "
            "WHERE cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (start, end),
        )
        rows = cur.fetchall()

    existing = {r[0] for r in rows if r[1]}
    all_days: set[date] = set()
    d = start
    while d <= end:
        all_days.add(d)
        d = (
            date(
                d.year + (1 if d.month == 12 and d.day == 31 else 0),
                d.month + 1 if d.month < 12 else 1,
                1,
            )
            if d.day == 31
            else date(d.year, d.month, d.day + 1)
        )

    all_dates = pd.date_range(start, end, freq="B")
    trading_days = {ts.date() for ts in all_dates}

    return sorted(trading_days - existing)


def fill_calendar_gaps(conn: Connection, gaps: list[date]) -> int:
    """补缺失的交易日到 trade_calendar 表。"""
    if not gaps:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, true) "
            "ON CONFLICT (cal_date) DO UPDATE SET is_open = true",
            [(g,) for g in gaps],
        )
    return len(gaps)


def compute_missing_report(
    conn: Connection,
    symbol: str,
    data_dir: Path,
    start: date,
    end: date,
) -> MissingReport:
    """计算单只股票的日线缺失率报告。"""
    from quant.data.store import read_daily

    df = read_daily(data_dir, symbol)
    actual_dates: set[date] = set()
    if df is not None and not df.empty:
        for d in df["date"]:
            if isinstance(d, pd.Timestamp):
                actual_dates.add(d.date())
            else:
                actual_dates.add(d)

    all_dates = pd.bdate_range(start, end)
    expected_dates = {ts.date() for ts in all_dates}

    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date FROM trade_calendar WHERE cal_date BETWEEN %s AND %s AND is_open",
            (start, end),
        )
        cal_rows = cur.fetchall()
    trading_dates = {r[0] for r in cal_rows}
    expected_dates = expected_dates & trading_dates

    missing = sorted(expected_dates - actual_dates)
    expected_count = len(expected_dates)
    actual_count = len(actual_dates & expected_dates)

    is_st = _check_is_st(conn, symbol, end)
    is_sub_new = _check_is_sub_new(conn, symbol)

    rate = len(missing) / expected_count if expected_count > 0 else 0.0

    return MissingReport(
        symbol=symbol,
        start=start,
        end=end,
        expected_days=expected_count,
        actual_days=actual_count,
        missing_days=len(missing),
        missing_rate=rate,
        missing_dates=missing,
        is_st=is_st,
        is_sub_new=is_sub_new,
    )


def _check_is_st(conn: Connection, symbol: str, check_date: date) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_st FROM stock_status "
            "WHERE symbol = %s AND trade_date <= %s "
            "ORDER BY trade_date DESC LIMIT 1",
            (symbol, check_date),
        )
        row = cur.fetchone()
    return bool(row and row[0] == 1)


def _check_is_sub_new(conn: Connection, symbol: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT list_date FROM stock WHERE symbol = %s",
            (symbol,),
        )
        row = cur.fetchone()
    if not row:
        return False
    list_date = row[0]
    if isinstance(list_date, str):
        list_date = date.fromisoformat(list_date)
    days_since = (date.today() - list_date).days
    return days_since < 60


def run_full_missing_report(
    conn: Connection,
    data_dir: Path,
    symbols: list[str],
    start: date,
    end: date,
) -> list[MissingReport]:
    """全市场缺失率报告。"""
    reports = []
    for symbol in symbols:
        report = compute_missing_report(conn, symbol, data_dir, start, end)
        reports.append(report)
    return reports


def summarize_reports(reports: list[MissingReport]) -> dict:
    """汇总报告：通过率、失败明细。"""
    total = len(reports)
    passed = sum(1 for r in reports if r.passed)
    failed = [r for r in reports if not r.passed]

    return {
        "total": total,
        "passed": passed,
        "failed_count": len(failed),
        "pass_rate": passed / total if total > 0 else 0.0,
        "failed_symbols": [
            {
                "symbol": r.symbol,
                "missing_rate": round(r.missing_rate, 6),
                "threshold": r.threshold,
                "missing_days": r.missing_days,
                "is_st": r.is_st,
                "is_sub_new": r.is_sub_new,
            }
            for r in failed
        ],
    }


def save_report(report_path: Path, summary: dict, reports: list[MissingReport]) -> None:
    """保存报告到 JSON 文件。"""
    report_path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "summary": summary,
        "details": [asdict(r) for r in reports if not r.passed],
    }
    for d in data["details"]:
        d["start"] = d["start"].isoformat()
        d["end"] = d["end"].isoformat()
        d["missing_dates"] = [dt.isoformat() for dt in d["missing_dates"]]
    report_path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
