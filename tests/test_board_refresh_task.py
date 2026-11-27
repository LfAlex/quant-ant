"""任务中心「板块归属刷新」执行器回归：参数归一、成功/失败终态。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from quant.data.boards import STEPS, BoardRefreshSummary
from quant.tasks import boards as board_task


class _FakeTaskService:
    def __init__(self) -> None:
        self.progress_calls: list[tuple[int, int | None, str]] = []
        self.succeeded: dict[str, Any] | None = None
        self.failed: tuple[str, dict[str, Any]] | None = None

    def progress(
        self, task_id: int, current: int, *, total: int | None = None, message: str = ""
    ) -> None:
        self.progress_calls.append((current, total, message))

    def succeed(self, task_id: int, payload: dict[str, Any] | None = None) -> None:
        self.succeeded = payload or {}

    def fail(self, task_id: int, error: str, payload: dict[str, Any] | None = None) -> None:
        self.failed = (error, payload or {})


class _FakeConn:
    def close(self) -> None:
        pass


def test_normalize_defaults_all_sources_on() -> None:
    params = board_task.normalize_board_params({})

    assert params["include_sw"] is True
    assert params["include_em"] is True
    assert params["include_concepts"] is True
    assert params["snap_date"] == date.today().isoformat()


def test_normalize_rejects_bad_date() -> None:
    with pytest.raises(ValueError):
        board_task.normalize_board_params({"snap_date": "2026/11/27"})


def test_execute_marks_success_and_reports_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()

    def fake_refresh(conn, snap_date, **kwargs):
        kwargs["on_step"]("sw_industry")
        return BoardRefreshSummary(
            sw_rows=5224,
            em_industry_rows=5582,
            concept_rows=81290,
            symbols=5594,
            snap_date=snap_date,
        )

    monkeypatch.setattr(board_task, "refresh_boards", fake_refresh)

    board_task.execute_board_refresh(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[arg-type]
        params={"snap_date": "2026-11-27"},
    )

    assert service.failed is None
    assert service.succeeded is not None
    assert service.succeeded["sw_rows"] == 5224
    assert service.succeeded["concept_rows"] == 81290
    assert service.progress_calls[-1][0] == len(STEPS)


def test_execute_marks_failure_when_source_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()

    def fake_refresh(conn, snap_date, **kwargs):
        return BoardRefreshSummary(failures={"em": "ProxyError"}, snap_date=snap_date)

    monkeypatch.setattr(board_task, "refresh_boards", fake_refresh)

    board_task.execute_board_refresh(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[arg-type]
        params={},
    )

    assert service.succeeded is None
    assert service.failed is not None
    assert "ProxyError" in service.failed[0]


def test_execute_swallows_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()

    def boom(*args, **kwargs):
        raise RuntimeError("数据库断开")

    monkeypatch.setattr(board_task, "refresh_boards", boom)

    board_task.execute_board_refresh(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        connect_fn=lambda: _FakeConn(),  # type: ignore[arg-type]
        params={},
    )

    assert service.failed is not None
    assert "RuntimeError" in service.failed[0]
