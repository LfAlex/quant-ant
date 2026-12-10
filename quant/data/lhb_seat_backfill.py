"""龙虎榜席位明细历史补采（断点续传）。

``scripts.ingest_top_traders --backfill`` 为了 11 年历史只需十余次请求，
只入库了个股当日汇总行；席位明细要逐股逐日请求东财（每只股买卖两榜各一次），
所以 2015 ~ 2026-09 一直只有汇总、没有席位。本模块把这批历史席位补齐：

* 任务来源：``top_traders`` 里有汇总行、但没有席位行的 ``(trade_date, symbol)``；
* 台账：``lhb_seat_backfill`` 记录 ``done`` / ``no_seat`` / ``error`` 与尝试次数，
  中断后重跑只处理未完成任务；
* 只新增席位行，**不删除汇总行**：汇总行是个股净买额的权威口径，两类行
  共存由 :mod:`quant.data.lhb_scope` 的去重规则处理。

并发只在抓取阶段（限流器全局串行），写库与台账合并都在调用线程完成。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date

from psycopg.connection import Connection

from quant.data.ingestion.base import RateLimiter
from quant.data.top_traders import SeatFetchResult, fetch_seat_records, store_top_traders

_MAX_ATTEMPTS = 3

# 待采条件：有汇总行；台账已完成/无席位的跳过；没有台账但已有席位行的
# （逐日增量采过的日子）也跳过；error 任务在尝试次数内会重跑。
_PENDING_WHERE = """
    t.seat_name = ''
    AND t.trade_date BETWEEN %s AND %s
    AND (
        b.status IS NOT NULL
        OR %s
        OR NOT EXISTS (
            SELECT 1 FROM top_traders s
            WHERE s.trade_date = t.trade_date
              AND s.symbol = t.symbol
              AND s.seat_name <> ''
        )
    )
    AND (b.status IS NULL OR b.status NOT IN ('done', 'no_seat'))
    AND coalesce(b.attempts, 0) < %s
"""

_SELECT_PENDING = f"""
    SELECT DISTINCT ON (t.trade_date, t.symbol)
           t.trade_date, t.symbol, t.reason, coalesce(b.attempts, 0)
    FROM top_traders t
    LEFT JOIN lhb_seat_backfill b
      ON b.trade_date = t.trade_date AND b.symbol = t.symbol
    WHERE {_PENDING_WHERE}
    ORDER BY t.trade_date, t.symbol, (t.reason_scope = '单日') DESC, t.reason
    LIMIT %s
"""

_COUNT_PENDING = f"""
    SELECT count(DISTINCT (t.trade_date, t.symbol))
    FROM top_traders t
    LEFT JOIN lhb_seat_backfill b
      ON b.trade_date = t.trade_date AND b.symbol = t.symbol
    WHERE {_PENDING_WHERE}
"""

_MARK = """
    INSERT INTO lhb_seat_backfill
      (trade_date, symbol, status, seat_count, attempts, last_error)
    VALUES (%s, %s, %s, %s, 1, %s)
    ON CONFLICT (trade_date, symbol) DO UPDATE SET
      status = EXCLUDED.status,
      seat_count = EXCLUDED.seat_count,
      attempts = lhb_seat_backfill.attempts + 1,
      last_error = EXCLUDED.last_error,
      updated_at = now()
"""


@dataclass(frozen=True)
class SeatJob:
    trade_date: date
    symbol: str
    reason: str | None = None
    attempts: int = 0


@dataclass
class BackfillStats:
    jobs: int = 0
    stored: int = 0
    no_seat: int = 0
    errors: int = 0
    rows: int = 0

    def merge(self, other: BackfillStats) -> None:
        self.jobs += other.jobs
        self.stored += other.stored
        self.no_seat += other.no_seat
        self.errors += other.errors
        self.rows += other.rows


class _LockedLimiter(RateLimiter):
    """跨线程串行化的限流器：并发抓取时全作业共享同一个间隔口径。"""

    def __init__(self, min_interval: float) -> None:
        super().__init__(min_interval)
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            super().wait()


def pending_jobs(
    conn: Connection,
    start: date,
    end: date,
    *,
    limit: int | None = None,
    max_attempts: int = _MAX_ATTEMPTS,
    include_existing: bool = False,
) -> list[SeatJob]:
    """查询区间内待补采席位明细的 (日期, 个股)。

    ``include_existing=True`` 会重新抓取「已有席位行、但台账还没有记录」的
    任务：用于修复历史聚合口径（如重复求和）后重跑，不会重做已完成任务。
    """
    with conn.cursor() as cur:
        cur.execute(_SELECT_PENDING, (start, end, include_existing, max_attempts, limit))
        return [
            SeatJob(trade_date=row[0], symbol=row[1], reason=row[2], attempts=row[3])
            for row in cur.fetchall()
        ]


def count_pending(
    conn: Connection,
    start: date,
    end: date,
    *,
    max_attempts: int = _MAX_ATTEMPTS,
    include_existing: bool = False,
) -> int:
    with conn.cursor() as cur:
        cur.execute(_COUNT_PENDING, (start, end, include_existing, max_attempts))
        row = cur.fetchone()
    return int(row[0]) if row else 0


def reset_errors(conn: Connection, start: date, end: date) -> int:
    """把区间内的 error 台账重置为可重试（不清除已入库的席位行）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE lhb_seat_backfill
            SET attempts = 0, updated_at = now()
            WHERE status = 'error' AND trade_date BETWEEN %s AND %s
            """,
            (start, end),
        )
        return cur.rowcount or 0


def _mark(
    conn: Connection,
    job: SeatJob,
    status: str,
    seat_count: int,
    error: str | None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            _MARK,
            (
                job.trade_date,
                job.symbol,
                status,
                seat_count,
                (error or "")[:2000] or None,
            ),
        )


def run_backfill(
    conn: Connection,
    jobs: Sequence[SeatJob],
    *,
    workers: int = 4,
    min_interval: float = 0.125,
    fetch: Callable[..., SeatFetchResult] = fetch_seat_records,
) -> BackfillStats:
    """并发抓取一批任务并写库；单任务失败只记台账，不中断整批。"""
    stats = BackfillStats()
    if not jobs:
        return stats

    limiter = _LockedLimiter(min_interval)

    def _one(job: SeatJob) -> tuple[SeatJob, SeatFetchResult | None, Exception | None]:
        try:
            return job, fetch(job.symbol, job.trade_date, job.reason, limiter), None
        except Exception as exc:  # noqa: BLE001 - 单任务失败不能带走整批
            return job, None, exc

    if workers <= 1 or len(jobs) == 1:
        outcomes = [_one(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_one, jobs))

    for job, result, exc in outcomes:
        stats.jobs += 1
        records = result.records if result is not None else []
        errors = list(result.errors) if result is not None else []
        if exc is not None:
            errors.append(f"{type(exc).__name__}: {exc}")

        if records:
            stats.rows += store_top_traders(conn, records)
            stats.stored += 1
        if errors:
            stats.errors += 1
            _mark(conn, job, "error", len(records), "; ".join(errors))
        elif records:
            _mark(conn, job, "done", len(records), None)
        else:
            stats.no_seat += 1
            _mark(conn, job, "no_seat", 0, None)

    return stats
