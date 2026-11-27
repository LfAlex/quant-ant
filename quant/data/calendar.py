"""交易日历：双源并集落库与查询（trade_calendar 表）。"""

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from psycopg.connection import Connection
from psycopg.errors import UndefinedTable

CAL_COLUMNS = pd.Index(["cal_date", "is_open"])
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def latest_trade_date(conn: Connection, on_or_before: date | None = None) -> date:
    """返回参考日（默认上海当天）当日或之前最近的开市日。"""
    reference = on_or_before or datetime.now(_SHANGHAI).date()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date <= %s",
                (reference,),
            )
            row = cur.fetchone()
    except UndefinedTable as exc:
        raise ValueError("交易日历表 trade_calendar 不存在，请先初始化交易日历") from exc
    if row is None or row[0] is None:
        raise ValueError(f"交易日历在 {reference} 及之前没有开市日，请先完善交易日历")
    return row[0]


def resolve_trade_date(conn: Connection, anchor: date, offset: int = 0) -> date:
    """先把 anchor 对齐到最近开市日，再移动 offset 个开市日。"""
    resolved = latest_trade_date(conn, anchor)
    if offset == 0:
        return resolved
    comparison = ">" if offset > 0 else "<"
    ordering = "ASC" if offset > 0 else "DESC"
    steps = abs(offset)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT cal_date FROM trade_calendar
            WHERE is_open AND cal_date {comparison} %s
            ORDER BY cal_date {ordering} LIMIT %s
            """,
            (resolved, steps),
        )
        rows = cur.fetchall()
    if len(rows) < steps:
        raise ValueError(f"交易日历无法从 {resolved} 移动 {offset} 个开市日，请扩大日历覆盖范围")
    return rows[-1][0]


def open_days(conn: Connection, start: date, end: date) -> set[date]:
    """返回闭区间内的开市日；区间没有交易日历覆盖时明确报错。"""
    if start > end:
        raise ValueError(f"交易日历区间无效：start={start} 晚于 end={end}")
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT cal_date, is_open FROM trade_calendar
                WHERE cal_date BETWEEN %s AND %s ORDER BY cal_date
                """,
                (start, end),
            )
            rows = cur.fetchall()
    except UndefinedTable as exc:
        raise ValueError("交易日历表 trade_calendar 不存在，请先初始化交易日历") from exc
    if not rows:
        raise ValueError(f"交易日历未覆盖区间 {start} 至 {end}")
    return {row[0] for row in rows if row[1]}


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
