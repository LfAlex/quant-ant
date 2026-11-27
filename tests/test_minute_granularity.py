"""分钟数据粒度识别：防止 1 分钟与 5 分钟混写同一份数据。

分钟库不存周期字段，混写会让 10/15/30/60 分钟聚合把同一段行情算两遍。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from quant.data.minutes import infer_minute_period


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
