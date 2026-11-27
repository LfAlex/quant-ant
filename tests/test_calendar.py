from datetime import date

import pandas as pd
import pytest

from quant.data.calendar import latest_trade_date, open_days, resolve_trade_date, union_calendar


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params):
        self.conn.calls.append((sql, params))

    def fetchone(self):
        return self.conn.one.pop(0)

    def fetchall(self):
        return self.conn.all.pop(0)


class _FakeConnection:
    def __init__(self, *, one=(), all=()):
        self.one = list(one)
        self.all = list(all)
        self.calls = []

    def cursor(self):
        return _FakeCursor(self)


def test_latest_trade_date_aligns_sunday_to_friday():
    friday = date(2026, 11, 13)
    sunday = date(2026, 11, 15)
    conn = _FakeConnection(one=[(friday,)])

    assert latest_trade_date(conn, sunday) == friday
    assert conn.calls[0][1] == (sunday,)


def test_latest_trade_date_requires_calendar_coverage():
    conn = _FakeConnection(one=[(None,)])

    with pytest.raises(ValueError, match="交易日历"):
        latest_trade_date(conn, date(2026, 11, 15))


@pytest.mark.parametrize(
    ("offset", "days", "expected"),
    [
        (2, [(date(2026, 11, 16),), (date(2026, 11, 17),)], date(2026, 11, 17)),
        (-2, [(date(2026, 11, 12),), (date(2026, 11, 11),)], date(2026, 11, 11)),
    ],
)
def test_resolve_trade_date_supports_positive_and_negative_offsets(offset, days, expected):
    conn = _FakeConnection(one=[(date(2026, 11, 13),)], all=[days])

    assert resolve_trade_date(conn, date(2026, 11, 15), offset) == expected
    assert conn.calls[1][1] == (date(2026, 11, 13), abs(offset))


def test_resolve_trade_date_zero_offset_keeps_aligned_open_day():
    conn = _FakeConnection(one=[(date(2026, 11, 13),)])

    assert resolve_trade_date(conn, date(2026, 11, 15)) == date(2026, 11, 13)
    assert len(conn.calls) == 1


def test_resolve_trade_date_rejects_insufficient_calendar():
    conn = _FakeConnection(one=[(date(2026, 11, 13),)], all=[[(date(2026, 11, 16),)]])

    with pytest.raises(ValueError, match="移动 2 个开市日"):
        resolve_trade_date(conn, date(2026, 11, 13), 2)


def test_open_days_returns_only_open_days_and_validates_coverage():
    conn = _FakeConnection(
        all=[
            [
                (date(2026, 11, 13), True),
                (date(2026, 11, 14), False),
                (date(2026, 11, 15), False),
                (date(2026, 11, 16), True),
            ]
        ]
    )
    assert open_days(conn, date(2026, 11, 13), date(2026, 11, 16)) == {
        date(2026, 11, 13),
        date(2026, 11, 16),
    }

    with pytest.raises(ValueError, match="区间无效"):
        open_days(_FakeConnection(), date(2026, 11, 16), date(2026, 11, 13))
    with pytest.raises(ValueError, match="未覆盖"):
        open_days(_FakeConnection(all=[[]]), date(2026, 11, 13), date(2026, 11, 16))


def test_union_takes_open_from_either_source():
    ak = [date(2024, 9, 30), date(2024, 10, 8)]  # akshare 说 10-08 开市
    bao = pd.DataFrame(
        {
            "calendar_date": ["2024-09-28", "2024-09-29", "2024-09-30", "2024-10-08"],
            "is_trading_day": ["0", "0", "1", "0"],  # baostock 说 10-08 休市
        }
    )

    cal = union_calendar(ak, bao)

    by_day = dict(zip(cal["cal_date"], cal["is_open"], strict=True))
    assert by_day[date(2024, 9, 30)]  # 双源一致开市
    assert by_day[date(2024, 10, 8)]  # 冲突按并集取开市
    assert not by_day[date(2024, 9, 28)]  # 周末休市
    # 网格覆盖 9-28 ~ 10-08 全部日历日
    assert set(cal["cal_date"]) == set(pd.date_range("2024-09-28", "2024-10-08").date)


def test_union_extends_grid_beyond_baostock_range():
    ak = [date(2024, 12, 31), date(2025, 1, 2)]  # akshare 覆盖到 baostock 范围外
    bao = pd.DataFrame(
        {"calendar_date": ["2024-12-30", "2024-12-31"], "is_trading_day": ["1", "1"]}
    )

    cal = union_calendar(ak, bao)

    by_day = dict(zip(cal["cal_date"], cal["is_open"], strict=True))
    assert by_day[date(2025, 1, 2)]
    assert not by_day[date(2025, 1, 1)]  # 元旦休市
    assert date(2024, 12, 30) in by_day


def test_union_empty_inputs():
    cal = union_calendar([], pd.DataFrame(columns=["calendar_date", "is_trading_day"]))

    assert cal.empty
    assert list(cal.columns) == ["cal_date", "is_open"]
