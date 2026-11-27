"""票 42 测试：仿真网关、部分成交、随机失败、断线暂停与持久化。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from quant.matcher import BarData, Order, OrderSide, OrderStatus
from quant.trading import (
    CancelRejectedError,
    DuplicateOrderError,
    GatewayPausedError,
    GatewayStatus,
    InvalidOrderError,
    NotConnectedError,
    OrderNotFoundError,
    PaperGateway,
    TradeGateway,
    default_market_rules,
)

DAY1 = date(2024, 1, 2)
DAY2 = date(2024, 1, 3)
SYMBOL = "600000.SH"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2024, 1, 2, 9, 30)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def make_bar(
    day: date = DAY1,
    *,
    symbol: str = SYMBOL,
    close: str = "10.20",
    volume: int = 1_000_000,
    pre_close: str = "10.00",
) -> BarData:
    price = Decimal(close)
    return BarData(
        trade_date=day,
        symbol=symbol,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=volume,
        pre_close=Decimal(pre_close),
    )


def make_order(
    order_id: str = "o1",
    *,
    side: OrderSide = OrderSide.BUY,
    quantity: int = 1000,
    day: date = DAY1,
    symbol: str = SYMBOL,
) -> Order:
    return Order(
        order_id=order_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        order_date=day,
    )


def make_gateway(**kwargs: Any) -> PaperGateway:
    kwargs.setdefault("state_path", None)
    kwargs.setdefault("clock", Clock())
    return PaperGateway(**kwargs)


# ---- 协议与基础闭环 ----


def test_paper_gateway_satisfies_protocol() -> None:
    assert isinstance(make_gateway(), TradeGateway)


def test_order_fill_updates_account_and_position() -> None:
    gateway = make_gateway()
    gateway.add_bars([make_bar()])
    gateway.connect()

    order = gateway.submit(make_order())
    assert order.status == OrderStatus.FILLED
    assert order.filled_quantity == 1000
    # 收盘价 10.20 × (1 + 0.001) 四舍五入到分
    assert order.filled_price == Decimal("10.21")

    position = gateway.query_positions()[SYMBOL]
    assert position.quantity == 1000
    assert position.available_quantity == 0
    assert gateway.account.cash < Decimal("1000000")
    assert len(gateway.account.trade_history) == 1
    assert gateway.open_orders == []


def test_missing_bar_keeps_order_pending_then_on_bar_fills() -> None:
    gateway = make_gateway()
    gateway.connect()
    pending = gateway.submit(make_order())
    assert pending.status == OrderStatus.PENDING
    assert len(gateway.open_orders) == 1

    gateway.on_bar(make_bar())
    assert pending.status == OrderStatus.FILLED
    assert gateway.open_orders == []


def test_partial_fill_then_remainder_on_next_bar() -> None:
    gateway = make_gateway(participation_rate_cap=Decimal("0.1"))
    gateway.add_bars([make_bar(volume=5_000), make_bar(DAY2, volume=5_000)])
    gateway.connect()

    order = gateway.submit(make_order(quantity=1000))
    assert order.status == OrderStatus.PARTIAL
    assert order.filled_quantity == 500
    assert gateway.query_positions()[SYMBOL].quantity == 500
    assert len(gateway.open_orders) == 1

    gateway.on_bar(make_bar(DAY2, volume=5_000))
    assert order.status == OrderStatus.FILLED
    assert order.filled_quantity == 1000
    assert gateway.query_positions()[SYMBOL].quantity == 1000
    assert len(gateway.account.trade_history) == 2


def test_sell_after_t_plus_one() -> None:
    gateway = make_gateway()
    gateway.add_bars([make_bar(DAY1), make_bar(DAY2, close="10.50", pre_close="10.20")])
    gateway.connect()
    gateway.submit(make_order(quantity=1000))

    sell = gateway.submit(make_order("s1", side=OrderSide.SELL, day=DAY2))
    assert sell.status == OrderStatus.FILLED
    assert gateway.query_positions()[SYMBOL].quantity == 0
    assert gateway.account.trade_history[-1]["side"] == "sell"


def test_same_day_sell_rejected_by_t_plus_one() -> None:
    gateway = make_gateway()
    gateway.add_bars([make_bar()])
    gateway.connect()
    gateway.submit(make_order(quantity=1000))

    sell = gateway.submit(make_order("s1", side=OrderSide.SELL))
    assert sell.status == OrderStatus.REJECTED
    assert sell.reject_reason == "account_rejected"
    assert gateway.query_positions()[SYMBOL].quantity == 1000


# ---- 错误与竞态 ----


def test_duplicate_submit_rejected() -> None:
    gateway = make_gateway()
    gateway.add_bars([make_bar()])
    gateway.connect()
    gateway.submit(make_order())
    with pytest.raises(DuplicateOrderError):
        gateway.submit(make_order())


def test_cancel_pending_and_reject_terminal() -> None:
    gateway = make_gateway()
    gateway.connect()
    order = gateway.submit(make_order())
    cancelled = gateway.cancel(order.order_id)
    assert cancelled.status == OrderStatus.CANCELLED
    with pytest.raises(CancelRejectedError):
        gateway.cancel(order.order_id)
    with pytest.raises(OrderNotFoundError):
        gateway.cancel("missing")


def test_cancel_loses_race_to_fill() -> None:
    gateway = make_gateway()
    gateway.add_bars([make_bar()])
    gateway.connect()
    order = gateway.submit(make_order())
    assert order.status == OrderStatus.FILLED
    with pytest.raises(CancelRejectedError):
        gateway.cancel(order.order_id)


def test_invalid_order_and_not_connected() -> None:
    gateway = make_gateway()
    with pytest.raises(NotConnectedError):
        gateway.submit(make_order())

    gateway.connect()
    with pytest.raises(InvalidOrderError):
        gateway.submit(make_order(quantity=0))
    with pytest.raises(InvalidOrderError):
        gateway.submit(Order(order_id="x", symbol=SYMBOL, side=OrderSide.BUY, quantity=100))


def test_query_unknown_order() -> None:
    gateway = make_gateway()
    gateway.connect()
    with pytest.raises(OrderNotFoundError):
        gateway.query("nope")


# ---- 随机失败注入可复现 ----


def test_random_rejects_are_reproducible_by_seed() -> None:
    def run(seed: int) -> list[str]:
        gateway = make_gateway(seed=seed, reject_probability=0.5)
        gateway.connect()
        statuses = []
        for index in range(20):
            order = gateway.submit(make_order(f"o{index}"))
            statuses.append(order.status.value)
        return statuses

    assert run(2024) == run(2024)
    assert run(2024) != run(2025)


def test_random_disconnect_injection_pauses_gateway() -> None:
    gateway = make_gateway(seed=1, disconnect_probability=1.0)
    gateway.connect()
    with pytest.raises(GatewayPausedError):
        gateway.submit(make_order())
    assert gateway.status == GatewayStatus.PAUSED
    with pytest.raises(GatewayPausedError):
        gateway.query("o1")


# ---- 断线与心跳 ----


def test_heartbeat_timeout_pauses_within_30_seconds() -> None:
    clock = Clock()
    gateway = make_gateway(clock=clock)
    gateway.connect()
    assert gateway.status == GatewayStatus.CONNECTED

    clock.advance(29)
    assert gateway.check_health() == GatewayStatus.CONNECTED
    clock.advance(2)
    assert gateway.check_health() == GatewayStatus.PAUSED
    with pytest.raises(GatewayPausedError):
        gateway.submit(make_order())

    assert gateway.heartbeat() is True
    assert gateway.status == GatewayStatus.CONNECTED


def test_disconnect_and_failed_heartbeat_pause() -> None:
    gateway = make_gateway()
    gateway.connect()
    gateway.disconnect()
    assert gateway.status == GatewayStatus.PAUSED

    gateway.connect()
    assert gateway.heartbeat(ok=False) is False
    assert gateway.status == GatewayStatus.PAUSED
    with pytest.raises(GatewayPausedError):
        gateway.submit(make_order())


# ---- 行情加载与持久化 ----


def test_dataframe_bars_are_loaded() -> None:
    frame = pd.DataFrame(
        [
            {
                "date": DAY1,
                "symbol": SYMBOL,
                "open": 10.0,
                "close": 10.2,
                "volume": 1_000_000.0,
            }
        ]
    )
    gateway = make_gateway(bars=frame)
    gateway.connect()
    order = gateway.submit(make_order())
    assert order.status == OrderStatus.FILLED


def test_state_roundtrip_restores_account_and_orders(tmp_path: Path) -> None:
    state = tmp_path / "paper.json"
    first = make_gateway(state_path=state)
    first.add_bars([make_bar()])
    first.connect()
    filled = first.submit(make_order("filled", quantity=1000))
    pending = first.submit(make_order("pending", quantity=100, symbol="000001.SZ"))
    cash = first.account.cash

    second = make_gateway(state_path=state)
    second.connect()
    assert second.account.cash == cash
    assert second.query_positions()[SYMBOL].quantity == 1000
    assert second.query("filled").status == filled.status
    assert second.query("pending").status == pending.status
    assert [order.order_id for order in second.open_orders] == ["pending"]


def test_market_rules_cover_growth_and_bj() -> None:
    rules = default_market_rules()
    assert rules["SH"].limit_ratio == Decimal("0.10")
    assert rules["SH_GROWTH"].limit_ratio == Decimal("0.20")
    assert rules["SZ_GROWTH"].limit_ratio == Decimal("0.20")
    assert rules["BJ"].limit_ratio == Decimal("0.30")
