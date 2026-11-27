"""涨停池/炸板池入库与查询。

数据来源：AkShare stock_zt_pool_em（涨停池）/ stock_zt_pool_zbgc_em（炸板池）。
字段：首板/连板高度、封单金额、炸板次数。
封单率（seal_rate）东财这两个池不提供，恒为 NULL；seal_quality 因子走
封单金额/流通市值 回退口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

import akshare as ak
import pandas as pd
from psycopg.connection import Connection

from quant.data.ingestion.base import RateLimiter, call_with_backoff


@dataclass
class LimitPoolRecord:
    trade_date: date
    symbol: str
    pool_type: str  # "zt" (涨停) / "zb" (炸板)
    first_time: time | None = None
    last_time: time | None = None
    open_count: int = 0
    seal_amount: float | None = None
    seal_rate: float | None = None
    consec_boards: int = 1
    turnover_rate: float | None = None
    amount: float | None = None
    circ_mv: float | None = None
    source: str = "akshare"


def _is_missing(val: object) -> bool:
    if val is None:
        return True
    try:
        return bool(pd.isna(val))
    except (TypeError, ValueError):
        return False


def _pick(row, *names: str):
    """按候选列名取第一个有值的字段（东财口径列名历史上有漂移）。"""
    for name in names:
        val = row.get(name)
        if _is_missing(val):
            continue
        if isinstance(val, str) and not val.strip():
            continue
        return val
    return None


def _safe_float(val) -> float | None:
    if _is_missing(val):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_int(val, default: int = 0) -> int:
    if _is_missing(val):
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _safe_time(val) -> time | None:
    """封板时间：东财给 'HHMMSS' 字符串（可能丢前导零变 int），不是日历时间戳。"""
    if _is_missing(val):
        return None
    text = str(val).strip()
    digits = text.replace(":", "").replace("-", "").replace(".", "")
    if digits.isdigit():
        if len(digits) == 14:
            digits = digits[-6:]
        if len(digits) > 6:
            return None
        digits = digits.zfill(6)
        if len(digits) != 6:
            return None
        try:
            return time(int(digits[:2]), int(digits[2:4]), int(digits[4:6]))
        except ValueError:
            return None
    try:
        ts = pd.to_datetime(text)
    except (ValueError, TypeError):
        return None
    return None if _is_missing(ts) else ts.time()


def _to_symbol(code: str) -> str:
    if code.startswith(("60", "68")):
        return f"{code}.SH"
    if code.startswith(("00", "30")):
        return f"{code}.SZ"
    if code.startswith(("43", "83", "87", "92")):
        return f"{code}.BJ"
    return code


def fetch_limit_pool(
    trade_date: date,
    limiter: RateLimiter | None = None,
) -> list[LimitPoolRecord]:
    """拉取指定日期涨停池 + 炸板池。"""
    if limiter is None:
        limiter = RateLimiter(0.5)

    records: list[LimitPoolRecord] = []
    dt_str = trade_date.strftime("%Y%m%d")

    def _fetch_zt():
        limiter.wait()
        return ak.stock_zt_pool_em(date=dt_str)

    zt_df = call_with_backoff(_fetch_zt)
    for _, row in zt_df.iterrows():
        code = str(row.get("代码", "")).strip()
        if not code:
            continue
        records.append(
            LimitPoolRecord(
                trade_date=trade_date,
                symbol=_to_symbol(code),
                pool_type="zt",
                first_time=_safe_time(_pick(row, "首次封板时间", "首次涨停时间")),
                last_time=_safe_time(_pick(row, "最后封板时间", "最后涨停时间")),
                open_count=_safe_int(_pick(row, "炸板次数", "开板次数")),
                seal_amount=_safe_float(_pick(row, "封板资金", "封单金额")),
                seal_rate=_safe_float(_pick(row, "封单率")),
                consec_boards=_safe_int(row.get("连板数"), 1),
                turnover_rate=_safe_float(row.get("换手率")),
                amount=_safe_float(row.get("成交额")),
                circ_mv=_safe_float(row.get("流通市值")),
                source="akshare",
            )
        )

    def _fetch_zb():
        limiter.wait()
        return ak.stock_zt_pool_zbgc_em(date=dt_str)

    zb_df = call_with_backoff(_fetch_zb)
    for _, row in zb_df.iterrows():
        code = str(row.get("代码", "")).strip()
        if not code:
            continue
        records.append(
            LimitPoolRecord(
                trade_date=trade_date,
                symbol=_to_symbol(code),
                pool_type="zb",
                first_time=_safe_time(_pick(row, "首次封板时间", "首次涨停时间")),
                last_time=_safe_time(_pick(row, "最后封板时间", "最后涨停时间")),
                open_count=_safe_int(_pick(row, "炸板次数", "开板次数")),
                seal_amount=_safe_float(_pick(row, "封板资金", "封单金额")),
                seal_rate=_safe_float(_pick(row, "封单率")),
                consec_boards=_safe_int(row.get("连板数"), 1),
                turnover_rate=_safe_float(row.get("换手率")),
                amount=_safe_float(row.get("成交额")),
                circ_mv=_safe_float(row.get("流通市值")),
                source="akshare",
            )
        )

    return records


def store_limit_pool(conn: Connection, records: list[LimitPoolRecord]) -> int:
    """涨停池/炸板池入库（upsert）。"""
    if not records:
        return 0
    rows = [
        (
            r.trade_date,
            r.symbol,
            r.pool_type,
            r.first_time,
            r.last_time,
            r.open_count,
            r.seal_amount,
            r.seal_rate,
            r.consec_boards,
            r.turnover_rate,
            r.amount,
            r.circ_mv,
            r.source,
        )
        for r in records
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO limit_pool
              (trade_date, symbol, pool_type,
               first_time, last_time, open_count,
               seal_amount, seal_rate, consec_boards,
               turnover_rate, amount, circ_mv, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol, pool_type) DO UPDATE SET
              first_time = EXCLUDED.first_time,
              last_time = EXCLUDED.last_time,
              open_count = EXCLUDED.open_count,
              seal_amount = EXCLUDED.seal_amount,
              seal_rate = EXCLUDED.seal_rate,
              consec_boards = EXCLUDED.consec_boards,
              turnover_rate = EXCLUDED.turnover_rate,
              amount = EXCLUDED.amount,
              circ_mv = EXCLUDED.circ_mv,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def get_limit_pool(
    conn: Connection,
    trade_date: date,
    pool_type: str | None = None,
) -> pd.DataFrame:
    """查询指定日期涨停池/炸板池。"""
    if pool_type:
        sql = (
            "SELECT trade_date, symbol, pool_type, first_time, last_time, "
            "open_count, seal_amount, seal_rate, consec_boards, "
            "turnover_rate, amount, circ_mv, source "
            "FROM limit_pool WHERE trade_date = %s AND pool_type = %s "
            "ORDER BY consec_boards DESC"
        )
        params: tuple = (trade_date, pool_type)
    else:
        sql = (
            "SELECT trade_date, symbol, pool_type, first_time, last_time, "
            "open_count, seal_amount, seal_rate, consec_boards, "
            "turnover_rate, amount, circ_mv, source "
            "FROM limit_pool WHERE trade_date = %s "
            "ORDER BY pool_type, consec_boards DESC"
        )
        params = (trade_date,)

    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    return pd.DataFrame(
        rows,
        columns=pd.Index(
            [
                "trade_date",
                "symbol",
                "pool_type",
                "first_time",
                "last_time",
                "open_count",
                "seal_amount",
                "seal_rate",
                "consec_boards",
                "turnover_rate",
                "amount",
                "circ_mv",
                "source",
            ]
        ),
    )
