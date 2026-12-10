"""龙虎榜入库与查询。

数据来源：AkShare stock_lhb_detail_em（东方财富龙虎榜明细）。
起始日期：2015（龙虎榜数据连续可查的起点）。
字段：席位名称、买入额、卖出额、净买额。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import akshare as ak
import pandas as pd
from psycopg.connection import Connection

from quant.data.ingestion.base import RateLimiter, call_with_backoff
from quant.data.lhb_scope import reason_scope

LHB_START = date(2015, 1, 1)


@dataclass
class TopTraderRecord:
    trade_date: date
    symbol: str
    reason: str | None = None
    seat_name: str = ""
    buy_amount: float | None = None
    sell_amount: float | None = None
    net_amount: float | None = None
    source: str = "akshare"


def _safe_float(val) -> float | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_str(val) -> str | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    return str(val).strip() or None


def _symbol_of(code: str) -> str | None:
    """裸代码 → 统一 symbol。仅沪深 A 股与北交所；可转债(11/12)、B 股(20)不入库。"""
    if code.startswith(("60", "68")):
        return f"{code}.SH"
    if code.startswith(("00", "30")):
        return f"{code}.SZ"
    if code.startswith(("43", "83", "87", "92")):
        return f"{code}.BJ"
    return None


def _summary_record(row: pd.Series, trade_date: date) -> TopTraderRecord | None:
    """东财龙虎榜明细行 → 个股当日汇总记录（seat_name 为空）。"""
    code = _safe_str(row.get("代码"))
    if not code:
        return None
    symbol = _symbol_of(code)
    if symbol is None:
        return None
    return TopTraderRecord(
        trade_date=trade_date,
        symbol=symbol,
        reason=_safe_str(row.get("上榜原因")),
        seat_name="",
        buy_amount=_safe_float(row.get("龙虎榜买入额")),
        sell_amount=_safe_float(row.get("龙虎榜卖出额")),
        net_amount=_safe_float(row.get("龙虎榜净买额")),
        source="akshare",
    )


def _parse_trade_day(val) -> date | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    try:
        return pd.to_datetime(str(val)).date()
    except (ValueError, TypeError):
        return None


def fetch_top_traders(
    trade_date: date,
    limiter: RateLimiter | None = None,
    *,
    with_seats: bool = True,
) -> list[TopTraderRecord]:
    """拉取指定日期龙虎榜明细（含买卖席位）。"""
    if limiter is None:
        limiter = RateLimiter(0.5)

    def _fetch():
        limiter.wait()
        return ak.stock_lhb_detail_em(
            start_date=trade_date.strftime("%Y%m%d"),
            end_date=trade_date.strftime("%Y%m%d"),
        )

    df = call_with_backoff(_fetch)

    if df.empty:
        return []

    records: list[TopTraderRecord] = []
    fetched_seats: set[str] = set()
    for _, row in df.iterrows():
        summary = _summary_record(row, trade_date)
        if summary is None:
            continue
        # 同一股票同日可能命中多张榜（日换手 / 连续三日累计等），汇总行按
        # 上榜原因各存一条；席位明细接口一次返回该日全部榜，逐股只抓一次。
        records.append(summary)
        if not with_seats or summary.symbol in fetched_seats:
            continue
        fetched_seats.add(summary.symbol)
        seats = fetch_seat_records(summary.symbol, trade_date, limiter=limiter)
        records.extend(seats.records)

    return records


def fetch_top_traders_range(
    start: date,
    end: date,
    limiter: RateLimiter | None = None,
) -> list[TopTraderRecord]:
    """区间拉龙虎榜明细：东财区间接口一次返回多个交易日。

    历史回补只取个股当日汇总（净买额）：席位明细要逐股逐日约 2N 次请求，
    11 年回溯不可行；lhb_net 因子只需要净买额，席位留给增量采集。
    """
    if limiter is None:
        limiter = RateLimiter(0.5)

    def _fetch():
        limiter.wait()
        return ak.stock_lhb_detail_em(
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )

    try:
        df = call_with_backoff(_fetch)
    except Exception:
        return []

    if df is None or df.empty:
        return []

    records: list[TopTraderRecord] = []
    for _, row in df.iterrows():
        day = _parse_trade_day(row.get("上榜日"))
        if day is None:
            continue
        summary = _summary_record(row, day)
        if summary is not None:
            records.append(summary)
    return records


@dataclass
class SeatFetchResult:
    """席位抓取结果：records 为空且 errors 为空才是「该股当日确无席位」。"""

    records: list[TopTraderRecord]
    errors: list[str]


def fetch_seat_records(
    symbol: str,
    trade_date: date,
    reason: str | None = None,
    limiter: RateLimiter | None = None,
) -> SeatFetchResult:
    """抓取个股买入/卖出前五营业部，按「上榜原因 + 席位」合并。

    东财同日可能有多个上榜原因（如日换手、连续三日累计），每个原因各有一组
    买入/卖出前五，金额互不相同；因此 reason 取行内「类型」，不能统一用汇总
    行的某一个原因。同一原因内，同一席位会在买卖两榜重复出现且金额相同，
    按成交额保留最大的一行；不同原因的同名席位必须分别保留。

    与 :func:`fetch_top_traders` 不同，这里把「抓取失败」显式带出：补采任务
    必须能区分「接口失败」与「历史确无席位」，否则失败会被永久标记为无数据。
    """
    if limiter is None:
        limiter = RateLimiter(0.5)
    code = symbol.split(".")[0]
    day = trade_date.strftime("%Y%m%d")
    merged: dict[tuple[str, str], TopTraderRecord] = {}
    turnover: dict[tuple[str, str], float] = {}
    errors: list[str] = []
    for flag in ("买入", "卖出"):

        def _query(flag: str = flag) -> pd.DataFrame | None:
            limiter.wait()
            try:
                return ak.stock_lhb_stock_detail_em(symbol=code, date=day, flag=flag)
            except TypeError:
                # 东财返回 result=None（该股当日无该方向席位明细）
                return None

        try:
            frame = call_with_backoff(_query)
        except Exception as exc:  # noqa: BLE001 - 单方向失败由调用方决定重试
            errors.append(f"{flag}: {type(exc).__name__}: {exc}")
            continue
        if frame is None or frame.empty:
            continue
        for _, row in frame.iterrows():
            seat = _safe_str(row.get("交易营业部名称"))
            if not seat:
                continue
            row_reason = _safe_str(row.get("类型")) or reason or ""
            buy = _safe_float(row.get("买入金额")) or 0.0
            sell = _safe_float(row.get("卖出金额")) or 0.0
            key = (row_reason, seat)
            turnover_key = buy + sell
            if key in merged and turnover_key <= turnover[key]:
                continue
            net = _safe_float(row.get("净额"))
            merged[key] = TopTraderRecord(
                trade_date=trade_date,
                symbol=symbol,
                reason=row_reason or None,
                seat_name=seat,
                buy_amount=buy,
                sell_amount=sell,
                net_amount=net if net is not None else buy - sell,
            )
            turnover[key] = turnover_key

    return SeatFetchResult(list(merged.values()), errors)


def store_top_traders(conn: Connection, records: list[TopTraderRecord]) -> int:
    """龙虎榜入库（upsert，按 日期 + 个股 + 上榜原因 + 席位 幂等）。"""
    if not records:
        return 0
    rows = [
        (
            r.trade_date,
            r.symbol,
            r.reason or "",
            r.seat_name,
            r.buy_amount,
            r.sell_amount,
            r.net_amount,
            reason_scope(r.reason),
            r.source,
        )
        for r in records
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO top_traders
              (trade_date, symbol, reason, seat_name,
               buy_amount, sell_amount, net_amount, reason_scope, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol, reason, seat_name) DO UPDATE SET
              buy_amount = EXCLUDED.buy_amount,
              sell_amount = EXCLUDED.sell_amount,
              net_amount = EXCLUDED.net_amount,
              reason_scope = EXCLUDED.reason_scope,
              source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows)


def get_top_traders(
    conn: Connection,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    """查询指定股票区间龙虎榜记录。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol, reason, seat_name,
                   buy_amount, sell_amount, net_amount, source
            FROM top_traders
            WHERE symbol = %s AND trade_date BETWEEN %s AND %s
            ORDER BY trade_date, seat_name
            """,
            (symbol, start, end),
        )
        rows = cur.fetchall()

    if not rows:
        return pd.DataFrame(
            columns=pd.Index(
                [
                    "trade_date",
                    "symbol",
                    "reason",
                    "seat_name",
                    "buy_amount",
                    "sell_amount",
                    "net_amount",
                    "source",
                ]
            )
        )

    return pd.DataFrame(
        rows,
        columns=pd.Index(
            [
                "trade_date",
                "symbol",
                "reason",
                "seat_name",
                "buy_amount",
                "sell_amount",
                "net_amount",
                "source",
            ]
        ),
    )
