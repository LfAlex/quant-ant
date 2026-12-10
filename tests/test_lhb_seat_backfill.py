"""龙虎榜席位明细补采（断点续传）测试。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from quant.data.lhb_seat_backfill import (
    SeatJob,
    count_pending,
    pending_jobs,
    reset_errors,
    run_backfill,
)
from quant.data.top_traders import SeatFetchResult, TopTraderRecord

DAY = date(2016, 1, 5)


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        self.conn.sql.append(text)
        self.conn.params.append(params)
        if "INSERT INTO lhb_seat_backfill" in text:
            self.conn.marks.append(params)
            self._rows = []
        elif "UPDATE lhb_seat_backfill" in text:
            self._rows = []
            self.conn.reset_count = 4
        elif "count(DISTINCT" in text:
            self._rows = [(self.conn.pending_count,)]
        elif "FROM top_traders t" in text:
            self._rows = list(self.conn.pending)
        else:
            self._rows = []

    def executemany(self, sql: str, rows: Any) -> None:
        self.conn.sql.append(" ".join(sql.split()))
        self.conn.stored.extend(tuple(row) for row in rows)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    @property
    def rowcount(self) -> int:
        return getattr(self.conn, "reset_count", 0)


class _Conn:
    def __init__(
        self,
        *,
        pending: list[tuple[Any, ...]] | None = None,
        pending_count: int = 0,
    ) -> None:
        self.pending = pending or []
        self.pending_count = pending_count
        self.sql: list[str] = []
        self.params: list[Any] = []
        self.stored: list[tuple[Any, ...]] = []
        self.marks: list[Any] = []
        self.reset_count = 0

    def cursor(self) -> _Cursor:
        return _Cursor(self)


def _record(symbol: str, seat: str) -> TopTraderRecord:
    return TopTraderRecord(
        trade_date=DAY,
        symbol=symbol,
        reason="日涨幅偏离",
        seat_name=seat,
        buy_amount=1e7,
        sell_amount=0.0,
        net_amount=1e7,
    )


def test_pending_jobs_maps_rows_and_passes_range_params() -> None:
    conn = _Conn(
        pending=[
            (DAY, "600000.SH", "日涨幅偏离", 0),
            (DAY, "920067.BJ", None, 2),
        ]
    )
    jobs = pending_jobs(conn, DAY, DAY, limit=10, max_attempts=3)

    assert jobs == [
        SeatJob(trade_date=DAY, symbol="600000.SH", reason="日涨幅偏离", attempts=0),
        SeatJob(trade_date=DAY, symbol="920067.BJ", reason=None, attempts=2),
    ]
    text = conn.sql[-1]
    assert "LEFT JOIN lhb_seat_backfill" in text
    assert "seat_name = ''" in text
    assert "NOT IN ('done', 'no_seat')" in text
    assert conn.params[-1] == (DAY, DAY, False, 3, 10)

    conn.params.clear()
    pending_jobs(conn, DAY, DAY, include_existing=True)
    assert conn.params[-1][2] is True


def test_count_pending_reads_scalar() -> None:
    conn = _Conn(pending_count=235)
    assert count_pending(conn, DAY, DAY) == 235


def test_reset_errors_updates_only_error_rows() -> None:
    conn = _Conn()
    assert reset_errors(conn, DAY, DAY) == 4
    text = conn.sql[-1]
    assert "UPDATE lhb_seat_backfill" in text
    assert "status = 'error'" in text


def test_run_backfill_marks_done_no_seat_and_error_without_touching_summary() -> None:
    jobs = [
        SeatJob(DAY, "600000.SH", "r"),
        SeatJob(DAY, "600001.SH", "r"),
        SeatJob(DAY, "600002.SH", "r"),
        SeatJob(DAY, "600003.SH", "r"),
        SeatJob(DAY, "600004.SH", "r"),
    ]

    def fake_fetch(symbol, trade_date, reason, limiter):
        if symbol == "600000.SH":
            return SeatFetchResult([_record(symbol, "机构专用")], [])
        if symbol == "600001.SH":
            return SeatFetchResult([], [])
        if symbol == "600002.SH":
            return SeatFetchResult([], ["卖出: SourceBanned: boom"])
        if symbol == "600003.SH":
            raise RuntimeError("network down")
        return SeatFetchResult([_record(symbol, "拉萨天团")], ["卖出: timeout"])

    conn = _Conn()
    stats = run_backfill(conn, jobs, workers=2, min_interval=0.0, fetch=fake_fetch)

    assert stats.jobs == 5
    assert stats.stored == 2
    assert stats.no_seat == 1
    assert stats.errors == 3
    assert stats.rows == 2

    statuses = {params[1]: params[2] for params in conn.marks}
    assert statuses["600000.SH"] == "done"
    assert statuses["600001.SH"] == "no_seat"
    assert statuses["600002.SH"] == "error"
    assert statuses["600003.SH"] == "error"
    assert statuses["600004.SH"] == "error"

    # 部分成功也要留下记录，重跑靠 upsert 幂等合并
    assert {row[1] for row in conn.stored} == {"600000.SH", "600004.SH"}
    assert not any("DELETE" in text for text in conn.sql)
    assert all(
        "ON CONFLICT (trade_date, symbol, reason, seat_name)" in text
        for text in conn.sql
        if "INSERT INTO top_traders" in text
    )


def test_run_backfill_empty_jobs_is_noop() -> None:
    conn = _Conn()
    stats = run_backfill(conn, [], fetch=lambda *a, **k: pytest.fail("must not fetch"))
    assert stats.jobs == 0
    assert conn.sql == []
