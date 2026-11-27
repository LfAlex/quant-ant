"""票 49 测试：六类红线、Kill Switch、审计日志与验证通道联动。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from quant.matcher import Order, OrderSide
from quant.trading.compliance import (
    CANCEL_RATIO_LIMIT,
    CN_TZ,
    CODE_CANCEL_RATIO,
    CODE_CANCEL_WINDOW,
    CODE_KILL_SWITCH,
    CODE_LIMIT_UP_CANCEL,
    CODE_PULL_PRESS,
    CODE_UNFILLED_CANCEL,
    CODE_WASH_TRADE,
    AuditEvent,
    ComplianceChecker,
    ComplianceContext,
    ComplianceGate,
    ComplianceRejected,
    GuardedGateway,
    InMemoryAuditLog,
    JsonlAuditLog,
    KillSwitch,
    TradingHalted,
    in_no_cancel_window,
)
from quant.trading.gateway import GatewayStatus
from quant.trading.live import InMemoryReviewStore, ValidationChannel
from quant.trading.risk import PreTradeRisk, RiskContext

DAY = date(2026, 10, 30)


def cn(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 10, 30, hour, minute, second, tzinfo=CN_TZ)


def make_order(
    *,
    order_id: str = "ord-1",
    side: OrderSide = OrderSide.BUY,
    quantity: int = 100,
    price: Decimal | None = Decimal("10.00"),
) -> Order:
    return Order(
        order_id=order_id,
        symbol="600000.SH",
        side=side,
        quantity=quantity,
        price=price,
        order_date=DAY,
    )


def checker() -> ComplianceChecker:
    return ComplianceChecker()


# --------------------------------------------------------------------------- 时间窗口


@pytest.mark.parametrize(
    ("moment", "blocked"),
    [
        (cn(9, 19, 59), False),
        (cn(9, 20, 0), True),
        (cn(9, 24, 59), True),
        (cn(9, 25, 0), False),
        (cn(14, 56, 59), False),
        (cn(14, 57, 0), True),
        (cn(14, 59, 59), True),
        (cn(15, 0, 0), False),
    ],
)
def test_no_cancel_window_boundaries(moment: datetime, blocked: bool) -> None:
    assert in_no_cancel_window(moment) is blocked


def test_no_cancel_window_uses_exchange_timezone() -> None:
    # 01:20 UTC = 09:20 Asia/Shanghai
    assert in_no_cancel_window(datetime(2026, 10, 30, 1, 20, tzinfo=UTC)) is True
    # 01:19 UTC = 09:19 Asia/Shanghai
    assert in_no_cancel_window(datetime(2026, 10, 30, 1, 19, tzinfo=UTC)) is False
    # 无时区按交易所时区解释
    assert in_no_cancel_window(datetime(2026, 10, 30, 14, 57)) is True


def test_cancel_window_blocks_cancel_but_not_submit() -> None:
    order = make_order()
    context = ComplianceContext(as_of=cn(9, 21))
    cancel = checker().check(order, "cancel", context)
    assert CODE_CANCEL_WINDOW in cancel.codes
    submit = checker().check(order, "submit", context)
    assert CODE_CANCEL_WINDOW not in submit.codes


# --------------------------------------------------------------------------- 六类红线


def test_full_red_line_matrix_all_codes_hit() -> None:
    order = make_order()
    cases = {
        CODE_CANCEL_WINDOW: ("cancel", order, ComplianceContext(as_of=cn(9, 21))),
        CODE_CANCEL_RATIO: (
            "submit",
            order,
            ComplianceContext(as_of=cn(10, 30), canceled_orders=5, submitted_orders=10),
        ),
        CODE_LIMIT_UP_CANCEL: (
            "cancel",
            make_order(quantity=300_000, price=Decimal("11.00")),
            ComplianceContext(as_of=cn(10, 30), limit_up_price=Decimal("11.00")),
        ),
        CODE_UNFILLED_CANCEL: (
            "cancel",
            order,
            ComplianceContext(as_of=cn(10, 30), order_age_minutes=12, fill_ratio=0.20),
        ),
        CODE_PULL_PRESS: (
            "submit",
            make_order(quantity=100_000, price=Decimal("10.40")),
            ComplianceContext(
                as_of=cn(10, 3),
                price_history=((cn(10, 0), 10.0), (cn(10, 3), 10.4)),
            ),
        ),
        CODE_WASH_TRADE: (
            "submit",
            order,
            ComplianceContext(as_of=cn(10, 30), related_volume=100, total_volume=1000),
        ),
    }
    hit = set()
    for expected, (action, target, context) in cases.items():
        decision = checker().check(target, action, context)
        assert expected in decision.codes, decision.to_dict()
        hit.add(expected)
    assert hit == {
        CODE_CANCEL_WINDOW,
        CODE_CANCEL_RATIO,
        CODE_LIMIT_UP_CANCEL,
        CODE_UNFILLED_CANCEL,
        CODE_PULL_PRESS,
        CODE_WASH_TRADE,
    }


def test_cancel_ratio_is_checked_even_when_nothing_submitted() -> None:
    decision = checker().check(make_order(), "submit", ComplianceContext(as_of=cn(10, 30)))
    assert CODE_CANCEL_RATIO in decision.checked
    assert decision.approved


@pytest.mark.parametrize(
    ("canceled", "submitted", "blocked"),
    [(4, 10, False), (5, 10, True), (6, 10, True), (0, 0, False)],
)
def test_cancel_ratio_threshold(canceled: int, submitted: int, blocked: bool) -> None:
    decision = checker().check(
        make_order(),
        "submit",
        ComplianceContext(as_of=cn(10, 30), canceled_orders=canceled, submitted_orders=submitted),
    )
    assert (CODE_CANCEL_RATIO in decision.codes) is blocked
    assert CANCEL_RATIO_LIMIT == 0.50


@pytest.mark.parametrize(
    ("side", "quantity", "price", "limit_up", "blocked"),
    [
        (OrderSide.BUY, 300_000, Decimal("11.00"), Decimal("11.00"), True),
        (OrderSide.BUY, 1, Decimal("1000000"), Decimal("1000000"), True),
        (OrderSide.BUY, 300_000, Decimal("10.90"), Decimal("11.00"), False),
        (OrderSide.BUY, 100, Decimal("11.00"), Decimal("11.00"), False),
        (OrderSide.SELL, 300_000, Decimal("11.00"), Decimal("11.00"), False),
        (OrderSide.BUY, 300_000, None, Decimal("11.00"), False),
    ],
)
def test_limit_up_large_cancel_rules(
    side: OrderSide,
    quantity: int,
    price: Decimal | None,
    limit_up: Decimal,
    blocked: bool,
) -> None:
    decision = checker().check(
        make_order(side=side, quantity=quantity, price=price),
        "cancel",
        ComplianceContext(as_of=cn(10, 30), limit_up_price=limit_up),
    )
    assert (CODE_LIMIT_UP_CANCEL in decision.codes) is blocked


@pytest.mark.parametrize(
    ("age", "fill", "blocked"),
    [
        (9.9, 0.10, False),
        (10.0, 0.69, True),
        (10.0, 0.70, False),
        (30.0, 0.0, True),
    ],
)
def test_unfilled_cancel_rules(age: float, fill: float, blocked: bool) -> None:
    decision = checker().check(
        make_order(),
        "cancel",
        ComplianceContext(as_of=cn(10, 30), order_age_minutes=age, fill_ratio=fill),
    )
    assert (CODE_UNFILLED_CANCEL in decision.codes) is blocked


@pytest.mark.parametrize(
    ("side", "is_sse50", "as_of", "history", "blocked"),
    [
        # 主板 +4%，买入大单顺势
        (OrderSide.BUY, False, cn(10, 3), ((cn(10, 0), 10.0), (cn(10, 3), 10.4)), True),
        # 上证 50 阈值 2%，+2.5% 即触发
        (OrderSide.BUY, True, cn(10, 3), ((cn(10, 0), 10.0), (cn(10, 3), 10.25)), True),
        # 主板 +3% 未达阈值
        (OrderSide.BUY, False, cn(10, 3), ((cn(10, 0), 10.0), (cn(10, 3), 10.3)), False),
        # 下跌后卖出大单顺势（10:00 后）
        (OrderSide.SELL, False, cn(10, 30), ((cn(10, 27), 10.0), (cn(10, 30), 9.5)), True),
        # 上涨后卖出大单属于反向，10:00 后不触发
        (OrderSide.SELL, False, cn(10, 30), ((cn(10, 27), 10.0), (cn(10, 30), 10.4)), False),
        # 上涨后卖出大单，10:00 前触发
        (OrderSide.SELL, False, cn(9, 59), ((cn(9, 57), 10.0), (cn(9, 59), 10.4)), True),
    ],
)
def test_pull_press_rules(side, is_sse50, as_of, history, blocked) -> None:
    decision = checker().check(
        make_order(side=side, quantity=100_000, price=Decimal("10.40")),
        "submit",
        ComplianceContext(
            as_of=as_of,
            is_sse50=is_sse50,
            price_history=history,
        ),
    )
    assert (CODE_PULL_PRESS in decision.codes) is blocked


def test_pull_press_ignores_small_orders_and_insufficient_history() -> None:
    context = ComplianceContext(
        as_of=cn(10, 3),
        price_history=((cn(10, 0), 10.0), (cn(10, 3), 10.5)),
    )
    small = checker().check(make_order(quantity=100), "submit", context)
    assert CODE_PULL_PRESS not in small.codes
    thin = checker().check(
        make_order(quantity=100_000),
        "submit",
        ComplianceContext(as_of=cn(10, 3), price_history=((cn(10, 3), 10.5),)),
    )
    assert CODE_PULL_PRESS not in thin.codes


@pytest.mark.parametrize(
    ("related", "total", "auction_related", "auction_total", "blocked"),
    [
        (100, 1000, 0, 0, True),
        (99, 1000, 0, 0, False),
        (0, 0, 30, 100, True),
        (0, 0, 29, 100, False),
        (0, 0, 0, 0, False),
    ],
)
def test_wash_trade_rules(
    related: float,
    total: float,
    auction_related: float,
    auction_total: float,
    blocked: bool,
) -> None:
    decision = checker().check(
        make_order(),
        "submit",
        ComplianceContext(
            as_of=cn(10, 30),
            related_volume=related,
            total_volume=total,
            auction_related_volume=auction_related,
            auction_total_volume=auction_total,
        ),
    )
    assert (CODE_WASH_TRADE in decision.codes) is blocked


# --------------------------------------------------------------------------- Kill Switch


class FakeGateway:
    name = "Fake"

    def __init__(self, status: GatewayStatus = GatewayStatus.CONNECTED) -> None:
        self._status = status
        self.calls: list[tuple[str, object]] = []

    @property
    def status(self) -> GatewayStatus:
        return self._status

    def connect(self) -> None:
        self.calls.append(("connect", None))

    def submit(self, order: Order) -> Order:
        self.calls.append(("submit", order.order_id))
        return order

    def cancel(self, order_id: str) -> Order:
        self.calls.append(("cancel", order_id))
        return make_order(order_id=order_id)

    def query(self, order_id: str) -> Order:
        self.calls.append(("query", order_id))
        return make_order(order_id=order_id)

    def heartbeat(self) -> bool:
        self.calls.append(("heartbeat", None))
        return True

    def close(self) -> None:
        self.calls.append(("close", None))


def test_kill_switch_manual_trip_and_reset_audited() -> None:
    audit = InMemoryAuditLog()
    switch = KillSwitch(audit=audit, clock=lambda: cn(10, 30))
    state = switch.trip("人工熔断", operator="ops")
    assert state.active and state.source == "manual" and switch.tripped
    assert audit.records()[-1].event_type == "kill_switch_trip"

    with pytest.raises(TradingHalted):
        switch.ensure_clear()
    assert audit.records()[-1].event_type == "kill_switch_reject"

    with pytest.raises(ValueError):
        switch.reset(operator="  ", reason="空白操作者")
    switch.reset(operator="ops", reason="人工复核后恢复")
    assert switch.tripped is False
    switch.ensure_clear()
    assert audit.records()[-1].event_type == "kill_switch_reset"
    assert audit.records()[-1].payload["operator"] == "ops"


def test_kill_switch_auto_triggers() -> None:
    switch = KillSwitch(clock=lambda: cn(10, 30))
    assert switch.on_disconnect().source == "auto"
    switch.reset(operator="ops", reason="重连")

    assert switch.observe_gateway(GatewayStatus.PAUSED) is True
    assert switch.tripped
    switch.reset(operator="ops", reason="恢复")

    assert switch.observe_gateway(GatewayStatus.CONNECTED) is False
    assert switch.on_daily_return(-0.019) is False
    assert switch.on_daily_return(-0.02) is True
    assert switch.state.source == "auto"
    assert switch.state.detail["daily_return"] == -0.02


def test_kill_switch_validates_drawdown_limit() -> None:
    with pytest.raises(ValueError):
        KillSwitch(max_daily_drawdown=0)
    with pytest.raises(ValueError):
        KillSwitch(max_daily_drawdown=1.5)


def test_guarded_gateway_rejects_orders_after_trip() -> None:
    gateway = FakeGateway()
    switch = KillSwitch()
    guarded = GuardedGateway(gateway, switch)
    assert guarded.name == "Fake(guarded)"
    guarded.connect()
    guarded.query("ord-1")
    assert guarded.heartbeat() is True

    switch.trip("人工熔断", operator="ops")
    with pytest.raises(TradingHalted):
        guarded.submit(make_order())
    with pytest.raises(TradingHalted):
        guarded.cancel("ord-1")
    assert gateway.calls == [
        ("connect", None),
        ("query", "ord-1"),
        ("heartbeat", None),
    ]
    # 只读操作在熔断后仍可查询
    guarded.query("ord-2")
    assert gateway.calls[-1] == ("query", "ord-2")


def test_guarded_gateway_trips_on_paused_heartbeat() -> None:
    gateway = FakeGateway(status=GatewayStatus.PAUSED)
    switch = KillSwitch()
    guarded = GuardedGateway(gateway, switch)
    guarded.heartbeat()
    assert switch.tripped


# --------------------------------------------------------------------------- 审计


def test_compliance_gate_audits_request_result_and_gateway_response() -> None:
    audit = InMemoryAuditLog()
    gate = ComplianceGate(audit=audit, clock=lambda: cn(10, 30))
    order = make_order()
    context = ComplianceContext(as_of=cn(10, 30))
    decision = gate.require(order, "submit", context, operator="ops")
    assert decision.approved
    gate.record_gateway_response(order.order_id, {"status": "accepted"})
    gate.record_gateway_response(order.order_id, error="timeout")

    records = audit.records()
    assert [event.event_type for event in records] == [
        "order_request",
        "compliance_result",
        "gateway_response",
        "gateway_response",
    ]
    assert records[0].payload["operator"] == "ops"
    assert records[1].payload["approved"] is True
    assert records[3].payload["error"] == "timeout"
    assert all(event.order_id == order.order_id for event in records)


def test_compliance_gate_keeps_kill_switch_violation_in_audit() -> None:
    audit = InMemoryAuditLog()
    switch = KillSwitch()
    switch.trip("人工熔断", operator="ops")
    gate = ComplianceGate(audit=audit, kill_switch=switch, clock=lambda: cn(10, 30))
    with pytest.raises(ComplianceRejected) as excinfo:
        gate.require(make_order(), "submit", ComplianceContext(as_of=cn(10, 30)))
    assert excinfo.value.decision.codes == (CODE_KILL_SWITCH,)
    records = audit.records()
    assert [event.event_type for event in records] == ["order_request", "compliance_result"]
    assert records[1].payload["codes"] == [CODE_KILL_SWITCH]


def test_compliance_rejection_is_audited() -> None:
    audit = InMemoryAuditLog()
    gate = ComplianceGate(audit=audit, clock=lambda: cn(9, 21))
    with pytest.raises(ComplianceRejected):
        gate.require(make_order(), "cancel", ComplianceContext(as_of=cn(9, 21)))
    assert audit.records()[-1].payload["approved"] is False
    assert CODE_CANCEL_WINDOW in audit.records()[-1].payload["codes"]


def test_jsonl_audit_roundtrip(tmp_path) -> None:
    path = tmp_path / "audit" / "trading.jsonl"
    log = JsonlAuditLog(path)
    event = AuditEvent(
        event_id="audit-1",
        occurred_at=cn(10, 30),
        event_type="order_request",
        order_id="ord-1",
        payload={"symbol": "600000.SH", "quantity": 100, "nested": {"a": 1}},
    )
    log.append(event)
    log.append(AuditEvent("audit-2", cn(10, 31), "gateway_response", None, {"error": "timeout"}))
    restored = JsonlAuditLog(path).records()
    assert len(restored) == 2
    assert restored[0] == event
    assert restored[1].order_id is None
    raw = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert raw["payload"]["nested"] == {"a": 1}


# --------------------------------------------------------------------------- 验证通道联动


def test_validation_channel_blocks_on_kill_switch() -> None:
    switch = KillSwitch()
    switch.trip("人工熔断", operator="ops")
    store = InMemoryReviewStore()
    confirmations: list[str] = []
    channel = ValidationChannel(
        FakeGateway(),
        dry_run=False,
        operator="ops",
        confirmer=lambda prompt: confirmations.append(prompt) or True,
        store=store,
        kill_switch=switch,
    )
    with pytest.raises(TradingHalted):
        channel.submit(make_order())

    reviews = store.records()
    assert len(reviews) == 1
    assert reviews[0].decision == "killed"
    assert reviews[0].gateway_touched is False
    assert reviews[0].dry_run is False
    assert reviews[0].reason == "人工熔断"
    assert confirmations == []
    assert not any(call[0] == "submit" for call in channel.gateway.calls)


def test_validation_channel_dry_run_also_blocks_on_kill_switch() -> None:
    switch = KillSwitch()
    switch.trip("自动熔断", source="auto")
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        None,
        operator="ops",
        confirmer=lambda _: True,
        store=store,
        kill_switch=switch,
    )
    with pytest.raises(TradingHalted):
        channel.submit(make_order())
    assert store.records()[0].decision == "killed"


def test_validation_channel_sends_when_kill_switch_clear() -> None:
    gateway = FakeGateway()
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        gateway,
        dry_run=False,
        operator="ops",
        confirmer=lambda _: True,
        store=store,
        kill_switch=KillSwitch(),
    )
    review = channel.submit(make_order())
    assert review.decision == "sent"
    assert ("submit", "ord-1") in gateway.calls


# --------------------------------------------------------------------------- PreTradeRisk 前置


def test_pretrade_risk_runs_compliance_first() -> None:
    risk = PreTradeRisk(compliance=ComplianceChecker())
    decision = risk.evaluate(
        make_order(),
        price=10.0,
        context=RiskContext(avg_daily_volume=1_000_000),
        compliance_context=ComplianceContext(as_of=cn(9, 21)),
        action="cancel",
    )
    assert decision.approved is False
    assert decision.checked == ("compliance",)
    assert [violation.code for violation in decision.violations] == [CODE_CANCEL_WINDOW]


def test_pretrade_risk_marks_compliance_when_clear() -> None:
    risk = PreTradeRisk(compliance=ComplianceChecker())
    decision = risk.evaluate(
        make_order(),
        price=10.0,
        context=RiskContext(avg_daily_volume=1_000_000),
        compliance_context=ComplianceContext(as_of=cn(10, 30)),
    )
    assert decision.approved is True
    assert decision.checked[0] == "compliance"
    assert "order_adv" in decision.checked


def test_pretrade_risk_skips_compliance_without_context() -> None:
    risk = PreTradeRisk(compliance=ComplianceChecker())
    decision = risk.evaluate(
        make_order(),
        price=10.0,
        context=RiskContext(avg_daily_volume=1_000_000),
    )
    assert decision.approved is True
    assert "compliance" not in decision.checked


def test_compliance_gate_detects_pull_with_order_price_fallback() -> None:
    # 市价撤单无价时用 limit_up_price 兜底，不应误报“涨停大单撤单”
    decision = checker().check(
        make_order(price=None, quantity=300_000),
        "cancel",
        ComplianceContext(as_of=cn(10, 30), limit_up_price=Decimal("11.00")),
    )
    assert CODE_LIMIT_UP_CANCEL not in decision.codes


def test_decision_serialization_includes_checked() -> None:
    decision = checker().check(make_order(), "cancel", ComplianceContext(as_of=cn(10, 30)))
    payload = decision.to_dict()
    assert CODE_CANCEL_WINDOW in payload["checked"]
    assert payload["approved"] is True
    assert payload["as_of"].startswith("2026-10-30T10:30:00")


def test_audit_event_timestamp_preserves_timezone() -> None:
    event = AuditEvent("a", cn(10, 30), "order_request", None, {})
    restored = AuditEvent.from_dict(event.to_dict())
    assert restored.occurred_at.utcoffset() == timedelta(hours=8)
