from __future__ import annotations

import json
import random
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from quant.data.adjust import CorporateEvent
from quant.kline_training import (
    INITIAL_CASH,
    TOTAL_BARS,
    TrainingConflict,
    TrainingError,
    TrainingSession,
    calculate_fee,
    create_minute_snapshot,
    create_snapshot,
    max_affordable_quantity,
)


def _daily(rows: int = 1600, *, price: float = 10.0) -> pd.DataFrame:
    close = price + np.arange(rows) * 0.01
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2020-01-01", periods=rows).date,
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close + 0.05,
            "volume": 10000,
            "amount": close * 1000000,
            "tradestatus": 1,
        }
    )


def _session(*, price: float = 10.0, total_bars: int = TOTAL_BARS) -> TrainingSession:
    snapshot = create_snapshot(
        _daily(price=price),
        "600000.SH",
        "测试银行",
        total_bars=total_bars,
        rng=random.Random(7),
    )
    return TrainingSession.create(snapshot)


def test_snapshot_has_warmup_indicators_and_excludes_corporate_events() -> None:
    raw = _daily()
    events = [
        CorporateEvent(symbol="600000.SH", ex_date=day, event_type="cash_div")
        for day in raw["date"].iloc[60:]
    ]
    with pytest.raises(TrainingError, match="没有满足"):
        create_snapshot(raw, "600000.SH", "测试银行", events=events, rng=random.Random(1))

    # 公司行为只落在最早候选窗外时仍可生成样本，三周期首根 MA60 均已暖机。
    event = CorporateEvent(symbol="600000.SH", ex_date=date(1999, 1, 1), event_type="cash_div")
    snapshot = create_snapshot(raw, "600000.SH", "测试银行", events=[event], rng=random.Random(1))
    assert len(snapshot["bars"]) == TOTAL_BARS
    assert snapshot["bars"][0]["ma"]["60"] is not None
    session = TrainingSession.create(snapshot)
    assert session.to_response("week")["bars"][-1]["ma"]["60"] is not None
    assert session.to_response("month")["bars"][-1]["ma"]["60"] is not None


def test_new_session_starts_on_first_training_day_with_sixty_history_bars() -> None:
    session = _session()
    payload = session.to_response()
    assert payload["visible_count"] == 1
    assert payload["current_index"] == 0
    assert payload["initial_visible_bars"] == 1
    assert len(payload["bars"]) == 61
    assert [bar["training_index"] for bar in payload["bars"][:60]] == [None] * 60
    assert payload["bars"][-1]["training_index"] == 0
    assert payload["equity_curve"][0]["seq"] == 1
    assert payload["account"]["training_return_pct"] == 0
    assert payload["identity"] is None
    assert payload["result"] is None
    assert "date" not in payload["bars"][0]
    encoded = json.dumps(payload, ensure_ascii=False)
    assert "600000.SH" not in encoded
    assert "测试银行" not in encoded
    assert "2020-" not in encoded


@pytest.mark.parametrize("period", ["day", "week", "month"])
def test_all_periods_page_before_initial_history_without_changing_progress(period: str) -> None:
    session = _session()
    payload = session.to_response(period)  # type: ignore[arg-type]
    assert len(payload["bars"]) == 61
    assert payload["visible_count"] == 1
    first_cursor = payload["bars"][0]["cursor"]
    page = session.bar_page(first_cursor, "before", 7, period=period)  # type: ignore[arg-type]
    assert len(page["bars"]) == min(7, first_cursor)
    if page["bars"]:
        assert page["bars"][-1]["cursor"] == first_cursor - 1
    assert all("date" not in bar for bar in page["bars"])
    assert payload["bars"][-1]["training_day_start"] == 0


def test_invalid_total_bars_is_rejected() -> None:
    with pytest.raises(TrainingError, match="60、90 或 150"):
        create_snapshot(_daily(), "600000.SH", "测试银行", total_bars=30, rng=random.Random(7))


def test_snapshot_window_can_be_limited_to_cached_minute_range() -> None:
    raw = _daily()
    baseline = create_snapshot(raw, "600000.SH", "测试银行", rng=random.Random(7))
    warmup = max(0, baseline["training_start"] - 60)
    coverage = (
        date.fromisoformat(baseline["all_bars"][warmup]["date"]),
        date.fromisoformat(baseline["bars"][-1]["date"]),
    )

    snapshot = create_snapshot(
        raw, "600000.SH", "测试银行", rng=random.Random(1), minute_coverage=coverage
    )
    assert snapshot["training_start"] == baseline["training_start"]
    first = date.fromisoformat(snapshot["all_bars"][warmup]["date"])
    last = date.fromisoformat(snapshot["bars"][-1]["date"])
    assert (first, last) == coverage

    with pytest.raises(TrainingError, match="没有满足"):
        create_snapshot(
            raw,
            "600000.SH",
            "测试银行",
            rng=random.Random(1),
            minute_coverage=(coverage[0], coverage[0]),
        )


