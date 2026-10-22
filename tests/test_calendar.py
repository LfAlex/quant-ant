from datetime import date

import pandas as pd

from quant.data.calendar import union_calendar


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
