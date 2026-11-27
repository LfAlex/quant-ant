"""日终主链路缺口发现逻辑的回归：只认成功状态，且不重复入队。"""

from __future__ import annotations

from datetime import date
from typing import Any

from scripts.backfill_pipeline import missing_dates, queued_dates


class _FakeCursor:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.executed: list[tuple[str, Any]] = []

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))

    def fetchall(self) -> list[Any]:
        return self.rows

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


class _FakeConn:
    def __init__(self, rows: list[Any]) -> None:
        self.cursor_obj = _FakeCursor(rows)

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj


def test_missing_dates_treats_degraded_as_done() -> None:
    conn = _FakeConn([(date(2026, 11, 23),)])

    rows = missing_dates(conn, date(2026, 11, 1), date(2026, 11, 26))  # type: ignore[arg-type]

    assert rows == [date(2026, 11, 23)]
    _sql, params = conn.cursor_obj.executed[0]
    assert params[0] == date(2026, 11, 1)
    assert params[1] == date(2026, 11, 26)
    assert params[2] == ["done", "degraded"], "degraded 是跑完但有告警，默认不应重跑"


def test_redo_degraded_narrows_success_to_done() -> None:
    conn = _FakeConn([])

    missing_dates(conn, date(2026, 11, 1), date(2026, 11, 26), redo_degraded=True)  # type: ignore[arg-type]

    _sql, params = conn.cursor_obj.executed[0]
    assert params[2] == ["done"], "--redo-degraded 时 degraded 才回到缺口里"


def test_queued_dates_returns_set() -> None:
    conn = _FakeConn([(date(2026, 11, 26),), (date(2026, 11, 25),)])

    assert queued_dates(conn) == {date(2026, 11, 26), date(2026, 11, 25)}  # type: ignore[arg-type]
    sql, params = conn.cursor_obj.executed[0]
    assert "queued" in sql and "running" in sql
    assert params is None


def test_enqueue_params_match_pipeline_request_contract() -> None:
    """入队参数必须能通过 dispatcher 侧 run_pipeline_task 的校验。"""
    from quant.api.schemas import PipelineRunStartRequest

    params = {
        "trade_date": "2026-11-23",
        "mode": "manual",
        "force": False,
        "fund_flow_backfill_days": 0,
    }
    request = PipelineRunStartRequest.model_validate(params)

    assert request.trade_date == date(2026, 11, 23)
    assert request.mode == "manual"
    assert request.fund_flow_backfill_days == 0
