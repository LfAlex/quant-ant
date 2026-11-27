"""财务数据 PIT（Point-in-Time）视图。

核心原则：给定历史日期 pit_date，只能看到 announce_date < pit_date 的最新一版财报。
治前视偏差（look-ahead bias）：公告前一日不可见公告日后的数据。

avail_date = 公告日 + 1 交易日（PIT 实际可用日）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
from psycopg.connection import Connection

from quant.data.calendar import get_next_trading_day
from quant.data.ingestion.base import BalanceSheet
from quant.data.ingestion.base import FinancialReport as FetchedReport
from quant.data.ingestion.financial_parse import statutory_announce_date


@dataclass
class FinancialReport:
    """财务报告数据类。"""

    symbol: str
    report_period: str  # 2024Q1/Q2/Q3/Q4
    announce_date: date
    avail_date: date
    revenue: Decimal | None = None
    net_profit: Decimal | None = None
    total_assets: Decimal | None = None
    total_liab: Decimal | None = None
    roe: Decimal | None = None
    yoy_profit: Decimal | None = None
    is_audited: bool | None = None
    source: str | None = None


def store_financial(conn: Connection, report: FinancialReport) -> None:
    """单条财报 upsert 入 financial_report 表。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO financial_report (
                symbol, report_period, announce_date, avail_date,
                revenue, net_profit, total_assets, total_liab,
                roe, yoy_profit, is_audited, source
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (symbol, report_period, announce_date) DO UPDATE SET
                avail_date = EXCLUDED.avail_date,
                revenue = EXCLUDED.revenue,
                net_profit = EXCLUDED.net_profit,
                total_assets = EXCLUDED.total_assets,
                total_liab = EXCLUDED.total_liab,
                roe = EXCLUDED.roe,
                yoy_profit = EXCLUDED.yoy_profit,
                is_audited = EXCLUDED.is_audited,
                source = EXCLUDED.source
            """,
            (
                report.symbol,
                report.report_period,
                report.announce_date,
                report.avail_date,
                float(report.revenue) if report.revenue is not None else None,
                float(report.net_profit) if report.net_profit is not None else None,
                float(report.total_assets) if report.total_assets is not None else None,
                float(report.total_liab) if report.total_liab is not None else None,
                float(report.roe) if report.roe is not None else None,
                float(report.yoy_profit) if report.yoy_profit is not None else None,
                report.is_audited,
                report.source,
            ),
        )


def get_financial_pit(
    conn: Connection,
    symbol: str,
    pit_date: date,
    report_period: str | None = None,
) -> FinancialReport | None:
    """PIT 视图查询：返回 pit_date 当日可见的最新一版财报。

    可见条件：announce_date < pit_date（严格小于，公告前一日不可见）。
    若指定 report_period，则返回该报告期的最新版本。
    """
    with conn.cursor() as cur:
        if report_period:
            cur.execute(
                """
                SELECT symbol, report_period, announce_date, avail_date,
                       revenue, net_profit, total_assets, total_liab,
                       roe, yoy_profit, is_audited, source
                FROM financial_report
                WHERE symbol = %s
                  AND report_period = %s
                  AND announce_date < %s
                ORDER BY announce_date DESC
                LIMIT 1
                """,
                (symbol, report_period, pit_date),
            )
        else:
            cur.execute(
                """
                SELECT symbol, report_period, announce_date, avail_date,
                       revenue, net_profit, total_assets, total_liab,
                       roe, yoy_profit, is_audited, source
                FROM financial_report
                WHERE symbol = %s
                  AND announce_date < %s
                ORDER BY announce_date DESC
                LIMIT 1
                """,
                (symbol, pit_date),
            )

        row = cur.fetchone()
        if row is None:
            return None

        return FinancialReport(
            symbol=row[0],
            report_period=row[1],
            announce_date=row[2],
            avail_date=row[3],
            revenue=Decimal(str(row[4])) if row[4] is not None else None,
            net_profit=Decimal(str(row[5])) if row[5] is not None else None,
            total_assets=Decimal(str(row[6])) if row[6] is not None else None,
            total_liab=Decimal(str(row[7])) if row[7] is not None else None,
            roe=Decimal(str(row[8])) if row[8] is not None else None,
            yoy_profit=Decimal(str(row[9])) if row[9] is not None else None,
            is_audited=row[10],
            source=row[11],
        )


def get_financial_series(
    conn: Connection,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """获取财报时间序列（PIT 视角）：每个 pit_date 对应的可见财报。

    返回 DataFrame，index 为 trade_date，columns 为财报字段。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cal_date FROM trade_calendar
            WHERE cal_date >= %s AND cal_date <= %s AND is_open = true
            ORDER BY cal_date
            """,
            (start, end),
        )
        trade_dates = [row[0] for row in cur.fetchall()]

    results = []
    for td in trade_dates:
        report = get_financial_pit(conn, symbol, td)
        if report:
            results.append(
                {
                    "trade_date": td,
                    "report_period": report.report_period,
                    "announce_date": report.announce_date,
                    "revenue": report.revenue,
                    "net_profit": report.net_profit,
                    "roe": report.roe,
                }
            )

    return pd.DataFrame(results)


def _decimal(value: float | None) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def store_fetched_reports(
    conn: Connection,
    reports: list[FetchedReport],
    source: str,
) -> int:
    """适配器抓取的财报（公告日三要素）→ PIT 入库，avail_date 取下一交易日。"""
    written = 0
    for report in reports:
        avail = get_next_trading_day(conn, report.announce_date)
        if avail is None:
            avail = report.announce_date + timedelta(days=1)
        if source == "baostock":
            purge_estimated_financials(conn, report.symbol, report.report_period)
        store_financial(
            conn,
            FinancialReport(
                symbol=report.symbol,
                report_period=report.report_period,
                announce_date=report.announce_date,
                avail_date=avail,
                revenue=_decimal(report.revenue),
                net_profit=_decimal(report.net_profit),
                total_assets=_decimal(report.total_assets),
                total_liab=_decimal(report.total_liab),
                roe=_decimal(report.roe),
                yoy_profit=_decimal(report.yoy_profit),
                is_audited=report.is_audited,
                source=report.source or source,
            ),
        )
        written += 1
    return written


def purge_estimated_financials(
    conn: Connection,
    symbol: str,
    report_period: str,
) -> int:
    """精确公告日入库前，清除同期估计行，避免同一报告期多版本并存。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM financial_report
            WHERE symbol = %s AND report_period = %s AND source = 'akshare_est'
            """,
            (symbol, report_period),
        )
        return cur.rowcount


UPDATE_BALANCE_SQL = """
UPDATE financial_report
   SET total_assets = %s,
       total_liab = %s,
       balance_source = %s,
       balance_fetched_at = now()
 WHERE symbol = %s AND report_period = %s
"""

INSERT_BALANCE_SQL = """
INSERT INTO financial_report (
    symbol, report_period, announce_date, avail_date,
    total_assets, total_liab, source, balance_source, balance_fetched_at
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
ON CONFLICT (symbol, report_period, announce_date) DO UPDATE SET
    total_assets = EXCLUDED.total_assets,
    total_liab = EXCLUDED.total_liab,
    balance_source = EXCLUDED.balance_source,
    balance_fetched_at = now()
"""


def store_balance_sheet(
    conn: Connection,
    rows: list[BalanceSheet],
    *,
    source: str = "akshare_zcfz_em",
) -> dict[str, int]:
    """资产总计 / 负债合计入 financial_report。

    已有同期行只补这两列：利润表的公告日与 `source` 不被覆写，资产负债表的来源与
    抓取时间单独记在 `balance_source` / `balance_fetched_at`。没有同期行且标的在
    `stock` 表内时新建一行，公告日取源侧真实公告日，源没给才退回法定披露截止日。
    """
    if not rows:
        return {"updated": 0, "inserted": 0, "skipped": 0}
    periods = sorted({row.report_period for row in rows})
    avail_cache: dict[date, date] = {}
    updates: list[tuple] = []
    inserts: list[tuple] = []
    skipped = 0
    with conn.cursor() as cur:
        existing: set[tuple[str, str]] = set()
        for period in periods:
            cur.execute(
                "SELECT symbol, report_period FROM financial_report WHERE report_period = %s",
                (period,),
            )
            existing.update((str(row[0]), str(row[1])) for row in cur.fetchall())
        cur.execute("SELECT symbol FROM stock")
        universe = {str(row[0]) for row in cur.fetchall()}

        for row in rows:
            key = (row.symbol, row.report_period)
            if key in existing:
                updates.append((row.total_assets, row.total_liab, source, *key))
                continue
            if row.symbol not in universe:
                skipped += 1
                continue
            announce = row.announce_date or statutory_announce_date(row.report_period)
            avail = avail_cache.get(announce)
            if avail is None:
                avail = get_next_trading_day(conn, announce) or announce + timedelta(days=1)
                avail_cache[announce] = avail
            inserts.append(
                (
                    row.symbol,
                    row.report_period,
                    announce,
                    avail,
                    row.total_assets,
                    row.total_liab,
                    row.source or source,
                    source,
                )
            )

        if updates:
            cur.executemany(UPDATE_BALANCE_SQL, updates)
        if inserts:
            cur.executemany(INSERT_BALANCE_SQL, inserts)
    return {"updated": len(updates), "inserted": len(inserts), "skipped": skipped}


def load_financial_periods(
    conn: Connection,
    symbol: str,
    source: str | None = None,
) -> set[str]:
    """查询某股票已入库的报告期。"""
    with conn.cursor() as cur:
        if source is None:
            cur.execute(
                "SELECT DISTINCT report_period FROM financial_report WHERE symbol = %s",
                (symbol,),
            )
        else:
            cur.execute(
                "SELECT DISTINCT report_period FROM financial_report "
                "WHERE symbol = %s AND source = %s",
                (symbol, source),
            )
        return {str(row[0]) for row in cur.fetchall()}