def test_snapshot_skips_windows_unaffordable_with_given_cash() -> None:
    raw = _daily(price=100.0)
    snapshot = create_snapshot(
        raw,
        "600000.SH",
        "测试银行",
        rng=random.Random(7),
        affordable_cash=Decimal("13000"),
    )
    first_close = Decimal(str(snapshot["bars"][0]["close"]))
    assert max_affordable_quantity("600000.SH", Decimal("13000"), first_close) >= 100

    # 资金买不起一手时宁可跳过该窗口，也不推荐开局无法交易的股票。
    with pytest.raises(TrainingError, match="历史窗口"):
        create_snapshot(
            raw,
            "600000.SH",
            "测试银行",
            rng=random.Random(7),
            affordable_cash=Decimal("10000"),
        )


def test_account_return_reflects_current_total_equity() -> None:
    session = _session()
    assert Decimal("10000") == INITIAL_CASH
    assert session.account()["initial_cash"] == 10000
    assert session.account()["position_pct"] == 0
    session.cash = INITIAL_CASH + Decimal("100")
    assert session.account()["training_return_pct"] == pytest.approx(1)
    session.cash = INITIAL_CASH - Decimal("50")
    assert session.account()["training_return_pct"] == pytest.approx(-0.5)


def test_hold_buy_sell_use_current_close_then_advance_one_bar() -> None:
    session = _session()
    start = session.current_index
    hold = session.apply_action("hold", 0)
    assert hold["price"] is None
    assert session.current_index == start + 1
    assert session.revision == 1

    expected_close = session.bars[session.current_index]["close"]
    bought = session.apply_action("buy", 1)
    assert bought["price"] == pytest.approx(expected_close)
    assert bought["execution_index"] == start + 1
    assert bought["revealed_index"] == start + 2
    assert bought["price_source"] == "close"
    assert bought["quantity"] % 100 == 0
    assert bought["quantity"] > 0
    assert session.cash < INITIAL_CASH
    assert session.current_index == start + 2

    expected_sell_close = session.bars[session.current_index]["close"]
    sold = session.apply_action("sell", 2)
    assert sold["price"] == pytest.approx(expected_sell_close)
    assert sold["execution_index"] == start + 2
    assert sold["revealed_index"] == start + 3
    assert session.quantity == 0
    assert session.open_round_trip is None
    assert len(session.closed_round_trips) == 1
    assert session.current_index == start + 3


@pytest.mark.parametrize(("position", "denominator"), [("half", 2), ("third", 3), ("quarter", 4)])
def test_fractional_buy_uses_selected_cash_budget(position: str, denominator: int) -> None:
    session = _session()
    price = session.bars[0]["close"]
    expected = max_affordable_quantity(
        session.symbol, INITIAL_CASH / denominator, Decimal(str(price))
    )
    bought = session.apply_action("buy", 0, position=position)  # type: ignore[arg-type]
    assert bought["quantity"] == expected
    assert (
        0
        < bought["quantity"]
        < max_affordable_quantity(session.symbol, INITIAL_CASH, Decimal(str(price)))
    )


def test_repeated_buy_aggregates_position_cost_and_allows_rebuy_after_partial_sell() -> None:
    session = _session()
    first = session.apply_action("buy", 0, position="half")
    first_trip = session.open_round_trip
    assert first_trip is not None
    first_cost = first_trip["total_cost"]
    first_fees = first_trip["buy_fees"]
    cash_before_second = session.cash

    second = session.apply_action("buy", 1, position="half")
    assert second["quantity"] == max_affordable_quantity(
        session.symbol,
        cash_before_second / 2,
        Decimal(str(second["price"])),
    )
    total_quantity = first["quantity"] + second["quantity"]
    second_cost = cash_before_second - session.cash
    trip = session.open_round_trip
    assert trip is not None
    assert session.quantity == total_quantity
    assert trip["buy_index"] == first["execution_index"]
    assert trip["total_cost"] == pytest.approx(first_cost + float(second_cost))
    assert trip["buy_price"] == pytest.approx(
        (first["price"] * first["quantity"] + second["price"] * second["quantity"]) / total_quantity
    )
    assert trip["buy_fees"]["total"] == pytest.approx(first_fees["total"] + second["fees"]["total"])
    account = session.account()
    assert account["position_pct"] == pytest.approx(
        account["market_value"] / account["total_equity"] * 100
    )

    session.apply_action("sell", 2, position="half")
    remaining = session.quantity
    third = session.apply_action("buy", 3, position="half")
    assert third["quantity"] > 0
    assert session.quantity == remaining + third["quantity"]


