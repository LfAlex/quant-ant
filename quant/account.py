"""账户层：持仓管理 + T+1 校验。

规格：详细设计 §8.1
- T+1：当日买入当日卖被账户层拒绝
- 持仓管理：买入增加持仓，卖出减少持仓
- 资金计算：考虑费用
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from quant.matcher import Order, OrderSide, OrderStatus


@dataclass
class Position:
    """持仓。"""

    symbol: str
    quantity: int = 0  # 总持仓
    available_quantity: int = 0  # 可用持仓（T+1 后可卖）
    avg_cost: Decimal = Decimal("0")  # 平均成本
    buy_date: date | None = None  # 最近买入日期


@dataclass
class Account:
    """账户。"""

    account_id: str
    cash: Decimal = Decimal("1000000")  # 初始资金 100 万
    positions: dict[str, Position] = field(default_factory=dict)
    trade_history: list[dict[str, Any]] = field(default_factory=list)
    current_date: date = None  # type: ignore

    def update_date(self, trade_date: date) -> None:
        """更新当前日期，处理 T+1 可用持仓。"""
        if self.current_date and trade_date > self.current_date:
            # 新的一天，所有持仓变为可用
            for pos in self.positions.values():
                pos.available_quantity = pos.quantity

        self.current_date = trade_date

    def get_position(self, symbol: str) -> Position:
        """获取持仓。"""
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol=symbol)
        return self.positions[symbol]

    def can_sell(self, order: Order) -> tuple[bool, str]:
        """检查是否可以卖出（T+1 校验）。"""
        if order.side != OrderSide.SELL:
            return True, "ok"

        position = self.get_position(order.symbol)

        # T+1 校验：当日买入不可当日卖出（优先检查）
        if position.buy_date == self.current_date:
            return False, "T+1_violation"

        # 检查可用持仓
        if position.available_quantity < order.quantity:
            return False, "insufficient_available_quantity"

        return True, "ok"

    def process_buy(
        self,
        order: Order,
        fee: Decimal = Decimal("0"),
    ) -> None:
        """处理买入。"""
        if order.status not in [OrderStatus.FILLED, OrderStatus.PARTIAL]:
            return

        position = self.get_position(order.symbol)
        fill_qty = order.filled_quantity
        fill_price = order.filled_price or Decimal("0")

        # 计算总成本
        total_cost = fill_price * fill_qty + fee

        # 检查资金
        if self.cash < total_cost:
            raise ValueError(f"Insufficient cash: {self.cash} < {total_cost}")

        # 更新持仓
        old_total_cost = position.avg_cost * position.quantity
        new_total_cost = old_total_cost + fill_price * fill_qty
        position.quantity += fill_qty
        position.avg_cost = (
            new_total_cost / position.quantity if position.quantity > 0 else Decimal("0")
        )
        position.buy_date = self.current_date

        # 新买入的持仓不可用（T+1）
        # available_quantity 不增加

        # 更新资金
        self.cash -= total_cost

        # 记录交易
        self.trade_history.append(
            {
                "date": self.current_date,
                "symbol": order.symbol,
                "side": "buy",
                "quantity": fill_qty,
                "price": fill_price,
                "fee": fee,
                "order_id": order.order_id,
            }
        )

    def process_sell(
        self,
        order: Order,
        fee: Decimal = Decimal("0"),
    ) -> None:
        """处理卖出。"""
        if order.status not in [OrderStatus.FILLED, OrderStatus.PARTIAL]:
            return

        position = self.get_position(order.symbol)
        fill_qty = order.filled_quantity
        fill_price = order.filled_price or Decimal("0")

        # 检查持仓
        if position.quantity < fill_qty:
            raise ValueError(f"Insufficient position: {position.quantity} < {fill_qty}")

        # 计算收入
        total_revenue = fill_price * fill_qty - fee

        # 更新持仓
        position.quantity -= fill_qty
        position.available_quantity -= fill_qty

        if position.quantity == 0:
            position.avg_cost = Decimal("0")

        # 更新资金
        self.cash += total_revenue

        # 记录交易
        self.trade_history.append(
            {
                "date": self.current_date,
                "symbol": order.symbol,
                "side": "sell",
                "quantity": fill_qty,
                "price": fill_price,
                "fee": fee,
                "order_id": order.order_id,
            }
        )

    def process_order(
        self,
        order: Order,
        fee: Decimal = Decimal("0"),
    ) -> None:
        """处理订单成交。"""
        # T+1 校验
        if order.side == OrderSide.SELL:
            can_sell, reason = self.can_sell(order)
            if not can_sell:
                order.status = OrderStatus.REJECTED
                return

        # 处理成交
        if order.side == OrderSide.BUY:
            self.process_buy(order, fee)
        else:
            self.process_sell(order, fee)

    def get_total_value(self, prices: dict[str, Decimal]) -> Decimal:
        """计算账户总价值。"""
        total = self.cash
        for symbol, position in self.positions.items():
            if symbol in prices:
                total += prices[symbol] * position.quantity
        return total

    def get_portfolio_summary(self, prices: dict[str, Decimal]) -> dict[str, Any]:
        """获取投资组合摘要。"""
        total_value = self.get_total_value(prices)
        total_pnl = total_value - Decimal("1000000")  # 假设初始资金 100 万

        return {
            "account_id": self.account_id,
            "cash": self.cash,
            "total_value": total_value,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl / Decimal("1000000") * 100,
            "positions": {
                symbol: {
                    "quantity": pos.quantity,
                    "available_quantity": pos.available_quantity,
                    "avg_cost": pos.avg_cost,
                    "market_value": prices.get(symbol, Decimal("0")) * pos.quantity,
                    "pnl": (prices.get(symbol, Decimal("0")) - pos.avg_cost) * pos.quantity,
                }
                for symbol, pos in self.positions.items()
            },
            "trade_count": len(self.trade_history),
        }
