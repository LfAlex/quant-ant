"""票 48 测试：网关骨架 SDK 缺失、dry-run 不触达、人工确认与逐单复核。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from quant.matcher import Order, OrderSide, OrderStatus
from quant.trading.gateway import GatewayPausedError, GatewayStatus, NotConnectedError
from quant.trading.live import (
    DEFAULT_REVIEW_PATH,
    MAX_VALIDATION_ORDER_VALUE,
    GatewayUnavailable,
    InMemoryReviewStore,
    JsonlReviewStore,
    LiveGateway,
    ManualConfirmationRejected,
    MissingReferencePrice,
    OrderLimitExceeded,
    OrderReview,
    PTradeGateway,
    QmtGateway,
    ValidationChannel,
    ValidationChannelError,
)
from scripts import live_drill

FIXED_NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)


def make_order(
    *,
    order_id: str = "ord-1",
    symbol: str = "600000.SH",
    side: OrderSide = OrderSide.BUY,
    quantity: int = 100,
    price: Decimal | None = Decimal("10.00"),
    status: OrderStatus = OrderStatus.PENDING,
) -> Order:
    return Order(
        order_id=order_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        order_date=date(2026, 10, 30),
        status=status,
    )


def missing_sdk(module: str):
    raise ImportError(f"No module named '{module}'")


class FakeLiveGateway:
    name = "Fake"

    def __init__(
        self,
        *,
        status: GatewayStatus = GatewayStatus.CONNECTED,
        submit_error: Exception | None = None,
    ) -> None:
        self._status = status
        self.submit_error = submit_error
        self.calls: list[tuple[str, str | None]] = []

    @property
    def status(self) -> GatewayStatus:
        return self._status

    def connect(self) -> None:
        self.calls.append(("connect", None))
        self._status = GatewayStatus.CONNECTED

    def submit(self, order: Order) -> Order:
        self.calls.append(("submit", order.order_id))
        if self.submit_error is not None:
            raise self.submit_error
        return order

    def cancel(self, order_id: str) -> Order:
        self.calls.append(("cancel", order_id))
        raise NotConnectedError("not implemented")

    def query(self, order_id: str) -> Order:
        self.calls.append(("query", order_id))
        raise NotConnectedError("not implemented")

    def heartbeat(self) -> bool:
        self.calls.append(("heartbeat", None))
        return True

    def close(self) -> None:
        self.calls.append(("close", None))
        self._status = GatewayStatus.DISCONNECTED


def test_qmt_missing_sdk_reports_prerequisites() -> None:
    gateway = QmtGateway(account_id="acct", sdk_importer=missing_sdk)
    assert not gateway.sdk_available()
    assert gateway.status is GatewayStatus.DISCONNECTED
    with pytest.raises(GatewayUnavailable) as excinfo:
        gateway.connect()
    message = str(excinfo.value)
    assert "xtquant" in message
    assert "pip install" in message
    assert "账户" in message
    assert "QUANT_QMT_PATH" in message
    assert gateway.status is GatewayStatus.DISCONNECTED


def test_ptrade_missing_sdk_reports_prerequisites() -> None:
    gateway = PTradeGateway(account_id="acct", sdk_importer=missing_sdk)
    with pytest.raises(GatewayUnavailable) as excinfo:
        gateway.connect()
    message = str(excinfo.value)
    assert "ptrade" in message
    assert "券商" in message
    assert "QUANT_PTRADE_ACCOUNT" in message


def test_sdk_present_but_no_account_does_not_fake_connection() -> None:
    gateway = QmtGateway(sdk_importer=lambda module: object())
    assert gateway.sdk_available()
    with pytest.raises(GatewayUnavailable, match="缺少配置"):
        gateway.connect()
    assert gateway.status is GatewayStatus.DISCONNECTED


def test_sdk_and_account_present_still_reports_skeleton() -> None:
    gateway = QmtGateway(
        account_id="acct",
        qmt_path="/opt/qmt/userdata_mini",
        sdk_importer=lambda module: object(),
    )
    with pytest.raises(GatewayUnavailable, match="骨架"):
        gateway.connect()
    assert gateway.status is GatewayStatus.DISCONNECTED
    with pytest.raises(NotConnectedError):
        gateway.submit(make_order())


def test_live_gateway_protocol_is_structural() -> None:
    assert isinstance(QmtGateway(sdk_importer=missing_sdk), LiveGateway)
    assert isinstance(FakeLiveGateway(), LiveGateway)


def test_dry_run_records_without_touching_gateway() -> None:
    gateway = FakeLiveGateway()
    store = InMemoryReviewStore()
    prompts: list[str] = []

    def confirmer(prompt: str) -> bool:
        prompts.append(prompt)
        return True

    channel = ValidationChannel(
        gateway,
        dry_run=True,
        operator="alice",
        confirmer=confirmer,
        store=store,
        clock=lambda: FIXED_NOW,
    )
    review = channel.submit(make_order())

    assert gateway.calls == []
    assert review.decision == "dry_run_recorded"
    assert review.gateway_touched is False
    assert review.dry_run is True
    assert review.operator == "alice"
    assert review.requested_at == FIXED_NOW
    assert review.confirmed_at == FIXED_NOW
    assert review.before_state["gateway_status"] == "dry_run"
    assert review.after_state["submitted"] is False
    assert "dry-run" in prompts[0]
    assert store.records() == [review]
    assert order_status_unchanged(review)


def order_status_unchanged(review: OrderReview) -> bool:
    return (
        review.before_state["order_status"] == "pending"
        and review.after_state["order_status"] == "pending"
    )


def test_dry_run_allows_missing_gateway() -> None:
    channel = ValidationChannel(None, dry_run=True, operator="alice", confirmer=lambda prompt: True)
    review = channel.submit(make_order())
    assert review.decision == "dry_run_recorded"


def test_limit_exceeded_is_rejected_before_confirmation() -> None:
    store = InMemoryReviewStore()
    prompts: list[str] = []
    channel = ValidationChannel(
        FakeLiveGateway(),
        operator="alice",
        confirmer=lambda prompt: prompts.append(prompt) or True,
        store=store,
        clock=lambda: FIXED_NOW,
    )
    with pytest.raises(OrderLimitExceeded) as excinfo:
        channel.submit(make_order(quantity=1001, price=Decimal("10.00")))
    assert excinfo.value.order_value == Decimal("10010.00")
    assert prompts == []
    review = store.records()[0]
    assert review.decision == "rejected_limit"
    assert review.gateway_touched is False
    assert review.confirmed_at is None
    assert review.order_value == 10010.0


def test_limit_boundary_is_allowed() -> None:
    channel = ValidationChannel(
        None, operator="alice", confirmer=lambda prompt: True, store=InMemoryReviewStore()
    )
    review = channel.submit(make_order(quantity=1000, price=Decimal("10.00")))
    assert review.order_value == 10000.0
    assert review.decision == "dry_run_recorded"


def test_manual_confirmation_rejection_blocks_order() -> None:
    gateway = FakeLiveGateway()
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        gateway,
        operator="alice",
        confirmer=lambda prompt: False,
        store=store,
        clock=lambda: FIXED_NOW,
    )
    with pytest.raises(ManualConfirmationRejected):
        channel.submit(make_order())
    assert gateway.calls == []
    review = store.records()[0]
    assert review.decision == "rejected_by_operator"
    assert review.confirmed_at == FIXED_NOW
    assert review.gateway_touched is False


def test_missing_reference_price_is_recorded() -> None:
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        None,
        operator="alice",
        confirmer=lambda prompt: True,
        store=store,
    )
    with pytest.raises(MissingReferencePrice):
        channel.submit(make_order(price=None))
    review = store.records()[0]
    assert review.decision == "rejected_missing_price"
    assert review.order_value is None


def test_live_mode_sends_after_confirmation() -> None:
    gateway = FakeLiveGateway()
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        gateway,
        dry_run=False,
        operator="bob",
        confirmer=lambda prompt: True,
        store=store,
        clock=lambda: FIXED_NOW,
    )
    review = channel.submit(make_order())
    assert gateway.calls == [("submit", "ord-1")]
    assert review.decision == "sent"
    assert review.gateway_touched is True
    assert review.dry_run is False
    assert review.before_state["gateway_status"] == "connected"
    assert review.after_state["order_status"] == "pending"
    assert review.operator == "bob"


def test_live_submit_failure_is_audited_and_raised() -> None:
    gateway = FakeLiveGateway(submit_error=GatewayPausedError("断线"))
    store = InMemoryReviewStore()
    channel = ValidationChannel(
        gateway,
        dry_run=False,
        operator="bob",
        confirmer=lambda prompt: True,
        store=store,
    )
    with pytest.raises(GatewayPausedError):
        channel.submit(make_order())
    review = store.records()[0]
    assert review.decision == "submit_failed"
    assert review.gateway_touched is True
    assert "GatewayPausedError" in review.after_state["error"]


def test_live_mode_requires_gateway() -> None:
    with pytest.raises(ValueError, match="实盘模式"):
        ValidationChannel(None, dry_run=False, operator="bob")


def test_no_boolean_bypass_for_confirmation() -> None:
    with pytest.raises(TypeError, match="布尔"):
        ValidationChannel(None, operator="alice", confirmer=True)  # type: ignore[arg-type]


def test_limit_cap_cannot_be_raised() -> None:
    with pytest.raises(ValueError, match="max_order_value"):
        ValidationChannel(None, max_order_value=MAX_VALIDATION_ORDER_VALUE + Decimal("1"))
    with pytest.raises(ValueError, match="max_order_value"):
        ValidationChannel(None, max_order_value=Decimal("0"))


def test_operator_must_be_non_empty() -> None:
    with pytest.raises(ValueError, match="操作者"):
        ValidationChannel(None, operator="   ")


def test_invalid_order_is_not_logged() -> None:
    store = InMemoryReviewStore()
    channel = ValidationChannel(None, confirmer=lambda prompt: True, store=store)
    with pytest.raises(ValidationChannelError):
        channel.submit(make_order(quantity=0))
    with pytest.raises(ValidationChannelError):
        channel.submit(make_order(status=OrderStatus.FILLED))
    assert store.records() == []


def test_jsonl_review_store_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "reviews.jsonl"
    store = JsonlReviewStore(path)
    channel = ValidationChannel(
        None,
        operator="alice",
        confirmer=lambda prompt: True,
        store=store,
        clock=lambda: FIXED_NOW,
    )
    first = channel.submit(make_order(order_id="ord-1"))
    second = channel.submit(make_order(order_id="ord-2", quantity=200))

    restored = store.records()
    assert restored == [first, second]
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    payload = restored[0].to_dict()
    assert payload["operator"] == "alice"
    assert payload["requested_at"] == "2026-10-30T10:00:00+00:00"
    assert "before_state" in payload and "after_state" in payload


def test_cli_has_no_confirmation_bypass_flag() -> None:
    with pytest.raises(SystemExit):
        live_drill.main(["--symbol", "600000.SH", "--quantity", "100", "--price", "10", "--yes"])


def test_cli_dry_run_writes_review(tmp_path: Path) -> None:
    reviews = tmp_path / "drill.jsonl"
    with patch("builtins.input", return_value="YES"):
        code = live_drill.main(
            [
                "--gateway",
                "qmt",
                "--symbol",
                "600000.SH",
                "--quantity",
                "100",
                "--price",
                "10.00",
                "--operator",
                "alice",
                "--reviews",
                str(reviews),
            ]
        )
    assert code == 0
    records = JsonlReviewStore(reviews).records()
    assert len(records) == 1
    assert records[0].decision == "dry_run_recorded"
    assert records[0].gateway_touched is False
    assert records[0].operator == "alice"


def test_cli_rejects_when_confirmation_not_yes(tmp_path: Path) -> None:
    reviews = tmp_path / "drill.jsonl"
    with patch("builtins.input", return_value="no"):
        code = live_drill.main(
            [
                "--symbol",
                "600000.SH",
                "--quantity",
                "100",
                "--price",
                "10.00",
                "--operator",
                "alice",
                "--reviews",
                str(reviews),
            ]
        )
    assert code == 2
    records = JsonlReviewStore(reviews).records()
    assert records[0].decision == "rejected_by_operator"


def test_default_review_path_points_under_data() -> None:
    assert str(DEFAULT_REVIEW_PATH) == "data/live/reviews.jsonl"