def test_high_price_full_buy_half_sell_then_half_buy_falls_back_to_one_lot() -> None:
    """高价股全仓买入后，半仓预算不足一手时应回退用全部现金买一手。"""
    session = _session(price=30.0)
    first = session.apply_action("buy", 0, position="full")
    assert first["quantity"] > 0
    session.apply_action("sell", 1, position="half")
    cash_after_sell = session.cash
    # 半仓预算买不到一手，但总现金够买一手
    half_cash = cash_after_sell / 2
    price = Decimal(str(first["price"]))
    assert max_affordable_quantity(session.symbol, half_cash, price) < 100
    third = session.apply_action("buy", 2, position="half")
    assert third["quantity"] >= 100
    assert third["quantity"] == max_affordable_quantity(
        session.symbol, cash_after_sell, Decimal(str(third["price"]))
    )


def test_partial_sell_of_single_lot_sells_one_lot() -> None:
    """持仓仅 1 手时半仓卖出应保底卖 1 手，而不是报数量不足。"""
    session = _session(price=60.0)
    session.apply_action("buy", 0, position="full")
    assert session.quantity == 100
    sold = session.apply_action("sell", 1, position="half")
    assert sold["quantity"] == 100
    assert session.quantity == 0


@pytest.mark.parametrize(("position", "denominator"), [("half", 2), ("third", 3), ("quarter", 4)])
def test_partial_sell_preserves_remaining_cost_and_round_trip_pnl(
    position: str, denominator: int
) -> None:
    session = _session()
    bought = session.apply_action("buy", 0)
    original_quantity = bought["quantity"]
    original_cost = session.open_round_trip["total_cost"]  # type: ignore[index]

    sold = session.apply_action("sell", 1, position=position)  # type: ignore[arg-type]
    expected_sold = original_quantity // denominator // 100 * 100
    remaining = original_quantity - expected_sold
    assert sold["quantity"] == expected_sold
    assert session.quantity == remaining
    assert session.closed_round_trips[0]["quantity"] == expected_sold
    assert session.closed_round_trips[0]["total_cost"] == pytest.approx(
        original_cost * expected_sold / original_quantity
    )
    assert session.open_round_trip["total_cost"] == pytest.approx(  # type: ignore[index]
        original_cost * remaining / original_quantity
    )

    session.apply_action("sell", 2)
    assert session.quantity == 0
    assert session.open_round_trip is None
    assert sum(item["total_cost"] for item in session.closed_round_trips) == pytest.approx(
        original_cost
    )
    assert sum(item["pnl"] for item in session.closed_round_trips) == pytest.approx(
        float(session.cash - INITIAL_CASH)
    )


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [("hold", "sell", "空仓"), ("buy", "buy", "资金不足")],
)
def test_illegal_actions_do_not_advance(first: str, second: str, message: str) -> None:
    session = _session()
    session.apply_action(first, 0)  # type: ignore[arg-type]
    before = session.to_response()
    with pytest.raises(TrainingConflict, match=message):
        session.apply_action(second, 1)  # type: ignore[arg-type]
    assert session.to_response() == before


def test_stale_revision_and_finished_session_are_rejected_without_mutation() -> None:
    session = _session()
    with pytest.raises(TrainingConflict, match="刷新"):
        session.apply_action("hold", 1)
    assert session.revision == 0
    session.finish(0)
    before = session.to_response()
    with pytest.raises(TrainingConflict, match="已结束"):
        session.apply_action("hold", 1)
    with pytest.raises(TrainingConflict, match="已结束"):
        session.finish(1)
    assert session.to_response() == before


def test_insufficient_funds_at_current_close_does_not_advance() -> None:
    session = _session(price=20000)
    with pytest.raises(TrainingConflict, match="资金不足"):
        session.apply_action("buy", 0)
    assert session.current_index == 0
    assert session.actions == []
    assert max_affordable_quantity("600000.SH", INITIAL_CASH, Decimal("20000")) == 0


