import pandas as pd

from scripts.audit_daily_bars import audit_bars


def test_audit_flags_corrupt_rows_but_allows_suspension():
    rows = pd.DataFrame(
        {
            "date": ["2024-01-01", "2024-01-01", "2023-12-29"],
            "open": [10, 10, None],
            "high": [11, 9, None],
            "low": [9, 9, None],
            "close": [10, 10, None],
            "volume": [100, -1, 0],
            "tradestatus": [1, 1, 0],
        }
    )
    assert audit_bars(rows, 2024) == {
        "wrong_year_or_date": 1,
        "duplicate_date": 1,
        "invalid_ohlc": 1,
        "invalid_volume": 1,
    }
