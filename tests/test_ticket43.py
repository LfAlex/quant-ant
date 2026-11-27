"""票 43 测试：OMS 状态机/超时告警/迁移落库 + 五条盘前风控。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from quant.matcher import Order, OrderSide, OrderStatus
from quant.strategy.config import RiskConfig
from quant.trading import (
    ACTIVE_STATES,
    CODE_CANCEL_RATE,
    CODE_DAILY_DRAWDOWN,
    CODE_INDUSTRY_DEVIATION,
    CODE_ORDER_ADV,
    CODE_STOCK_CONCENTRATION,
    DuplicateOmsOrderError,
    IllegalTransitionError,
    InMemoryOmsStore,
    OmsOrderNotFoundError,
    OmsState,
    OrderManager,
    PreTradeRisk,
    RiskContext,
    RiskLimitError,
    RiskLimits,
)

NOW = datetime(2024, 1, 2, 9, 30, tzinfo=UTC)
SYMBOL = "600000.SH"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def make_gateway_order(
    order_id: str = "o1",
    *,
    side: OrderSide = OrderSide.BUY,
    quantity: int = 1000,
    status: OrderStatus = OrderStatus.PENDING,
    filled_quantity: int = 0,
    filled_price: Decimal | None = None,
) -> Order:
    return Order(
        order_id=order_id,
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        order_date=date(2024, 1, 2),
        status=status,
        filled_quantity=filled_quantity,
        filled_price=filled_price,
    )


def make_risk_order(
    *,
    side: OrderSide = OrderSide.BUY,
    quantity: int = 1000,
    price: float | None = 10.0,
) -> Order:
    return Order(
        order_id="risk-1",
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        price=Decimal(str(price)) if price is not None else None,
        order_date=date(2024, 1, 2),
    )


def good_context(**overrides: object) -> RiskContext:
    base: dict[str, object] = {
        "avg_daily_volume": 1_000_000.0,
        "portfolio_value": 1_000_000.0,
        "position_value": 0.0,
        "industry_value": 0.0,
        "industry_benchmark_weight": 0.10,
        "canceled_orders": 0,
        "submitted_orders": 100,
        "daily_return": 0.0,
    }
    base.update(overrides)
    return RiskContext(**base)  # type: ignore[arg-type]


# ---- OMS 状态机 ----


def test_create_ack_partial_fill_to_filled():
    clock = Clock()
    manager = OrderManager(clock=clock)
    order = manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    assert order.state is OmsState.PENDING_NEW
    assert order.side == "buy"

    clock.advance(1)
    assert manager.ack("o1").state is OmsState.NEW
    clock.advance(1)
    partial = manager.fill("o1", 400, 10.0)
    assert partial.state is OmsState.PARTIALLY_FILLED
    assert partial.filled_quantity == 400
    assert partial.avg_price == pytest.approx(10.0)

    clock.advance(1)
    filled = manager.fill("o1", 600, 11.0)
    assert filled.state is OmsState.FILLED
    assert filled.filled_quantity == 1000
    assert filled.avg_price == pytest.approx(10.6)

    accepted = [t for t in manager.transitions("o1") if t.accepted]
    assert [t.to_state for t in accepted] == [
        OmsState.PENDING_NEW,
        OmsState.NEW,
        OmsState.PARTIALLY_FILLED,
        OmsState.FILLED,
    ]


def test_illegal_transition_recorded_and_state_unchanged():
    clock = Clock()
    manager = OrderManager(clock=clock)
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    manager.ack("o1")
    manager.fill("o1", 1000, 10.0)
    before = len(manager.transitions("o1"))

    with pytest.raises(IllegalTransitionError) as excinfo:
        manager.cancel("o1")
    assert excinfo.value.from_state is OmsState.FILLED
    assert manager.get("o1").state is OmsState.FILLED

    records = manager.transitions("o1")
    assert len(records) == before + 1
    rejected = records[-1]
    assert rejected.accepted is False
    assert rejected.from_state is OmsState.FILLED
    assert rejected.to_state is OmsState.CANCELED


def test_pending_new_cannot_jump_to_filled():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 100, 10.0)
    with pytest.raises(IllegalTransitionError):
        manager.transition("o1", OmsState.FILLED)
    assert manager.get("o1").state is OmsState.PENDING_NEW
    assert manager.transitions("o1")[-1].accepted is False


def test_timeout_alert_once_and_persisted():
    clock = Clock()
    store = InMemoryOmsStore()
    alerts = []
    manager = OrderManager(store, clock=clock, timeout_sink=alerts.append)
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)

    clock.advance(29)
    assert manager.check_timeouts() == []
    clock.advance(2)
    fired = manager.check_timeouts()
    assert len(fired) == 1
    assert fired[0].order_id == "o1"
    assert fired[0].state is OmsState.PENDING_NEW
    assert fired[0].idle_seconds == pytest.approx(31.0)
    assert len(alerts) == 1
    assert manager.get("o1").timeout_alerted_at is not None

    clock.advance(120)
    assert manager.check_timeouts() == []

    restored = OrderManager(store, clock=clock)
    assert restored.get("o1").timeout_alerted_at is not None


def test_activity_resets_timeout_clock():
    clock = Clock()
    manager = OrderManager(clock=clock)
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    manager.ack("o1")
    clock.advance(20)
    manager.fill("o1", 100, 10.0)
    clock.advance(20)
    assert manager.check_timeouts() == []
    clock.advance(11)
    assert len(manager.check_timeouts()) == 1


def test_terminal_orders_do_not_alert():
    clock = Clock()
    manager = OrderManager(clock=clock)
    manager.create("o1", SYMBOL, OrderSide.BUY, 100, 10.0)
    manager.ack("o1")
    manager.fill("o1", 100, 10.0)
    clock.advance(300)
    assert manager.check_timeouts() == []
    assert OmsState.FILLED not in ACTIVE_STATES


def test_apply_gateway_order_maps_statuses_without_double_counting():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)

    pending = make_gateway_order()
    assert manager.apply_gateway_order(pending).state is OmsState.NEW

    partial = make_gateway_order(
        status=OrderStatus.PARTIAL,
        filled_quantity=400,
        filled_price=Decimal("10.10"),
    )
    oms = manager.apply_gateway_order(partial)
    assert oms.state is OmsState.PARTIALLY_FILLED
    assert oms.filled_quantity == 400
    assert oms.avg_price == pytest.approx(10.10)

    oms = manager.apply_gateway_order(partial)
    assert oms.filled_quantity == 400
    assert len([t for t in manager.transitions("o1") if t.accepted]) == 3

    filled = make_gateway_order(
        status=OrderStatus.FILLED,
        filled_quantity=1000,
        filled_price=Decimal("10.20"),
    )
    oms = manager.apply_gateway_order(filled)
    assert oms.state is OmsState.FILLED
    assert oms.filled_quantity == 1000
    assert oms.avg_price == pytest.approx((400 * 10.10 + 600 * 10.20) / 1000)


def test_apply_gateway_order_rejected_and_canceled():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    rejected = make_gateway_order(status=OrderStatus.REJECTED)
    rejected.reject_reason = "risk: cancel rate"
    oms = manager.apply_gateway_order(rejected)
    assert oms.state is OmsState.REJECTED
    assert oms.reject_reason == "risk: cancel rate"

    manager.create("o2", SYMBOL, OrderSide.BUY, 1000, 10.0)
    canceled = make_gateway_order("o2", status=OrderStatus.CANCELLED)
    assert manager.apply_gateway_order(canceled).state is OmsState.CANCELED


def test_store_roundtrip_restores_orders_and_transitions():
    store = InMemoryOmsStore()
    manager = OrderManager(store, clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    manager.ack("o1")
    manager.fill("o1", 300, 10.0)

    restored = OrderManager(store, clock=Clock())
    order = restored.get("o1")
    assert order.state is OmsState.PARTIALLY_FILLED
    assert order.filled_quantity == 300
    assert len(restored.transitions("o1")) == 3


def test_duplicate_and_missing_order():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 100, 10.0)
    with pytest.raises(DuplicateOmsOrderError):
        manager.create("o1", SYMBOL, OrderSide.BUY, 100, 10.0)
    with pytest.raises(OmsOrderNotFoundError):
        manager.get("nope")


# ---- 盘前风控 ----


def test_risk_limits_from_config():
    limits = RiskLimits.from_mapping(
        {"max_order_adv_ratio": 0.02, "unrelated": 1, "max_cancel_rate": 0.1}
    )
    assert limits.max_order_adv_ratio == 0.02
    assert limits.max_cancel_rate == 0.1

    risk = PreTradeRisk.from_config(RiskConfig(max_daily_drawdown=0.03))
    assert risk.limits.max_daily_drawdown == 0.03


def test_risk_limits_validation():
    with pytest.raises(RiskLimitError):
        RiskLimits(max_stock_asset_ratio=0)
    with pytest.raises(RiskLimitError):
        RiskLimits(max_daily_drawdown=1.5)


def test_rule_order_adv_hit():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=20_000),
        10.0,
        good_context(portfolio_value=None, avg_daily_volume=1_000_000.0),
    )
    assert decision.rejected
    assert decision.codes == (CODE_ORDER_ADV,)
    assert decision.violations[0].observed == pytest.approx(0.02)
    assert "日均成交量" in decision.reason_text


def test_rule_stock_concentration_hit():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=10_000),
        10.0,
        good_context(industry_benchmark_weight=0.10),
    )
    assert decision.codes == (CODE_STOCK_CONCENTRATION,)
    assert decision.violations[0].observed == pytest.approx(0.10)


def test_rule_industry_deviation_hit():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=1000),
        10.0,
        good_context(industry_value=150_000.0, industry_benchmark_weight=0.05),
    )
    assert decision.codes == (CODE_INDUSTRY_DEVIATION,)
    assert decision.violations[0].observed == pytest.approx(0.11)


def test_rule_cancel_rate_hit_and_cumulative():
    risk = PreTradeRisk()
    order = make_risk_order(quantity=1000)
    at_limit = risk.evaluate(order, 10.0, good_context(canceled_orders=2, submitted_orders=10))
    assert at_limit.approved

    over = risk.evaluate(order, 10.0, good_context(canceled_orders=3, submitted_orders=10))
    assert over.codes == (CODE_CANCEL_RATE,)
    assert over.violations[0].observed == pytest.approx(0.30)

    big_at_limit = risk.evaluate(
        order, 10.0, good_context(canceled_orders=40, submitted_orders=200)
    )
    assert big_at_limit.approved
    big_over = risk.evaluate(order, 10.0, good_context(canceled_orders=41, submitted_orders=200))
    assert big_over.codes == (CODE_CANCEL_RATE,)


def test_rule_daily_drawdown_hit():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=1000),
        10.0,
        good_context(daily_return=-0.025),
    )
    assert decision.codes == (CODE_DAILY_DRAWDOWN,)
    assert decision.violations[0].observed == pytest.approx(0.025)


def test_all_rules_can_fire_together_with_structured_reasons():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=20_000),
        10.0,
        good_context(
            avg_daily_volume=1000.0,
            portfolio_value=1_000_000.0,
            position_value=990_000.0,
            industry_value=1_000_000.0,
            industry_benchmark_weight=0.0,
            canceled_orders=9,
            submitted_orders=10,
            daily_return=-0.05,
        ),
    )
    assert set(decision.codes) == {
        CODE_ORDER_ADV,
        CODE_STOCK_CONCENTRATION,
        CODE_INDUSTRY_DEVIATION,
        CODE_CANCEL_RATE,
        CODE_DAILY_DRAWDOWN,
    }
    assert decision.primary_code == CODE_ORDER_ADV
    payload = decision.to_dict()
    assert payload["approved"] is False
    assert len(payload["violations"]) == 5
    assert all(item["limit"] and item["message"] for item in payload["violations"])


def test_boundary_values_are_accepted():
    risk = PreTradeRisk()
    order = make_risk_order(quantity=10_000)  # 100k notional
    adv_edge = risk.evaluate(
        order,
        10.0,
        good_context(portfolio_value=None, avg_daily_volume=1_000_000.0),
    )
    assert adv_edge.approved  # 1.00% == 1%

    stock_edge = risk.evaluate(
        make_risk_order(quantity=5_000),
        10.0,
        good_context(industry_benchmark_weight=0.05),
    )
    assert stock_edge.approved  # 50k / 1M == 5%

    industry_edge = risk.evaluate(
        make_risk_order(quantity=1000),
        10.0,
        good_context(industry_value=90_000.0, industry_benchmark_weight=0.0),
    )
    assert industry_edge.approved  # 100k / 1M - 0 == 10%

    cancel_edge = risk.evaluate(
        make_risk_order(quantity=1000),
        10.0,
        good_context(canceled_orders=2, submitted_orders=10),
    )
    assert cancel_edge.approved  # 20% == 20%

    drawdown_edge = risk.evaluate(
        make_risk_order(quantity=1000), 10.0, good_context(daily_return=-0.02)
    )
    assert drawdown_edge.approved  # 2% == 2%


def test_sell_skips_position_and_industry_rules():
    decision = PreTradeRisk().evaluate(
        make_risk_order(side=OrderSide.SELL, quantity=1_000_000),
        10.0,
        good_context(avg_daily_volume=None, industry_value=1_000_000.0),
    )
    assert decision.approved
    assert CODE_STOCK_CONCENTRATION not in decision.codes
    assert "stock_concentration" in decision.skipped
    assert "industry_deviation" in decision.skipped


def test_missing_context_skips_rules():
    decision = PreTradeRisk().evaluate(
        make_risk_order(quantity=1000),
        10.0,
        RiskContext(),
    )
    assert decision.approved
    assert set(decision.skipped) == {
        "order_adv",
        "stock_concentration",
        "industry_deviation",
        "cancel_rate",
        "daily_drawdown",
    }


def test_buy_requires_price():
    with pytest.raises(ValueError):
        PreTradeRisk().evaluate(make_risk_order(price=None), None, good_context())


def test_custom_limits_are_configurable():
    risk = PreTradeRisk(RiskLimits(max_order_adv_ratio=0.05))
    decision = risk.evaluate(
        make_risk_order(quantity=20_000),
        10.0,
        good_context(portfolio_value=None, avg_daily_volume=1_000_000.0),
    )
    assert decision.approved  # 2% <= 5%


# ---- 风控与订单状态解耦 ----


def test_risk_rejection_does_not_change_order_state():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    manager.ack("o1")
    before_transitions = manager.transitions("o1")
    risk = PreTradeRisk()
    bad = good_context(daily_return=-0.05)

    decision = manager.screen_risk("o1", risk, 10.0, bad)
    assert decision.rejected
    assert manager.get("o1").state is OmsState.NEW
    assert manager.get("o1").reject_reason is None
    assert manager.transitions("o1") == before_transitions

    audit = manager.risk_audits("o1")
    assert len(audit) == 1
    assert audit[0].decision.codes == (CODE_DAILY_DRAWDOWN,)
    assert audit[0].to_dict()["approved"] is False


def test_risk_approval_also_leaves_state_unchanged():
    manager = OrderManager(clock=Clock())
    manager.create("o1", SYMBOL, OrderSide.BUY, 1000, 10.0)
    decision = manager.screen_risk("o1", PreTradeRisk(), 10.0, good_context())
    assert decision.approved
    assert manager.get("o1").state is OmsState.PENDING_NEW
    assert len(manager.transitions("o1")) == 1