def test_fee_minimum_stamp_transfer_and_max_lot() -> None:
    buy = calculate_fee("600000.SH", "buy", Decimal("10"), 100)
    sell = calculate_fee("600000.SH", "sell", Decimal("10"), 100)
    shenzhen = calculate_fee("000001.SZ", "sell", Decimal("10"), 100)
    assert buy.commission == Decimal("5")
    assert buy.stamp_tax == 0
    assert buy.transfer_fee == Decimal("0.020")
    assert sell.stamp_tax == Decimal("0.500")
    assert shenzhen.transfer_fee == 0
    quantity = max_affordable_quantity("000001.SZ", Decimal("1005"), Decimal("10"))
    assert quantity == 100
    assert max_affordable_quantity("000001.SZ", Decimal("1004.99"), Decimal("10")) == 0


@pytest.mark.parametrize("total_bars", [60, 90, 150])
def test_full_training_window_finishes_naturally_and_reveals_only_visible_dates(
    total_bars: int,
) -> None:
    session = _session(total_bars=total_bars)
    assert session.to_response()["total_bars"] == total_bars
    assert session.config["total_bars"] == total_bars
    for revision in range(total_bars - 1):
        assert session.status == "active"
        session.apply_action("hold", revision)
    assert session.status == "finished"
    assert session.current_index == total_bars - 1
    assert session.revision == total_bars - 1
    assert session.result is not None
    assert session.result["end_reason"] == "natural"
    payload = session.to_response()
    assert len(payload["bars"]) == 60 + total_bars
    assert payload["identity"] == {"symbol": "600000.SH", "name": "测试银行"}
    assert payload["bars"][-1]["date"] == session.bars[-1]["date"]


def test_early_finish_force_sells_at_last_close_without_advancing() -> None:
    session = _session()
    session.apply_action("buy", 0)
    current_index = session.current_index
    expected_price = session.visible_bars[-1]["close"]
    session.finish(1)
    forced = session.actions[-1]
    assert session.current_index == current_index
    assert session.quantity == 0
    assert session.open_round_trip is None
    assert forced["action"] == "sell"
    assert forced["forced"] is True
    assert forced["price_source"] == "close"
    assert forced["decision_index"] == forced["revealed_index"] == current_index
    assert forced["price"] == pytest.approx(expected_price)
    assert forced["fees"]["total"] > 0
    assert session.result is not None
    assert session.result["final_equity"] == pytest.approx(float(session.cash))
    assert session.result["end_reason"] == "early"
    assert session.result["closed_round_trips"] == 1
    assert session.result["win_rate_pct"] in (0.0, 100.0)
    assert session.equity_curve[-1]["equity"] == pytest.approx(float(session.cash))
    assert len(session.to_response()["bars"]) == 62


def test_result_contains_benchmark_excess_drawdown_and_closed_win_rate() -> None:
    session = _session()
    session.apply_action("buy", 0)
    session.apply_action("sell", 1)
    session.finish(2)
    result = session.result
    assert result is not None
    assert result["closed_round_trips"] == 1
    assert result["win_rate_pct"] in (0.0, 100.0)
    entry = Decimal(str(session.bars[1]["open"]))
    benchmark_quantity = max_affordable_quantity(session.symbol, INITIAL_CASH, entry)
    benchmark_fee = calculate_fee(session.symbol, "buy", entry, benchmark_quantity)
    benchmark_equity = (
        INITIAL_CASH
        - entry * benchmark_quantity
        - benchmark_fee.total
        + Decimal(str(session.bars[2]["close"])) * benchmark_quantity
    )
    assert result["buy_hold_return_pct"] == pytest.approx(
        float((benchmark_equity / INITIAL_CASH - 1) * 100)
    )
    assert result["excess_return_pct"] == pytest.approx(
        result["training_return_pct"] - result["buy_hold_return_pct"]
    )
    assert result["max_drawdown_pct"] >= 0
    assert len(result["round_trips"]) == 1


def test_serialization_round_trip_preserves_session_progress() -> None:
    session = _session()
    session.apply_action("buy", 0)
    restored = TrainingSession(
        session_id=session.session_id,
        snapshot=session.snapshot,
        config=session.config,
        status=session.status,
        current_index=session.current_index,
        revision=session.revision,
        cash=str(session.cash),
        quantity=session.quantity,
        open_round_trip=session.open_round_trip,
        closed_round_trips=session.closed_round_trips,
        actions=session.actions,
        equity_curve=session.equity_curve,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )
    assert restored.to_response() == session.to_response()
    original = _daily()
    original.loc[:, "close"] = 999
    assert restored.snapshot["bars"][0]["close"] != 999


