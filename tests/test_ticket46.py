"""票 46 测试：日内策略基类/样例、盘中确认状态机、审计事件与 live 禁用。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.data.minute_store import MINUTE_COLUMNS
from quant.intraday.confirm import (
    Candidate,
    ConfirmExecutor,
    ConfirmMode,
    ConfirmParams,
    ConfirmSession,
    Decision,
    InMemoryConfirmStore,
    LiveSourceUnavailable,
    StaticRealtimeSource,
    SymbolReference,
    UnavailableRealtimeSource,
    build_realtime_source,
    check_intraday_hold,
    check_money_rate,
    check_open_gap,
    check_vwap,
    evaluate_checks,
)
from quant.intraday.strategy import (
    AuctionConfirmStrategy,
    FiveMinuteStrategy,
    IntradayAction,
    IntradayContext,
    IntradayFrequency,
    OpeningRangeBreakoutStrategy,
    StopLossTakeProfitStrategy,
    VwapPullbackStrategy,
    frame_to_snapshots,
    resample_bars,
    trading_minutes_elapsed,
)

SIGNAL_DATE = date(2026, 10, 29)
TRADE_DATE = date(2026, 10, 30)
SYMBOL = "600000.SH"
CONDITIONS = {
    "open_gap_range": [-0.02, 0.02],
    "money_rate_min": 0.5,
    "intraday_confirm": True,
}
REFERENCE = {SYMBOL: SymbolReference(prev_close=10.0, prev_amount=100_000_000.0)}


def make_candidate(
    conditions: dict | None = None,
    *,
    symbol: str = SYMBOL,
    strategy_id: int = 21,
) -> Candidate:
    return Candidate(
        signal_date=SIGNAL_DATE,
        strategy_id=strategy_id,
        symbol=symbol,
        conditions=dict(conditions or CONDITIONS),
        stats={"sample_n": 25},
        candidate_reason=["rps20"],
    )


def make_bars(
    prices: list[float],
    *,
    symbol: str = SYMBOL,
    day: date = TRADE_DATE,
    start: time = time(9, 31),
    volume: float = 1_000_000.0,
    open_price: float | None = None,
) -> pd.DataFrame:
    if not prices:
        return pd.DataFrame(columns=MINUTE_COLUMNS)
    rows = []
    previous = open_price if open_price is not None else prices[0]
    first_dt = datetime.combine(day, start)
    for index, price in enumerate(prices):
        moment = first_dt + timedelta(minutes=index)
        high = max(previous, price) + 0.005
        low = min(previous, price) - 0.005
        rows.append(
            {
                "datetime": moment,
                "symbol": symbol,
                "open": previous,
                "high": high,
                "low": low,
                "close": price,
                "volume": volume,
                "amount": price * volume,
            }
        )
        previous = price
    return pd.DataFrame(rows, columns=MINUTE_COLUMNS)


def run_confirm(
    bars: pd.DataFrame,
    *,
    conditions: dict | None = None,
    references: dict | None = None,
    params: ConfirmParams | None = None,
    store: InMemoryConfirmStore | None = None,
) -> tuple:
    store = store or InMemoryConfirmStore([make_candidate(conditions)])
    executor = ConfirmExecutor(store, params or ConfirmParams())
    run = executor.replay(
        signal_date=SIGNAL_DATE,
        trade_date=TRADE_DATE,
        bars=bars,
        references=REFERENCE if references is None else references,
    )
    return run, store


# ---- 分钟频率与时间 ----


def test_trading_minutes_elapsed_excludes_lunch():
    assert trading_minutes_elapsed(datetime(2026, 10, 30, 9, 31)) == 1
    assert trading_minutes_elapsed(datetime(2026, 10, 30, 11, 30)) == 120
    assert trading_minutes_elapsed(datetime(2026, 10, 30, 12, 0)) == 120
    assert trading_minutes_elapsed(datetime(2026, 10, 30, 13, 5)) == 125
    assert trading_minutes_elapsed(datetime(2026, 10, 30, 15, 0)) == 240


def test_resample_one_minute_to_five_minute():
    bars = make_bars([10.0, 10.1, 10.2, 10.15, 10.3])
    aggregated = resample_bars(bars, IntradayFrequency.M5)
    assert len(aggregated) == 1
    row = aggregated.iloc[0]
    assert row["datetime"] == pd.Timestamp("2026-10-30 09:35:00")
    assert row["open"] == 10.0
    assert row["high"] == pytest.approx(10.305)
    assert row["low"] == pytest.approx(9.995)
    assert row["close"] == 10.3
    assert row["volume"] == 5_000_000.0
    expected_amount = sum(price * 1_000_000 for price in [10.0, 10.1, 10.2, 10.15, 10.3])
    assert row["amount"] == pytest.approx(expected_amount)


# ---- 样例策略 ----


def test_auction_strategy_confirm_and_abandon():
    confirm_bars = make_bars([10.02])
    signals = AuctionConfirmStrategy(gap_range=(-0.02, 0.02)).run(
        confirm_bars, prev_close=10.0, prev_amount=100_000_000.0
    )
    assert len(signals) == 1
    assert signals[0].action == IntradayAction.CONFIRM
    assert signals[0].rule == "auction"

    gap_out = make_bars([10.3], open_price=10.3)
    signals = AuctionConfirmStrategy(gap_range=(-0.02, 0.02)).run(
        gap_out, prev_close=10.0, prev_amount=100_000_000.0
    )
    assert signals[0].action == IntradayAction.ABANDON
    assert signals[0].rule == "open_gap"


def test_opening_range_breakout():
    breakout = make_bars([10.0] * 5 + [10.05, 10.1, 10.15, 10.2, 10.25])
    strategy = OpeningRangeBreakoutStrategy(range_minutes=5)
    assert isinstance(strategy, FiveMinuteStrategy)
    signals = strategy.run(breakout, prev_close=10.0, prev_amount=100_000_000.0)
    assert signals[-1].action == IntradayAction.CONFIRM
    assert signals[-1].rule == "range_breakout"

    breakdown = make_bars([10.0] * 5 + [9.95, 9.9, 9.85, 9.8, 9.75])
    signals = OpeningRangeBreakoutStrategy(range_minutes=5).run(
        breakdown, prev_close=10.0, prev_amount=100_000_000.0
    )
    assert signals[-1].action == IntradayAction.ABANDON
    assert signals[-1].rule == "range_breakdown"


def test_vwap_pullback_strategy():
    reclaim = make_bars([10.0, 10.0, 10.02])
    signals = VwapPullbackStrategy(min_bars=1, tolerance=0.0).run(
        reclaim, prev_close=10.0, prev_amount=100_000_000.0
    )
    assert signals[0].action == IntradayAction.CONFIRM
    assert signals[0].rule == "vwap_reclaim"

    breakdown = make_bars([10.0, 9.8])
    signals = VwapPullbackStrategy(min_bars=1, tolerance=0.0).run(
        breakdown, prev_close=10.0, prev_amount=100_000_000.0
    )
    assert signals[0].action == IntradayAction.ABANDON
    assert signals[0].rule == "vwap_break"


def test_stop_loss_take_profit_strategy():
    stop = StopLossTakeProfitStrategy(entry_price=10.0, stop_loss=0.03, take_profit=0.06)
    signals = stop.run(make_bars([10.0, 9.6]))
    assert signals[0].action == IntradayAction.EXIT
    assert signals[0].rule == "stop_loss"

    take = StopLossTakeProfitStrategy(entry_price=10.0, stop_loss=0.03, take_profit=0.06)
    signals = take.run(make_bars([10.0, 10.7]))
    assert signals[0].action == IntradayAction.EXIT
    assert signals[0].rule == "take_profit"


# ---- 规则函数 ----


def test_rule_functions_expose_observed_threshold():
    context = IntradayContext(SYMBOL, prev_close=10.0, prev_amount=100_000_000.0)
    context.update(frame_to_snapshots(make_bars([10.02]))[0])
    gap = check_open_gap(context, CONDITIONS)
    assert gap["passed"] is True
    assert gap["observed"] == pytest.approx(0.002)
    assert gap["threshold"] == [-0.02, 0.02]
    hold = check_intraday_hold(context, CONDITIONS)
    assert hold["passed"] is True
    vwap = check_vwap(context, ConfirmParams())
    assert vwap["passed"] is True
    money = check_money_rate(context, CONDITIONS)
    assert money["passed"] is True and money["observed"] is not None
    checks = evaluate_checks(context, CONDITIONS, ConfirmParams())
    assert set(checks) == {"open_gap", "money_rate", "intraday_hold", "vwap_hold"}


# ---- 确认状态机 ----


def test_950_break_below_vwap_abandons():
    bars = make_bars([10.05] * 19 + [10.01])
    params = ConfirmParams(decision_deadline=time(9, 50))
    run, store = run_confirm(bars, params=params)
    assert run.abandoned == 1
    event = run.events[0]
    assert event.decision == Decision.ABANDONED
    assert event.rule == "vwap_break"
    assert event.observed_at.time() == time(9, 50)
    assert event.to_dict()["snapshot"]["metric_scope"] == "intraday"
    assert event.to_dict()["snapshot"]["price"] == pytest.approx(10.01)
    assert set(event.checks) == {"open_gap", "money_rate", "intraday_hold", "vwap_hold"}
    assert store.events[event.key] is event


def test_all_conditions_met_confirms_at_deadline():
    prices = [10.02 + index * 0.006 for index in range(20)]
    params = ConfirmParams(decision_deadline=time(9, 50))
    run, _ = run_confirm(make_bars(prices), params=params)
    assert run.confirmed == 1
    event = run.events[0]
    assert event.decision == Decision.CONFIRMED
    assert event.rule == "conditions_met"
    assert event.observed_at.time() == time(9, 50)
    assert event.snapshot["metric_scope"] == "intraday"
    assert "realized" not in event.snapshot and "next_close" not in event.snapshot


def test_open_gap_out_of_range_abandons_immediately():
    bars = make_bars([10.3, 10.0, 10.0], open_price=10.3)
    run, _ = run_confirm(bars)
    assert run.events[0].rule == "open_gap"
    assert run.events[0].observed_at.time() == time(9, 31)


def test_break_prev_close_abandons():
    bars = make_bars([9.99] * 20)
    params = ConfirmParams(decision_deadline=time(9, 50))
    run, _ = run_confirm(bars, params=params)
    assert run.events[0].rule == "intraday_hold"
    assert run.events[0].observed_at.time() == time(9, 50)


def test_money_rate_below_threshold_abandons_at_deadline():
    conditions = {**CONDITIONS, "money_rate_min": 0.5}
    references = {SYMBOL: SymbolReference(prev_close=10.0, prev_amount=1_000_000_000_000.0)}
    params = ConfirmParams(decision_deadline=time(9, 50))
    bars = make_bars([10.05] * 20)
    run, _ = run_confirm(bars, conditions=conditions, references=references, params=params)
    assert run.events[0].rule == "money_rate"
    assert run.events[0].observed_at.time() == time(9, 50)


def test_missing_data_and_incomplete_session():
    run, _ = run_confirm(make_bars([]))
    assert run.events[0].rule == "missing_data"

    run, _ = run_confirm(make_bars([10.05]))
    assert run.events[0].rule == "incomplete_session"


def test_missing_reference_abandons():
    run, _ = run_confirm(make_bars([10.05]), references={})
    assert run.events[0].rule == "missing_reference"


def test_foreign_date_bars_are_ignored():
    other = make_bars([10.05] * 20, day=date(2026, 10, 29))
    run, _ = run_confirm(other)
    assert run.events[0].rule == "missing_data"

    session = ConfirmSession(
        [make_candidate()], REFERENCE, trade_date=TRADE_DATE, params=ConfirmParams()
    )
    assert session.feed(frame_to_snapshots(other)[0]) == []
    assert session.finalize()[0].rule == "missing_data"


def test_observation_window_filters_snapshots():
    early = make_bars([10.05], start=time(9, 20))
    run, _ = run_confirm(early)
    assert run.events[0].rule == "missing_data"


def test_replay_is_idempotent_and_auditable():
    bars = make_bars([10.02 + index * 0.006 for index in range(20)])
    params = ConfirmParams(decision_deadline=time(9, 50))
    store = InMemoryConfirmStore([make_candidate()])
    run, _ = run_confirm(bars, params=params, store=store)
    first = run.events[0].to_dict()
    assert first["mode"] == "replay"
    assert first["signal_date"] == SIGNAL_DATE.isoformat()
    assert first["trade_date"] == TRADE_DATE.isoformat()
    assert "checks" in first and "snapshot" in first and "reason" in first
    run_again, _ = run_confirm(bars, params=params, store=store)
    assert len(store.events) == 1
    assert run_again.events[0].key == run.events[0].key


def test_replay_ignores_realized_and_daily_outcome():
    candidate = make_candidate()
    store = InMemoryConfirmStore([candidate])
    run, _ = run_confirm(make_bars([10.02 + i * 0.006 for i in range(20)]), store=store)
    payload = run.to_dict()
    assert payload["daily_metrics_used"] is False
    assert payload["metric_scope"] == "intraday"
    serialized = str(payload)
    assert "realized" not in serialized
    assert "next_close" not in serialized


def test_replay_filters_other_dates_and_strategy():
    other = make_candidate(strategy_id=99)
    store = InMemoryConfirmStore([make_candidate(), other])
    run, _ = run_confirm(make_bars([10.05]), store=store)
    assert run.candidates == 2


# ---- live 模式 ----


def test_live_mode_disabled_without_source():
    store = InMemoryConfirmStore([make_candidate()])
    executor = ConfirmExecutor(store)
    with pytest.raises(LiveSourceUnavailable):
        executor.run_live(
            signal_date=SIGNAL_DATE,
            trade_date=TRADE_DATE,
            references=REFERENCE,
            source=None,
        )
    disabled = UnavailableRealtimeSource("未配置行情源")
    with pytest.raises(LiveSourceUnavailable):
        executor.run_live(
            signal_date=SIGNAL_DATE,
            trade_date=TRADE_DATE,
            references=REFERENCE,
            source=disabled,
        )
    assert store.events == {}


def test_build_realtime_source_is_disabled_without_config():
    source = build_realtime_source(SimpleNamespace())
    assert source.available() is False
    with pytest.raises(LiveSourceUnavailable):
        list(source.snapshots())

    configured = build_realtime_source(SimpleNamespace(intraday_realtime_url="ws://feed"))
    assert configured.available() is False
    with pytest.raises(LiveSourceUnavailable):
        list(configured.snapshots())


def test_live_mode_with_injected_source():
    bars = make_bars([10.02 + index * 0.006 for index in range(20)])
    source = StaticRealtimeSource(frame_to_snapshots(bars))
    store = InMemoryConfirmStore([make_candidate()])
    executor = ConfirmExecutor(store, ConfirmParams(decision_deadline=time(9, 50)))
    run = executor.run_live(
        signal_date=SIGNAL_DATE,
        trade_date=TRADE_DATE,
        references=REFERENCE,
        source=source,
    )
    assert run.mode == ConfirmMode.LIVE
    assert run.confirmed == 1
    event = run.events[0]
    assert event.mode == ConfirmMode.LIVE
    assert event.snapshot["source"] == "live"
    assert store.events[event.key] is event


def test_confirm_params_validation():
    with pytest.raises(ValueError):
        ConfirmParams(observation_start=time(10, 0), decision_deadline=time(9, 30))
    with pytest.raises(ValueError):
        ConfirmParams(vwap_tolerance=-0.1)
    with pytest.raises(ValueError):
        ConfirmParams(min_bars=0)


def _noisy_first_bar_vwap_frame() -> pd.DataFrame:
    """第一根 bar 的成交额抬高 VWAP，制造「开盘一分钟就跌破均价」的噪声。"""
    rows = []
    plan = [(10.00, 10_200_000.0)] + [(10.30, 10_300_000.0)] * 5
    start = datetime.combine(TRADE_DATE, time(9, 31))
    for index, (price, amount) in enumerate(plan):
        rows.append(
            {
                "datetime": start + timedelta(minutes=index),
                "symbol": SYMBOL,
                "open": price,
                "high": price + 0.01,
                "low": price - 0.01,
                "close": price,
                "volume": 1_000_000.0,
                "amount": amount,
            }
        )
    return pd.DataFrame(rows, columns=MINUTE_COLUMNS)


def test_min_bars_default_kills_candidate_on_first_bar_noise():
    """默认 min_bars=1：第一根 bar 的均价抖动即判死——盘中确认的真实失败模式。"""
    run, _ = run_confirm(_noisy_first_bar_vwap_frame())
    assert [(event.rule, event.observed_at.strftime("%H:%M")) for event in run.events] == [
        ("vwap_break", "09:31")
    ]


def test_min_bars_gates_first_bar_noise():
    """min_bars 抬高后同一份数据不再在 09:31 定生死，能活到数据末端。"""
    run, _ = run_confirm(_noisy_first_bar_vwap_frame(), params=ConfirmParams(min_bars=5))
    assert [event.rule for event in run.events] == ["incomplete_session"]
