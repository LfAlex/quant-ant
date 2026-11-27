"""指数日线增量合并与任务内刷新的回归。

两个易错点：
1. store_index_daily 是整体覆盖语义，每日增量若用它会把长历史截断；
2. 指数刷新失败不能改变个股同步的成败结论。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from quant.data.index_members import append_index_daily, load_index_daily, store_index_daily
from quant.tasks import ingest


def _frame(rows: list[tuple[date, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": [item[0] for item in rows],
            "open": [item[1] for item in rows],
            "high": [item[1] + 1 for item in rows],
            "low": [item[1] - 1 for item in rows],
            "close": [item[1] for item in rows],
            "volume": [1000.0 for _ in rows],
            "amount": [2000.0 for _ in rows],
        }
    )


def test_append_index_daily_keeps_existing_history(tmp_path: Path) -> None:
    history = _frame([(date(2007, 1, 4), 2000.0), (date(2007, 1, 5), 2010.0)])
    append_index_daily(tmp_path, "000001.SH", history, source="akshare:sina")

    recent = _frame([(date(2026, 11, 25), 3500.0), (date(2026, 11, 26), 3520.0)])
    _path, rows = append_index_daily(tmp_path, "000001.SH", recent, source="akshare:sina")

    loaded = load_index_daily(tmp_path, "000001.SH")
    assert rows == 4
    assert len(loaded) == 4
    assert loaded["trade_date"].min() == date(2007, 1, 4)
    assert loaded["trade_date"].max() == date(2026, 11, 26)


def test_append_index_daily_overwrites_overlapping_day(tmp_path: Path) -> None:
    append_index_daily(
        tmp_path, "000001.SH", _frame([(date(2026, 11, 26), 3000.0)]), source="akshare:sina"
    )
    append_index_daily(
        tmp_path, "000001.SH", _frame([(date(2026, 11, 26), 3520.0)]), source="akshare:eastmoney"
    )

    loaded = load_index_daily(tmp_path, "000001.SH")
    assert len(loaded) == 1
    assert loaded.loc[0, "close"] == pytest.approx(3520.0)
    assert loaded.loc[0, "source"] == "akshare:eastmoney"


def test_append_index_daily_fills_missing_amount_from_existing(tmp_path: Path) -> None:
    """新浪源没有成交额，重叠日合并后不能把已有 amount 冲成空值。"""
    with_amount = _frame([(date(2026, 11, 26), 3520.0)])
    append_index_daily(tmp_path, "000001.SH", with_amount, source="akshare:eastmoney")

    without_amount = _frame([(date(2026, 11, 26), 3530.0)])
    without_amount["amount"] = float("nan")
    append_index_daily(tmp_path, "000001.SH", without_amount, source="akshare:sina")

    loaded = load_index_daily(tmp_path, "000001.SH")
    assert len(loaded) == 1
    assert loaded.loc[0, "close"] == pytest.approx(3530.0)
    assert loaded.loc[0, "amount"] == pytest.approx(2000.0)


def test_store_index_daily_still_truncates_on_purpose(tmp_path: Path) -> None:
    store_index_daily(
        tmp_path, "000001.SH", _frame([(date(2007, 1, 4), 2000.0)]), source="akshare:sina"
    )
    store_index_daily(
        tmp_path, "000001.SH", _frame([(date(2026, 11, 26), 3520.0)]), source="akshare:sina"
    )

    loaded = load_index_daily(tmp_path, "000001.SH")
    assert len(loaded) == 1, "整体覆盖语义保留，避免调用方误用 append 之外的路径"


class _FakeTaskService:
    def __init__(self) -> None:
        self.logs: list[tuple[str, str]] = []

    def should_cancel(self, task_id: int) -> bool:
        return False

    def log(self, task_id: int, level: str, message: str) -> None:
        self.logs.append((level, message))


def test_refresh_index_daily_isolates_failures(tmp_path: Path, monkeypatch) -> None:
    def broken(code: str, start: date, end: date) -> pd.DataFrame:
        raise RuntimeError("源不可用")

    monkeypatch.setattr(ingest, "fetch_index_daily", broken)
    service = _FakeTaskService()

    detail = ingest._refresh_index_daily(
        task_service=service,  # type: ignore[arg-type]
        task_id=1,
        data_dir=tmp_path,
        start=date(2026, 11, 1),
        end=date(2026, 11, 26),
    )

    assert detail["codes"] == {}
    assert len(detail["failures"]) == 6
    assert any(level == "warning" for level, _ in service.logs)


def test_refresh_index_daily_stops_when_cancelled(tmp_path: Path) -> None:
    class _Cancelled(_FakeTaskService):
        def should_cancel(self, task_id: int) -> bool:
            return True

    detail = ingest._refresh_index_daily(
        task_service=_Cancelled(),  # type: ignore[arg-type]
        task_id=1,
        data_dir=tmp_path,
        start=date(2026, 11, 1),
        end=date(2026, 11, 26),
    )

    assert detail["cancelled"] is True
    assert detail["codes"] == {}