@pytest.mark.parametrize("period", ["day", "week", "month"])
def test_period_only_selects_initial_view_of_shared_daily_snapshot(period: str) -> None:
    snapshot = create_snapshot(
        _daily(),
        "600000.SH",
        "测试银行",
        period=period,
        rng=random.Random(7),  # type: ignore[arg-type]
    )
    session = TrainingSession.create(snapshot)
    assert snapshot["version"] == 4
    assert "period" not in snapshot
    assert snapshot["initial_period"] == period
    assert len(snapshot["bars"]) == TOTAL_BARS
    assert len(snapshot["all_bars"]) == 1600
    assert snapshot["bars"][0] == snapshot["all_bars"][snapshot["training_start"]]
    assert session.config["period"] == period
    assert session.to_response()["period"] == period
    assert session.to_response()["period_mode"] == "switchable"
    record = session.apply_action("buy", 0, period)  # type: ignore[arg-type]
    expected_close = session.bars[record["execution_index"]]["close"]
    assert record["execution_index"] == record["decision_index"] == 0
    assert record["price"] == pytest.approx(expected_close)


def _period_id(value: str, period: str) -> object:
    return pd.Timestamp(value).to_period("W-FRI" if period == "week" else "M")


def test_switch_is_read_only_and_week_buy_uses_current_close_with_daily_equity() -> None:
    session = _session()
    before = session.to_response("day")
    weekly = session.to_response("week")
    assert weekly["revision"] == before["revision"] == 0
    assert weekly["current_index"] == before["current_index"] == 0
    assert weekly["account"] == before["account"]
    assert weekly["visible_count"] == 1

    record = session.apply_action("buy", 0, "week")
    current_key = _period_id(session.bars[0]["date"], "week")
    next_week = next(
        index
        for index in range(1, len(session.bars))
        if _period_id(session.bars[index]["date"], "week") != current_key
    )
    next_key = _period_id(session.bars[next_week]["date"], "week")
    expected_revealed = next_week
    while (
        expected_revealed + 1 < len(session.bars)
        and _period_id(session.bars[expected_revealed + 1]["date"], "week") == next_key
    ):
        expected_revealed += 1
    assert record["execution_index"] == record["decision_index"] == 0
    assert record["revealed_index"] == expected_revealed
    assert record["price"] == pytest.approx(session.bars[0]["close"])
    assert session.current_index == expected_revealed
    assert [point["index"] for point in session.equity_curve] == [0] + list(
        range(1, expected_revealed + 1)
    )
    daily = session.to_response("day")
    assert len(daily["bars"]) == expected_revealed + 61
    assert daily["actions"][0]["period"] == "week"


def test_month_hold_and_week_sell_share_one_account() -> None:
    session = _session()
    session.apply_action("buy", 0, "day")
    held = session.apply_action("hold", 1, "month")
    assert held["period"] == "month"
    assert held["execution_index"] == held["decision_index"] == 1
    assert held["revealed_index"] > 1
    assert session.quantity > 0
    cash_before_sell = session.cash
    sold = session.apply_action("sell", 2, "week")
    assert sold["period"] == "week"
    assert sold["execution_index"] > held["decision_index"]
    assert session.quantity == 0
    assert session.cash > cash_before_sell
    assert [item["period"] for item in session.actions] == ["day", "month", "week"]


@pytest.mark.parametrize("period", ["week", "month"])
def test_partial_period_and_indicators_do_not_use_future_daily_prices(period: str) -> None:
    session = _session()
    decision = next(
        index
        for index in range(0, 100)
        if _period_id(session.bars[index]["date"], period)
        == _period_id(session.bars[index + 1]["date"], period)
    )
    session.current_index = decision
    before = session.to_response(period)["bars"][-1]  # type: ignore[arg-type]
    assert before["is_partial"] is True
    for future in (
        session.snapshot["bars"][decision + 1],
        session.snapshot["all_bars"][session.training_start + decision + 1],
    ):
        future.update({"open": 50000, "high": 100000, "low": 20000, "close": 80000})
    after = session.to_response(period)["bars"][-1]  # type: ignore[arg-type]
    assert after == before

    session.apply_action("hold", 0, "day")
    revealed = session.to_response(period)["bars"][-1]  # type: ignore[arg-type]
    assert revealed["high"] == 100000
    assert revealed["close"] == 80000


@pytest.mark.parametrize("period", ["week", "month"])
def test_tail_period_reveals_to_training_end_instead_of_disabling(period: str) -> None:
    session = _session()
    final_key = _period_id(session.bars[-1]["date"], period)
    session.current_index = next(
        index
        for index in range(0, len(session.bars) - 1)
        if _period_id(session.bars[index]["date"], period) == final_key
    )
    # 尾段没有下一个周/月时不再禁用操作，直接揭示到训练结束。
    assert session.next_available()[period] is True
    record = session.apply_action("hold", 0, period)  # type: ignore[arg-type]
    assert record["revealed_index"] == len(session.bars) - 1
    assert session.current_index == len(session.bars) - 1
    assert session.status == "finished"


