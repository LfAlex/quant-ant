from datetime import date

from quant.api.repository import _latest_data_trade_date


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params=()):
        self.conn.calls.append((sql, params))

    def fetchone(self):
        return self.conn.one.pop(0)


class _FakeConnection:
    def __init__(self, *, one=()):
        self.one = list(one)
        self.calls = []

    def cursor(self):
        return _FakeCursor(self)


def test_latest_data_trade_date_prefers_fund_flow():
    friday = date(2026, 11, 27)
    conn = _FakeConnection(one=[(True,), (friday,)])

    assert _latest_data_trade_date(conn) == friday
    assert "fund_flow" in conn.calls[1][0]


def test_latest_data_trade_date_falls_back_to_next_daily_table():
    thursday = date(2026, 11, 26)
    conn = _FakeConnection(one=[(False,), (False,), (True,), (thursday,)])

    assert _latest_data_trade_date(conn) == thursday
    assert "daily_valuation" in conn.calls[3][0]


def test_latest_data_trade_date_falls_back_to_calendar_when_no_data():
    friday = date(2026, 11, 27)
    conn = _FakeConnection(one=[(False,), (False,), (False,), (friday,)])

    assert _latest_data_trade_date(conn) == friday
    assert "trade_calendar" in conn.calls[-1][0]
