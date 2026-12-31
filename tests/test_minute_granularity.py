"""分钟数据粒度识别：防止 1 分钟与 5 分钟混写同一份数据。

分钟库不存周期字段，混写会让 10/15/30/60 分钟聚合把同一段行情算两遍。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

import quant.data.ingestion.baostock_adapter as baostock_adapter_module
from quant.data import minutes as minutes_module
from quant.data.minutes import fetch_history_minutes, infer_minute_period


def _bars(start: datetime, step_minutes: int, count: int) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "datetime": [start + timedelta(minutes=step_minutes * i) for i in range(count)],
            "symbol": ["000001.SH"] * count,
            "open": [1.0] * count,
            "high": [1.0] * count,
            "low": [1.0] * count,
            "close": [1.0] * count,
            "volume": [1.0] * count,
            "amount": [1.0] * count,
        }
    )


class _FakeBaostockAdapter:
    instances: list[_FakeBaostockAdapter] = []

    def __init__(self, *args, **kwargs) -> None:
        self.calls: list[tuple[str, date, date, str]] = []
        _FakeBaostockAdapter.instances.append(self)

    def fetch_minutes(
        self, symbol: str, start: date, end: date, frequency: str = "5"
    ) -> pd.DataFrame:
        self.calls.append((symbol, start, end, frequency))
        return _bars(datetime(start.year, start.month, start.day, 9, 35), 5, 48).assign(
            symbol=symbol
        )


@pytest.fixture(autouse=True)
def _reset_history_state() -> Iterator[None]:
    minutes_module._HISTORY_ADAPTER = None
    minutes_module._HISTORY_CACHE.clear()
    _FakeBaostockAdapter.instances.clear()
    yield
    minutes_module._HISTORY_ADAPTER = None
    minutes_module._HISTORY_CACHE.clear()


def test_detects_one_minute_bars() -> None:
    frame = _bars(datetime(2026, 11, 26, 9, 31), 1, 60)
    assert infer_minute_period(frame) == "1"


def test_detects_five_minute_bars() -> None:
    frame = _bars(datetime(2026, 11, 26, 9, 35), 5, 48)
    assert infer_minute_period(frame) == "5"


def test_detects_five_minute_bars_across_days() -> None:
    """跨日、跨午休的大间隔不能把中位数带偏。"""
    first = _bars(datetime(2026, 11, 25, 9, 35), 5, 48)
    second = _bars(datetime(2026, 11, 26, 9, 35), 5, 48)
    assert infer_minute_period(pd.concat([first, second], ignore_index=True)) == "5"


def test_empty_frame_defaults_to_one_minute() -> None:
    empty = pd.DataFrame(columns=["datetime", "symbol", "close"])
    assert infer_minute_period(empty) == "1"
    assert infer_minute_period(None) == "1"  # type: ignore[arg-type]


def test_single_bar_defaults_to_one_minute() -> None:
    frame = _bars(datetime(2026, 11, 26, 9, 35), 5, 1)
    assert infer_minute_period(frame) == "1"


def test_ignores_zero_gaps_from_duplicate_timestamps() -> None:
    frame = _bars(datetime(2026, 11, 26, 9, 35), 5, 10)
    dup = pd.concat([frame, frame.iloc[[0]]], ignore_index=True)
    assert infer_minute_period(dup) == "5"


def test_date_type_is_not_confused_with_datetime() -> None:
    """回归：列名存在但为空时不能抛异常。"""
    frame = pd.DataFrame({"datetime": [], "symbol": []})
    assert infer_minute_period(frame) == "1"
    assert date(2026, 11, 26) < date(2026, 11, 27)


def test_history_minutes_caches_by_symbol_and_day(monkeypatch) -> None:
    monkeypatch.setattr(baostock_adapter_module, "BaostockAdapter", _FakeBaostockAdapter)
    day = date(2026, 10, 28)

    first = fetch_history_minutes("000001.SZ", day)
    second = fetch_history_minutes("000001.sz", day)

    adapter = _FakeBaostockAdapter.instances[0]
    assert adapter.calls == [("000001.SZ", day, day, "5")]
    assert len(first) == 48
    assert first.equals(second)


def test_history_minutes_returns_copy_of_cached_frame(monkeypatch) -> None:
    monkeypatch.setattr(baostock_adapter_module, "BaostockAdapter", _FakeBaostockAdapter)
    day = date(2026, 10, 28)

    first = fetch_history_minutes("000001.SZ", day)
    first.loc[:, "close"] = -1.0
    second = fetch_history_minutes("000001.SZ", day)

    assert float(second["close"].iloc[0]) == 1.0


def test_history_minutes_skips_non_cn_exchanges(monkeypatch) -> None:
    monkeypatch.setattr(baostock_adapter_module, "BaostockAdapter", _FakeBaostockAdapter)

    frame = fetch_history_minutes("899050.BJ", date(2026, 10, 28))

    assert frame.empty
    assert _FakeBaostockAdapter.instances == []


def test_history_minutes_rejects_non_five_minute_frequency() -> None:
    with pytest.raises(ValueError, match="5 分钟"):
        fetch_history_minutes("000001.SZ", date(2026, 10, 28), frequency="1")


def test_history_minutes_resets_adapter_after_failure(monkeypatch) -> None:
    monkeypatch.setattr(baostock_adapter_module, "BaostockAdapter", _FakeBaostockAdapter)
    day = date(2026, 10, 28)

    failing = _FakeBaostockAdapter()

    def fail_fetch(*_args, **_kwargs):
        raise ConnectionError("login lost")

    failing.fetch_minutes = fail_fetch  # type: ignore[method-assign]
    minutes_module._HISTORY_ADAPTER = failing

    with pytest.raises(ConnectionError):
        fetch_history_minutes("000001.SZ", day)

    assert minutes_module._HISTORY_ADAPTER is None

    recovered = fetch_history_minutes("000001.SZ", day)
    assert not recovered.empty
    assert minutes_module._HISTORY_ADAPTER is not None