def test_last_training_day_has_no_tradable_period() -> None:
    session = _session()
    session.current_index = len(session.bars) - 1
    assert not any(session.next_available().values())
    with pytest.raises(TrainingConflict, match="最后一个交易日"):
        session.apply_action("hold", 0, "week")


def test_v3_active_session_keeps_legacy_warmup_progress() -> None:
    current = create_snapshot(_daily(), "600000.SH", "测试银行", rng=random.Random(7))
    legacy = {**current, "version": 3}
    session = TrainingSession.create(legacy)
    payload = session.to_response()
    assert payload["current_index"] == 59
    assert payload["visible_count"] == 60
    assert payload["initial_visible_bars"] == 60
    assert len(payload["bars"]) == 60
    record = session.apply_action("hold", 0)
    assert record["execution_index"] == 59
    assert record["revealed_index"] == 60


def test_v2_active_session_remains_fixed_period() -> None:
    current = create_snapshot(_daily(), "600000.SH", "测试银行", rng=random.Random(7))
    legacy = {**current, "version": 2, "period": "day"}
    legacy.pop("initial_period")
    session = TrainingSession.create(legacy)
    assert session.to_response("week")["period"] == "day"
    assert session.to_response()["period_mode"] == "fixed"
    with pytest.raises(TrainingConflict, match="周期固定"):
        session.apply_action("hold", 0, "week")
    record = session.apply_action("hold", 0)
    assert record["execution_index"] == 59
    assert record["revealed_index"] == 60


def test_natural_finish_force_sells_on_same_final_bar() -> None:
    session = _session()
    for revision in range(TOTAL_BARS - 2):
        session.apply_action("hold", revision)
    session.apply_action("buy", TOTAL_BARS - 2)
    assert session.status == "finished"
    assert session.current_index == TOTAL_BARS - 1
    assert session.quantity == 0
    assert session.actions[-2]["decision_index"] == TOTAL_BARS - 2
    assert session.actions[-1]["decision_index"] == TOTAL_BARS - 1
    assert session.actions[-1]["forced"] is True
    assert session.actions[-1]["price_source"] == "close"
    assert session.result is not None
    assert session.result["closed_round_trips"] == 1


def test_active_context_is_blind_and_finished_context_reveals_all_history() -> None:
    session = _session()
    start = session.training_start
    page = session.bar_page(start, "before", 20)
    assert len(page["bars"]) == 20
    assert page["bars"][0]["cursor"] == start - 20
    assert all(item["training_index"] is None for item in page["bars"])
    assert all("date" not in item for item in page["bars"])
    assert "600000.SH" not in json.dumps(page)
    assert session.bar_page(start, "after", 20)["bars"] == []

    session.finish(0)
    after = session.bar_page(start + 60, "after", len(session.all_bars))
    assert after["bars"]
    assert after["bars"][0]["training_index"] == 61
    assert after["bars"][-1]["cursor"] == len(session.all_bars) - 1
    assert all("date" in item for item in after["bars"])
    assert after["has_more_after"] is False


def test_v1_snapshot_remains_day_only_and_has_no_context_page() -> None:
    current = create_snapshot(_daily(), "600000.SH", "测试银行", rng=random.Random(7))
    legacy = {"symbol": current["symbol"], "name": current["name"], "bars": current["bars"]}
    session = TrainingSession.create(legacy)
    assert session.period == "day"
    assert session.bar_page(60, "before", 20) == {
        "bars": [],
        "has_more_before": False,
        "has_more_after": False,
    }
    assert session.to_response()["has_context"] is False


def _minute_input(snapshot: dict) -> pd.DataFrame:
    rows = []
    start = max(0, snapshot["training_start"] - 60)
    for daily in snapshot["all_bars"][start : snapshot["training_end"] + 1]:
        day = pd.Timestamp(daily["date"])
        stamps = list(day + pd.to_timedelta([9 * 60 + 35 + 5 * i for i in range(24)], unit="m"))
        stamps += list(day + pd.to_timedelta([13 * 60 + 5 + 5 * i for i in range(24)], unit="m"))
        for index, stamp in enumerate(stamps):
            open_price = float(daily["open"]) + index * 0.001
            rows.append(
                {
                    "datetime": stamp,
                    "symbol": snapshot["symbol"],
                    "open": open_price,
                    "high": open_price + 0.1,
                    "low": open_price - 0.1,
                    "close": open_price + 0.0005,
                    "volume": 1000,
                    "amount": open_price * 1000,
                }
            )
    return pd.DataFrame(rows)


