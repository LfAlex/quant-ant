"""账户层：持仓管理 + T+1 校验。

规格：详细设计 §8.1
- T+1：当日买入当日卖被账户层拒绝
- 持仓管理：买入增加持仓，卖出减少持仓
- 资金计算：考虑费用
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from quant.data.adjust import CorporateEvent
from quant.matcher import Order, OrderSide, OrderStatus


class CorporateActionError(ValueError):
    """公司行动事件字段缺失或冲突，无法记账。"""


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
    corporate_actions: list[dict[str, Any]] = field(default_factory=list)
    current_date: date = None  # type: ignore
    _last_prices: dict[str, Decimal] = field(default_factory=dict, init=False)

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
        if position.buy_date == self.current_date and position.available_quantity < order.quantity:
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
        if not position.quantity:
            self._last_prices[order.symbol] = fill_price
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

    def apply_corporate_event(
        self,
        event: CorporateEvent,
        *,
        dividend_tax_rate: Decimal = Decimal("0"),
    ) -> dict[str, Any]:
        """在除权除息日把公司行动记入持仓与现金。

        送股/转增只增股并摊薄成本；现金分红只入现金、成本不变；配股扣款增股，
        资金不足时拒配并留痕。事件字段缺失抛 CorporateActionError，由调用方标记 degraded。
        同一除权日的多笔送转比例需调用方先求和，避免比例连乘。
        """
        if not Decimal("0") <= dividend_tax_rate < Decimal("1"):
            raise CorporateActionError(f"红利税率必须在 [0, 1) 内：{dividend_tax_rate}")
        position = self.positions.get(event.symbol)
        if position is None or position.quantity <= 0:
            return {
                "status": "not_held",
                "symbol": event.symbol,
                "event_type": event.event_type,
                "ex_date": event.ex_date.isoformat(),
            }

        quantity_before = position.quantity
        avg_cost_before = position.avg_cost
        cash_before = self.cash
        shares_added = 0
        cash_delta = Decimal("0")

        if event.event_type == "cash_div":
            if event.cash_per_share <= 0:
                raise CorporateActionError(
                    f"{event.symbol} {event.ex_date} 现金分红缺少 cash_per_share"
                )
            cash_delta = (
                Decimal(quantity_before) * event.cash_per_share * (Decimal("1") - dividend_tax_rate)
            )
            self.cash += cash_delta
        elif event.event_type in ("share_div", "transfer"):
            if event.share_ratio <= 0:
                raise CorporateActionError(
                    f"{event.symbol} {event.ex_date} {event.event_type} 缺少 share_ratio"
                )
            shares_added = int(
                (Decimal(quantity_before) * event.share_ratio).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
            position.quantity += shares_added
            position.available_quantity += shares_added
            position.avg_cost = (
                avg_cost_before * quantity_before / position.quantity
                if position.quantity > 0
                else Decimal("0")
            )
        elif event.event_type == "allotment":
            if event.alloc_price is None or event.alloc_ratio is None or event.alloc_ratio <= 0:
                raise CorporateActionError(
                    f"{event.symbol} {event.ex_date} 配股缺少 alloc_price/alloc_ratio"
                )
            shares_added = int(
                (Decimal(quantity_before) * event.alloc_ratio).to_integral_value(
                    rounding=ROUND_FLOOR
                )
            )
            cost = event.alloc_price * shares_added
            if shares_added > 0 and self.cash < cost:
                record = self._corporate_record(
                    event,
                    status="rejected",
                    reason="insufficient_cash",
                    quantity_before=quantity_before,
                    avg_cost_before=avg_cost_before,
                    cash_before=cash_before,
                    shares_added=0,
                    cash_delta=Decimal("0"),
                )
                self.corporate_actions.append(record)
                return record
            self.cash -= cost
            cash_delta = -cost
            position.quantity += shares_added
            position.available_quantity += shares_added
            position.avg_cost = (
                (avg_cost_before * quantity_before + cost) / position.quantity
                if position.quantity > 0
                else Decimal("0")
            )
        else:
            raise CorporateActionError(
                f"{event.symbol} {event.ex_date} 未知公司行动类型：{event.event_type}"
            )

        record = self._corporate_record(
            event,
            status="applied",
            quantity_before=quantity_before,
            avg_cost_before=avg_cost_before,
            cash_before=cash_before,
            shares_added=shares_added,
            cash_delta=cash_delta,
        )
        self.corporate_actions.append(record)
        return record

    def _corporate_record(
        self,
        event: CorporateEvent,
        *,
        status: str,
        quantity_before: int,
        avg_cost_before: Decimal,
        cash_before: Decimal,
        shares_added: int,
        cash_delta: Decimal,
        reason: str | None = None,
    ) -> dict[str, Any]:
        position = self.positions[event.symbol]
        return {
            "date": self.current_date.isoformat() if self.current_date else None,
            "ex_date": event.ex_date.isoformat(),
            "symbol": event.symbol,
            "event_type": event.event_type,
            "status": status,
            "reason": reason,
            "source": event.source,
            "quantity_before": quantity_before,
            "quantity_after": position.quantity,
            "shares_added": shares_added,
            "avg_cost_before": float(avg_cost_before),
            "avg_cost_after": float(position.avg_cost),
            "cash_before": float(cash_before),
            "cash_delta": float(cash_delta),
            "cash_after": float(self.cash),
        }

    def get_total_value(self, prices: dict[str, Decimal]) -> Decimal:
        """计算账户总价值。"""
        total = self.cash
        for symbol, position in self.positions.items():
            price = prices.get(symbol)
            if price is not None and price.is_finite() and price > 0:
                self._last_prices[symbol] = price
            total += self._last_prices.get(symbol, position.avg_cost) * position.quantity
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
                    "market_value": self._last_prices.get(symbol, pos.avg_cost) * pos.quantity,
                    "pnl": (self._last_prices.get(symbol, pos.avg_cost) - pos.avg_cost)
                    * pos.quantity,
                }
                for symbol, pos in self.positions.items()
            },
            "trade_count": len(self.trade_history),
        }
