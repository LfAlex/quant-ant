from datetime import UTC, date, datetime, time

import pytest

from quant.tasks.definitions import (
    _next_occurrence,
    _resolve_date_rule,
    _validate_schedule,
)


def test_weekly_schedule_supports_multiple_iso_weekdays() -> None:
    after = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)  # 周日 18:00
    actual = _next_occurrence("weekly", time(18, 0), after, weekdays=[1, 3, 5], month_day=1)
    assert actual == datetime(2026, 11, 16, 10, 0, tzinfo=UTC)


def test_monthly_31_skips_short_month_and_month_end_uses_last_day() -> None:
    january_31 = datetime(2026, 1, 31, 10, 0, tzinfo=UTC)
    assert _next_occurrence(
        "monthly", time(18, 0), january_31, weekdays=[], month_day=31
    ) == datetime(2026, 3, 31, 10, 0, tzinfo=UTC)
    assert _next_occurrence(
        "monthly", time(18, 0), january_31, weekdays=[], month_day=-1
    ) == datetime(2026, 2, 28, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(-1, date(2026, 11, 12)), (0, date(2026, 11, 13)), (1, date(2026, 11, 16))],
)
def test_workday_rule_normalizes_sunday_before_offset(offset, expected) -> None:
    assert _resolve_date_rule(None, date(2026, 11, 15), "workday", offset, None) == expected


def test_calendar_and_fixed_rules_do_not_require_calendar() -> None:
    sunday = date(2026, 11, 15)
    assert _resolve_date_rule(None, sunday, "calendar_day", 1, None) == date(2026, 11, 16)
    assert _resolve_date_rule(None, sunday, "fixed", 30, date(2026, 10, 1)) == date(2026, 10, 1)


def test_periodic_backtest_and_invalid_weekly_are_rejected() -> None:
    common = {
        "run_at": None,
        "schedule_time": time(18, 0),
        "date_offset": 0,
        "date_rule": "trading_day",
        "fixed_date": None,
        "month_day": 1,
        "auto_retry_limit": 0,
        "auto_retry_interval_seconds": 300,
    }
    with pytest.raises(ValueError, match="策略回测"):
        _validate_schedule(kind="strategy_backtest", schedule_type="weekly", weekdays=[1], **common)
    with pytest.raises(ValueError, match="至少选择"):
        _validate_schedule(kind="daily_ingest", schedule_type="weekly", weekdays=[], **common)