def _v5_session(*, initial_cash: str = "5272.539035881392") -> TrainingSession:
    daily = create_snapshot(_daily(), "600000.SH", "测试银行", total_bars=60, rng=random.Random(7))
    snapshot = create_minute_snapshot(daily, _minute_input(daily))
    return TrainingSession.create(snapshot, initial_cash=initial_cash)


def test_v5_initial_intraday_is_blind_and_uses_career_balance() -> None:
    session = _v5_session()
    payload = session.to_response("intraday")
    assert payload["snapshot_version"] == 5
    assert payload["minute_cursor"] == session.snapshot["initial_minute_cursor"]
    assert payload["current_index"] == 0
    assert payload["account"]["initial_cash"] == pytest.approx(5272.539035881392)
    assert payload["account"]["cash"] == pytest.approx(5272.539035881392)
    assert len(payload["bars"]) == 48
    assert payload["bars"][-1]["time"] == "15:00"
    assert all("date" not in bar and "datetime" not in bar for bar in payload["bars"])
    assert "600000.SH" not in json.dumps(payload, ensure_ascii=False)


def test_v5_same_day_minute_actions_have_independent_sequence_and_prices() -> None:
    session = _v5_session(initial_cash="100000")
    first = session.apply_action("buy", 0, "5", "half")
    second = session.apply_action("buy", 1, "intraday", "half")
    sold = session.apply_action("sell", 2, "5")
    assert first["decision_index"] == 0
    assert second["decision_index"] == sold["decision_index"] == 1
    assert first["execution_minute_cursor"] + 1 == second["execution_minute_cursor"]
    assert second["execution_minute_cursor"] + 1 == sold["execution_minute_cursor"]
    assert [item["action_seq"] for item in session.actions] == [1, 2, 3]
    assert all(
        item["execution_minute_cursor"] == item["decision_minute_cursor"]
        for item in (first, second, sold)
    )
    assert second["price"] == pytest.approx(
        session.minute_bars[second["execution_minute_cursor"]]["close"]
    )
    assert session.quantity == 0
    assert session.equity_curve[-1]["minute_cursor"] == session.minute_cursor


def test_v5_partial_daily_view_does_not_use_future_daily_or_minute_prices() -> None:
    session = _v5_session()
    session.apply_action("hold", 0, "5")
    revealed = session.minute_bars[session.minute_cursor]
    daily = session.to_response("day")["bars"][-1]
    assert daily["is_partial"] is True
    assert daily["close"] == pytest.approx(revealed["close"])
    assert daily["close"] != pytest.approx(session.bars[1]["close"])
    before = session.to_response("week")["bars"][-1]
    session.snapshot["bars"][1].update(
        {"open": 50000, "high": 100000, "low": 20000, "close": 80000}
    )
    for bar in session.snapshot["all_minute_bars"][session.minute_cursor + 1 :]:
        bar.update({"open": 50000, "high": 100000, "low": 20000, "close": 80000})
    assert session.to_response("week")["bars"][-1] == before


@pytest.mark.parametrize("period", ["week", "month"])
def test_v5_tail_period_remains_actionable(period: str) -> None:
    session = _v5_session()
    keys = [_period_id(bar["date"], period) for bar in session.bars]
    decision = keys.index(keys[-2])  # 倒数第二个周期：下一次操作即进入尾段
    session.current_index = decision
    session.minute_cursor = session._minute_day_bounds(decision)[1]
    assert session.next_available()[period] is True
    record = session.apply_action("hold", 0, period)  # type: ignore[arg-type]
    assert record["revealed_index"] == len(session.bars) - 1
    assert session.minute_cursor == len(session.minute_bars) - 1
    assert session.status == "finished"


def test_v5_chip_distribution_uses_only_revealed_partial_day() -> None:
    session = _v5_session()
    session.apply_action("hold", 0, "5")
    revealed = session.minute_bars[session.minute_cursor]
    daily_bar = session.to_response("day")["bars"][-1]
    minute_bar = session.to_response("5")["bars"][-1]
    daily_before = session.chip_distribution("day", daily_bar["cursor"])
    minute_before = session.chip_distribution("5", minute_bar["cursor"])

    assert daily_bar["is_partial"] is True
    assert daily_before["latest_close"] == pytest.approx(revealed["close"])
    assert daily_before["latest_close"] != pytest.approx(session.bars[1]["close"])
    assert minute_before["latest_close"] == pytest.approx(revealed["close"])
    assert daily_before["adjust"] == minute_before["adjust"] == "raw"
    assert "as_of" not in daily_before and "symbol" not in daily_before

    current_global = session.training_start + session.current_index
    for bar in (session.snapshot["bars"][1], session.snapshot["all_bars"][current_global]):
        bar.update({"open": 50000, "high": 100000, "low": 20000, "close": 80000})
    for bar in session.snapshot["all_minute_bars"][session.minute_cursor + 1 :]:
        bar.update({"open": 50000, "high": 100000, "low": 20000, "close": 80000})

    assert session.chip_distribution("day", daily_bar["cursor"]) == daily_before
    assert session.chip_distribution("5", minute_bar["cursor"]) == minute_before
    with pytest.raises(TrainingError, match="已揭示范围"):
        session.chip_distribution("5", minute_bar["cursor"] + 10000)


