"""票 20 测试：rqalpha 语义对照器。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from rqalpha.const import TRADING_CALENDAR_TYPE
from rqalpha.interface import AbstractDataSource

from quant.backtest.rqalpha_parity import (
    REQUIRED_BEHAVIORS,
    LocalBarDataSource,
    ParityCheck,
    ParityGateError,
    ParityReport,
    ParitySignal,
    _limit_prices,
    from_rqalpha_symbol,
    run_parity,
    to_rqalpha_symbol,
)
from quant.data.adjust import CorporateEvent
from quant.matcher import OrderSide

DAYS = [
    date(2024, 1, 2),
    date(2024, 1, 3),
    date(2024, 1, 4),
    date(2024, 1, 5),
    date(2024, 1, 8),
]


def _bar(
    day: date,
    symbol: str,
    pre_close: float,
    close: float,
    *,
    volume: float = 10_000.0,
    suspended: bool = False,
) -> dict[str, object]:
    return {
        "trade_date": day,
        "symbol": symbol,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "pre_close": pre_close,
        "volume": 0.0 if suspended else volume,
        "is_suspended": suspended,
    }


def _make_scenario_bars() -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for day in DAYS:
        if day <= date(2024, 1, 3):
            rows.append(_bar(day, "600001.SH", 10.0, 10.0))
        elif day == date(2024, 1, 4):
            # 前收 10，收盘 11 = 涨停
            rows.append(_bar(day, "600001.SH", 10.0, 11.0))
        else:
            rows.append(_bar(day, "600001.SH", 11.0, 11.0))

        if day < date(2024, 1, 4):
            rows.append(_bar(day, "600002.SH", 10.0, 10.0))
        elif day == date(2024, 1, 4):
            # 前收 10，收盘 9 = 跌停
            rows.append(_bar(day, "600002.SH", 10.0, 9.0))
        else:
            rows.append(_bar(day, "600002.SH", 9.0, 9.0))

        if day == date(2024, 1, 3):
            rows.append(_bar(day, "600003.SH", 10.0, 10.0, suspended=True))
        else:
            rows.append(_bar(day, "600003.SH", 10.0, 10.0))

        rows.append(_bar(day, "600004.SH", 10.0, 10.0))
    return pd.DataFrame(rows)


def _make_signals() -> list[ParitySignal]:
    return [
        ParitySignal(
            "s1", date(2024, 1, 4), "600001.SH", OrderSide.BUY, 100, "limit_up_buy", False
        ),
        ParitySignal("s2", date(2024, 1, 2), "600002.SH", OrderSide.BUY, 100, "baseline_buy", True),
        ParitySignal(
            "s3", date(2024, 1, 4), "600002.SH", OrderSide.SELL, 100, "limit_down_sell", False
        ),
        ParitySignal("s4", date(2024, 1, 3), "600003.SH", OrderSide.BUY, 100, "suspended", False),
        ParitySignal("s5", date(2024, 1, 3), "600004.SH", OrderSide.BUY, 100, "baseline_buy", True),
        ParitySignal(
            "s6", date(2024, 1, 3), "600004.SH", OrderSide.SELL, 100, "t1_same_day", False
        ),
        ParitySignal("s7", date(2024, 1, 4), "600004.SH", OrderSide.SELL, 100, "t1_next_day", True),
    ]


@dataclass
class _Scenario:
    bars: pd.DataFrame
    signals: list[ParitySignal]
    benchmark: pd.Series
    report: ParityReport


@pytest.fixture(scope="module")
def scenario() -> _Scenario:
    bars = _make_scenario_bars()
    benchmark = pd.Series(
        [100.0, 101.0, 102.0, 103.0, 104.0],
        index=pd.DatetimeIndex(DAYS),
        name="benchmark",
    )
    report = run_parity(bars, _make_signals(), benchmark=benchmark)
    return _Scenario(bars=bars, signals=_make_signals(), benchmark=benchmark, report=report)


def _check_by_id(report: ParityReport, signal_id: str) -> ParityCheck:
    matches = [check for check in report.checks if check.signal_id == signal_id]
    assert len(matches) == 1
    return matches[0]


def _trade_keys(rows: list[dict[str, object]]) -> set[tuple[str, str, str]]:
    return {(str(row["trade_date"]), str(row["symbol"]), str(row["side"])) for row in rows}


# ---- 验收 1：本地数据喂入 rqalpha，完整区间可跑 ----


def test_local_bars_feed_rqalpha_full_range(scenario: _Scenario) -> None:
    report = scenario.report
    source = LocalBarDataSource(scenario.bars)
    assert isinstance(source, AbstractDataSource)

    assert report.start_date == DAYS[0]
    assert report.end_date == DAYS[-1]
    assert len(report.quant_trades) == 3
    assert len(report.rqalpha_trades) == 3

    calendar = source.get_trading_calendars()[TRADING_CALENDAR_TYPE.CN_STOCK]
    assert list(calendar.date) == DAYS
    assert report.passed, report.differences
    assert report.required_behaviors_covered


# ---- 验收 2：四条行为语义 ----


def test_four_behaviors_pass(scenario: _Scenario) -> None:
    report = scenario.report
    summary = report.behavior_summary
    assert set(REQUIRED_BEHAVIORS).issubset(summary)
    for behavior in REQUIRED_BEHAVIORS:
        assert summary[behavior]["passed"], behavior

    limit_up_buy = _check_by_id(report, "s1")
    assert limit_up_buy.expected_fill is False
    assert limit_up_buy.quant_filled is False
    assert limit_up_buy.rqalpha_filled is False

    limit_down_sell = _check_by_id(report, "s3")
    assert limit_down_sell.expected_fill is False
    assert limit_down_sell.quant_filled is False
    assert limit_down_sell.rqalpha_filled is False

    suspended = _check_by_id(report, "s4")
    assert suspended.expected_fill is False
    assert suspended.quant_filled is False
    assert suspended.rqalpha_filled is False

    t1_same_day = _check_by_id(report, "s6")
    assert t1_same_day.expected_fill is False
    assert t1_same_day.quant_filled is False
    assert t1_same_day.rqalpha_filled is False


def test_t1_next_day_sell_fills_in_both_engines(scenario: _Scenario) -> None:
    report = scenario.report
    same_day = _check_by_id(report, "s6")
    next_day = _check_by_id(report, "s7")
    assert same_day.passed and next_day.passed
    assert next_day.expected_fill is True
    assert next_day.quant_filled is True
    assert next_day.rqalpha_filled is True

    expected_sell = ("2024-01-04", "600004.SH", "sell")
    assert expected_sell in _trade_keys(report.quant_trades)
    assert expected_sell in _trade_keys(report.rqalpha_trades)
    for rows in (report.quant_trades, report.rqalpha_trades):
        assert ("2024-01-03", "600004.SH", "sell") not in _trade_keys(rows)


# ---- 验收 3：rqalpha 不配置 benchmark，基准由自研模块计算 ----


def test_benchmark_is_computed_in_house(scenario: _Scenario) -> None:
    report = scenario.report
    assert report.rqalpha_benchmark_configured is False
    assert report.benchmark["configured_in_rqalpha"] is False
    assert report.benchmark["computed_by"] == "quant.backtest.performance"
    assert report.benchmark["information_ratio"] is not None

    daily = report.benchmark["daily_returns"]
    assert list(daily) == [day.isoformat() for day in DAYS]
    assert daily[DAYS[0].isoformat()] == 0.0
    assert daily[DAYS[1].isoformat()] == pytest.approx(0.01)


# ---- 验收 4：报告落盘 ----


def test_report_persists_with_no_differences(scenario: _Scenario, tmp_path) -> None:
    target = scenario.report.save(tmp_path / "parity" / "report.json")
    payload = json.loads(target.read_text(encoding="utf-8"))

    assert payload["passed"] is True
    assert payload["differences"] == []
    assert payload["required_behaviors_covered"] is True
    assert payload["rqalpha_benchmark_configured"] is False
    for behavior in REQUIRED_BEHAVIORS:
        assert payload["behaviors"][behavior]["passed"] is True
    assert len(payload["rqalpha_trades"]) == 3
    assert len(payload["quant_trades"]) == 3


def test_assert_parity_raises_on_mismatch() -> None:
    failing = ParityReport(
        start_date=DAYS[0],
        end_date=DAYS[-1],
        initial_cash=Decimal("1000000"),
        checks=[
            ParityCheck(
                signal_id="bad",
                behavior="limit_up_buy",
                trade_date="2024-01-04",
                symbol="600001.SH",
                side="buy",
                expected_fill=False,
                quant_filled=False,
                rqalpha_filled=True,
            )
        ],
        quant_trades=[],
        rqalpha_trades=[],
        rqalpha_benchmark_configured=False,
    )
    assert failing.passed is False
    assert failing.required_behaviors_covered is False
    assert len(failing.differences) == 1
    with pytest.raises(ParityGateError) as excinfo:
        failing.assert_parity()
    assert excinfo.value.report is failing


def test_assert_parity_requires_all_four_behaviors() -> None:
    checks = [
        ParityCheck(
            signal_id=f"ok-{behavior}",
            behavior=behavior,
            trade_date="2024-01-04",
            symbol="600001.SH",
            side="buy",
            expected_fill=False,
            quant_filled=False,
            rqalpha_filled=False,
        )
        for behavior in REQUIRED_BEHAVIORS[:3]
    ]
    partial = ParityReport(
        start_date=DAYS[0],
        end_date=DAYS[-1],
        initial_cash=Decimal("1000000"),
        checks=checks,
        quant_trades=[],
        rqalpha_trades=[],
        rqalpha_benchmark_configured=False,
    )
    assert partial.passed is True
    assert partial.required_behaviors_covered is False
    with pytest.raises(ParityGateError):
        partial.assert_parity()


# ---- 数据源协议 ----


def test_data_source_protocol() -> None:
    bars = _make_scenario_bars()
    source = LocalBarDataSource(bars)

    instruments = list(source.get_instruments(id_or_syms=["600001.XSHG"]))
    assert len(instruments) == 1
    instrument = instruments[0]
    assert instrument.order_book_id == "600001.XSHG"
    assert instrument.type.name == "CS"
    assert instrument.round_lot == 100
    assert instrument.market_tplus == 1

    bar = source.get_bar(instrument, datetime(2024, 1, 4, 15, 0), "1d")
    assert bar is not None
    assert int(bar["datetime"]) == 20240104000000
    assert float(bar["close"]) == 11.0
    assert float(bar["limit_up"]) == 11.0
    assert float(bar["limit_down"]) == 9.0

    closes = source.history_bars(
        instrument,
        2,
        "1d",
        "close",
        datetime(2024, 1, 4, 15, 0),
        skip_suspended=False,
    )
    assert list(closes) == [10.0, 11.0]

    suspended_instrument = next(iter(source.get_instruments(id_or_syms=["600003.XSHG"])))
    filtered = source.history_bars(
        suspended_instrument,
        2,
        "1d",
        "close",
        datetime(2024, 1, 4, 15, 0),
        skip_suspended=True,
    )
    assert list(filtered) == [10.0, 10.0]
    assert source.history_bars(
        suspended_instrument,
        1,
        "1d",
        "datetime",
        datetime(2024, 1, 4, 15, 0),
        skip_suspended=True,
    ).tolist() == [20240104000000]

    assert source.is_suspended("600003.XSHG", [20240103, 20240104]) == [True, False]
    assert source.is_suspended("600003.SH", [20240103]) == [True]
    assert source.is_st_stock("600003.XSHG", [20240103]) == [False]
    assert source.available_data_range("1d") == (DAYS[0], DAYS[-1])


# ---- 符号与涨跌停比例 ----


def test_symbol_conversion_roundtrip() -> None:
    assert to_rqalpha_symbol("600000.SH") == "600000.XSHG"
    assert to_rqalpha_symbol("000001.SZ") == "000001.XSHE"
    assert to_rqalpha_symbol("830799.BJ") == "830799.BJSE"
    for symbol in ("600000.SH", "000001.SZ", "830799.BJ"):
        assert from_rqalpha_symbol(to_rqalpha_symbol(symbol)) == symbol
    with pytest.raises(ValueError):
        to_rqalpha_symbol("600000.HK")
    with pytest.raises(ValueError):
        from_rqalpha_symbol("600000.XHKG")


def test_limit_prices_follow_board_ratio() -> None:
    assert _limit_prices("600000.SH", Decimal("10")) == (Decimal("11.00"), Decimal("9.00"))
    assert _limit_prices("300001.SZ", Decimal("10")) == (Decimal("12.00"), Decimal("8.00"))
    assert _limit_prices("688001.SH", Decimal("10")) == (Decimal("12.00"), Decimal("8.00"))
    assert _limit_prices("830799.BJ", Decimal("10")) == (Decimal("13.00"), Decimal("7.00"))
    limit_up, limit_down = _limit_prices("600001.SH", Decimal("9.87"))
    assert limit_up == Decimal("10.86")
    assert limit_down == Decimal("8.88")
    assert np.isclose(float(limit_up), 10.86)


# ---- 公司行为：分红/送转喂给 rqalpha ----


def _corporate_events() -> list[CorporateEvent]:
    return [
        CorporateEvent(
            symbol="600004.SH",
            ex_date=date(2024, 1, 4),
            event_type="cash_div",
            cash_per_share=Decimal("0.30"),
            announce_date=date(2024, 1, 2),
        ),
        CorporateEvent(
            symbol="600004.SH",
            ex_date=date(2024, 1, 5),
            event_type="transfer",
            share_ratio=Decimal("0.4"),
        ),
        CorporateEvent(
            symbol="600004.SH",
            ex_date=date(2024, 1, 8),
            event_type="allotment",
            alloc_price=Decimal("5.0"),
            alloc_ratio=Decimal("0.2"),
        ),
        CorporateEvent(
            symbol="600001.SH",
            ex_date=date(2024, 1, 3),
            event_type="cash_div",
            cash_per_share=Decimal("0.10"),
        ),
    ]


def test_local_bar_source_serves_dividend_arrays() -> None:
    source = LocalBarDataSource(_make_scenario_bars(), _corporate_events())
    instrument = list(source.get_instruments(id_or_syms=["600004.XSHG"]))[0]

    dividends = source.get_dividend(instrument)
    assert dividends is not None
    assert len(dividends) == 1
    row = dividends[0]
    assert row["ex_dividend_date"] == 20240104
    assert row["book_closure_date"] == 20240103
    assert row["announcement_date"] == 20240102
    assert row["payable_date"] == 20240107
    assert float(row["dividend_cash_before_tax"]) == pytest.approx(0.30)
    assert float(row["round_lot"]) == 1.0


def test_local_bar_source_serves_split_arrays_and_counts_allotment() -> None:
    source = LocalBarDataSource(_make_scenario_bars(), _corporate_events())
    instrument = list(source.get_instruments(id_or_syms=["600004.XSHG"]))[0]

    splits = source.get_split(instrument)
    assert splits is not None
    assert len(splits) == 1
    assert int(splits[0]["ex_date"]) == 20240105000000
    assert float(splits[0]["split_factor"]) == pytest.approx(1.4)
    # 配股无 rqalpha 对应字段：跳过并计数，不静默丢弃
    assert source.skipped_allotments == 1


def test_local_bar_source_without_events_returns_none() -> None:
    source = LocalBarDataSource(_make_scenario_bars())
    instrument = list(source.get_instruments(id_or_syms=["600001.XSHG"]))[0]
    assert source.get_dividend(instrument) is None
    assert source.get_split(instrument) is None


def test_local_bar_source_rejects_adjusted_price_basis() -> None:
    """复权价 + 事件会双重调整，必须在构造期拒绝。"""
    with pytest.raises(ValueError, match="不复权价"):
        LocalBarDataSource(_make_scenario_bars(), price_basis="qfq")


def test_parity_runs_with_corporate_events() -> None:
    """端到端：rqalpha 真的消费我们的分红/送转数组而不报错。"""
    report = run_parity(
        _make_scenario_bars(),
        [
            ParitySignal(
                "c1", date(2024, 1, 2), "600004.SH", OrderSide.BUY, 100, "baseline_buy", True
            ),
            ParitySignal(
                "c2", date(2024, 1, 8), "600004.SH", OrderSide.SELL, 100, "t1_next_day", True
            ),
        ],
        events=_corporate_events(),
    )
    assert len(report.rqalpha_trades) == 2
    assert len(report.quant_trades) == 2
