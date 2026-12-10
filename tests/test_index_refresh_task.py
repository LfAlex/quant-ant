"""任务中心「大盘指数日线刷新」回归：参数归一、amount 补齐、执行终态。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from quant.tasks import index_refresh as task
from quant.tasks.index_refresh import INDEX_REFRESH_CODES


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


def test_normalize_defaults() -> None:
    p = task.normalize_index_params({})
    assert p["trade_date"] == date.today().isoformat()
    assert p["lookback_days"] == 3
    assert p["codes"] == list(INDEX_REFRESH_CODES)


@pytest.mark.parametrize(
    "params",
    [
        {"trade_date": "2026/11/27"},
        {"lookback_days": -1},
        {"lookback_days": 31},
        {"lookback_days": "abc"},
        {"codes": ["000001.SH", "000001.SH"]},
        {"codes": ["bad-code"]},
        {"codes": []},
    ],
)
def test_normalize_rejects_bad_params(params: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        task.normalize_index_params(params)


def test_refresh_fills_amount_from_baostock(monkeypatch: pytest.MonkeyPatch) -> None:
    """新浪无成交额时，用 baostock 数据二次合并补回。"""
    sina = pd.DataFrame(
        {
            "trade_date": [date(2026, 11, 27)],
            "open": [1.0],
            "high": [2.0],
            "low": [0.5],
            "close": [1.5],
            "volume": [100.0],
            "amount": [float("nan")],
        }
    )
    bs = sina.assign(amount=[999.0])
    calls: list[tuple[str, str | None]] = []

    def fake_fetch(code, start, end):  # type: ignore[no-untyped-def]
        return sina.copy()

    def fake_append(data_dir, code, daily, *, source=None):  # type: ignore[no-untyped-def]
        calls.append((code, source))
        return Path("x"), 1

    class _FakeBS:
        def fetch_index_daily(self, code, start, end):  # type: ignore[no-untyped-def]
            return bs.copy()

        def logout(self) -> None:
            pass

    monkeypatch.setattr(task, "fetch_index_daily", fake_fetch)
    monkeypatch.setattr(task, "append_index_daily", fake_append)
    monkeypatch.setattr(task, "BaostockAdapter", _FakeBS)

    detail = task.refresh_indices(
        Path("data"), ["000001.SH", "899050.BJ"], date(2026, 11, 27), date(2026, 11, 27)
    )

    assert detail["failures"] == {}
    assert detail["results"]["000001.SH"]["amount_filled"] is True
    assert "amount_filled" not in detail["results"]["899050.BJ"]
    assert calls == [("000001.SH", None), ("000001.SH", "baostock:index"), ("899050.BJ", None)]


def test_execute_marks_success(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()
    monkeypatch.setattr(
        task,
        "refresh_indices",
        lambda data_dir, codes, start, end, *, on_step=None: {
            "results": {c: {"rows": 10} for c in codes},
            "failures": {},
            "amount_failures": {},
        },
    )
    task.execute_index_refresh(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        data_dir=Path("data"),
        params={"trade_date": "2026-11-27", "codes": ["000001.SH"]},
    )
    assert service.failed is None
    assert service.succeeded is not None
    assert service.succeeded["codes"] == ["000001.SH"]
    assert service.progress_calls[-1][0] == 1


def test_execute_marks_failure_on_source_error(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeTaskService()
    monkeypatch.setattr(
        task,
        "refresh_indices",
        lambda data_dir, codes, start, end, *, on_step=None: {
            "results": {},
            "failures": {"000001.SH": "ValueError: empty"},
            "amount_failures": {},
        },
    )
    task.execute_index_refresh(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        data_dir=Path("data"),
        params={"codes": ["000001.SH"]},
    )
    assert service.succeeded is None
    assert service.failed is not None
    assert "000001.SH" in service.failed[0]