def test_v5_minute_periods_execute_current_cursor_and_reveal_next_group_end() -> None:
    expected_widths = {"10": 2, "15": 3, "30": 6, "60": 12}
    for period, width in expected_widths.items():
        session = _v5_session()
        record = session.apply_action("hold", 0, period)  # type: ignore[arg-type]
        assert record["execution_minute_cursor"] == record["decision_minute_cursor"]
        assert record["revealed_minute_cursor"] - record["decision_minute_cursor"] == width
    session = _v5_session()
    record = session.apply_action("hold", 0, "day")
    assert record["execution_index"] == record["decision_index"]
    assert record["revealed_index"] == record["decision_index"] + 1
    assert session.minute_bars[record["revealed_minute_cursor"]]["time"] == "15:00"


def test_v5_minute_cursor_round_trip_and_forced_sell_use_last_revealed_close() -> None:
    session = _v5_session()
    session.apply_action("buy", 0, "5", "half")
    expected_price = session.minute_bars[session.minute_cursor]["close"]
    session.finish(1)
    assert session.actions[-1]["price"] == pytest.approx(expected_price)
    assert session.actions[-1]["execution_minute_cursor"] == session.minute_cursor
    restored = TrainingSession(
        session_id=session.session_id,
        snapshot=session.snapshot,
        config=session.config,
        status=session.status,
        current_index=99,
        minute_cursor=session.minute_cursor,
        revision=session.revision,
        cash=session.cash,
        quantity=session.quantity,
        open_round_trip=session.open_round_trip,
        closed_round_trips=session.closed_round_trips,
        actions=session.actions,
        equity_curve=session.equity_curve,
        result=session.result,
        created_at=session.created_at,
        updated_at=session.updated_at,
        finished_at=session.finished_at,
    )
    assert restored.current_index == session.current_index
    assert restored.to_response("5") == session.to_response("5")
    assert "datetime" in restored.to_response("5")["bars"][-1]


def test_v5_minute_history_pages_use_period_cursor_and_reject_missing_days() -> None:
    session = _v5_session()
    payload = session.to_response("5")
    first_cursor = payload["bars"][0]["cursor"]
    page = session.bar_page(first_cursor, "before", 7, period="5")
    assert [bar["cursor"] for bar in page["bars"]] == list(range(first_cursor - 7, first_cursor))
    assert all("date" not in bar and "datetime" not in bar for bar in page["bars"])

    daily = create_snapshot(_daily(), "600000.SH", "测试银行", total_bars=60, rng=random.Random(7))
    minutes = _minute_input(daily)
    missing_day = daily["bars"][0]["date"]
    minutes = minutes[minutes["datetime"].dt.date.astype(str) != missing_day]
    with pytest.raises(TrainingError, match="逐日对应"):
        create_minute_snapshot(daily, minutes)


def test_custom_ma_windows_apply_to_daily_weekly_and_minute_views() -> None:
    session = _session()
    windows = (3, 7)
    for period in ("day", "week", "month"):
        last = session.to_response(period, ma_windows=windows)["bars"][-1]
        assert set(last["ma"]) == {"3", "7"}
        assert last["ma"]["3"] is not None

    assert set(session.to_response("day")["bars"][-1]["ma"]) == {"5", "10", "20", "60"}

    session.finish(0)
    page = session.bar_page(10, "before", 5, ma_windows=windows)
    assert page["bars"]
    assert all(set(bar["ma"]) == {"3", "7"} for bar in page["bars"])

    minute = _v5_session()
    payload = minute.to_response("intraday", ma_windows=windows)
    assert payload["bars"]
    assert all(set(bar["ma"]) == {"3", "7"} for bar in payload["bars"])
    first_cursor = payload["bars"][0]["cursor"]
    minute_page = minute.bar_page(first_cursor, "before", 3, period="5", ma_windows=windows)
    assert minute_page["bars"]
    assert all(set(bar["ma"]) == {"3", "7"} for bar in minute_page["bars"])
