"""交易日历：双源并集落库与查询（trade_calendar 表）。"""

from datetime import date, datetime
from typing import Any

import pandas as pd
from psycopg.connection import Connection

CAL_COLUMNS = pd.Index(["cal_date", "is_open"])


def union_calendar(akshare_dates: list, baostock_df: pd.DataFrame) -> pd.DataFrame:
    """双源并集：akshare 交易日集 ∪ baostock 开市集，网格取全日历日。

    冲突（一源开市一源休市）按并集取开市——口径见详细设计 §5.1。
    """
    ak_open = {_as_date(d) for d in akshare_dates}
    bao_days = {_as_date(d) for d in baostock_df["calendar_date"]}
    bao_open = {
        _as_date(d)
        for d, flag in zip(baostock_df["calendar_date"], baostock_df["is_trading_day"], strict=True)
        if str(flag) == "1"
    }
    open_set = ak_open | bao_open
    all_days = bao_days | open_set
    if not all_days:
        return pd.DataFrame(columns=CAL_COLUMNS)
    grid = pd.date_range(min(all_days), max(all_days), freq="D")
    days = [ts.date() for ts in grid]
    return pd.DataFrame({"cal_date": days, "is_open": [d in open_set for d in days]})


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):  # 含 pandas.Timestamp
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise TypeError(f"不支持的日期类型: {type(value)!r}")


def store_calendar(conn: Connection, cal: pd.DataFrame) -> int:
    """落库（幂等）：upsert 全部日期行，然后重算 pretrade_date。"""
    rows = list(
        zip(cal["cal_date"], cal["is_open"], strict=True)
    )  # list 而非生成器：executemany 需可复用
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO trade_calendar (cal_date, is_open)
            VALUES (%s, %s)
            ON CONFLICT (cal_date) DO UPDATE SET is_open = EXCLUDED.is_open
            """,
            rows,
        )
        cur.execute(
            """
            WITH marked AS (
                SELECT cal_date,
                       max(CASE WHEN is_open THEN cal_date END) OVER (
                           ORDER BY cal_date ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                       ) AS pretrade
                FROM trade_calendar
            )
            UPDATE trade_calendar tc
            SET pretrade_date = marked.pretrade
            FROM marked WHERE tc.cal_date = marked.cal_date
            """
        )
    return len(rows)


def is_trading_day(conn: Connection, day: date) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT is_open FROM trade_calendar WHERE cal_date = %s", (day,))
        row = cur.fetchone()
    return bool(row[0]) if row else False


def get_prev_trading_day(conn: Connection, day: date) -> date | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE cal_date < %s AND is_open",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def get_next_trading_day(conn: Connection, day: date) -> date | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT min(cal_date) FROM trade_calendar WHERE cal_date > %s AND is_open",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row else None
