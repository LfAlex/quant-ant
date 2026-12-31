"""费用计算：佣金、印花税、过户费。

规格：详细设计 §8.1
- 佣金：成交金额 × 佣金率，最低 5 元
- 印花税：成交金额 × 印花税率，仅卖方
- 过户费：成交金额 × 过户费率，仅沪市
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from quant.matcher import MarketRule, OrderSide

if TYPE_CHECKING:
    from quant.backtest.market_rules import RuleBook


@dataclass
class FeeBreakdown:
    """费用明细。"""

    commission: Decimal  # 佣金
    stamp_tax: Decimal  # 印花税
    transfer_fee: Decimal  # 过户费
    total: Decimal  # 总费用

    def __str__(self) -> str:
        return (
            f"FeeBreakdown(commission={self.commission:.2f}, "
            f"stamp_tax={self.stamp_tax:.2f}, "
            f"transfer_fee={self.transfer_fee:.2f}, "
            f"total={self.total:.2f})"
        )


class FeeCalculator:
    """费用计算器。"""

    def __init__(
        self,
        rule_book: RuleBook | None = None,
        *,
        commission_multiplier: float = 1.0,
    ):
        self.market_rules: dict[str, MarketRule] = {}
        self.rule_book = rule_book
        self.commission_multiplier = commission_multiplier

    def register_market_rule(self, rule: MarketRule) -> None:
        """注册市场规则。"""
        self.market_rules[rule.market] = rule

    def get_market_rule(self, symbol: str, trade_date: date | None = None) -> MarketRule:
        """获取市场规则；有 RuleBook 时按代码与日期解析。"""
        if self.rule_book is not None:
            from quant.backtest.market_rules import market_of

            if trade_date is None:
                raise ValueError("按制度时间表计费必须提供交易日期")
            return self.rule_book.resolve_symbol(symbol, trade_date).to_market_rule(
                market=market_of(symbol),
                fee_multiplier=self.commission_multiplier,
            )
        if symbol.endswith(".SH"):
            return self.market_rules["SH"]
        elif symbol.endswith(".SZ"):
            return self.market_rules["SZ"]
        elif symbol.endswith(".BJ"):
            return self.market_rules["BJ"]
        else:
            raise ValueError(f"Unknown market for symbol: {symbol}")

    def calculate_commission(
        self,
        trade_amount: Decimal,
        market_rule: MarketRule,
    ) -> Decimal:
        """计算佣金。

        佣金 = 成交金额 × 佣金率，最低 min_commission
        """
        commission = trade_amount * market_rule.commission_rate
        return max(commission, market_rule.min_commission)

    def calculate_stamp_tax(
        self,
        trade_amount: Decimal,
        side: OrderSide,
        market_rule: MarketRule,
    ) -> Decimal:
        """计算印花税。

        印花税 = 成交金额 × 印花税率，仅卖方
        """
        if side == OrderSide.BUY:
            return Decimal("0")

        return trade_amount * market_rule.stamp_tax_rate

    def calculate_transfer_fee(
        self,
        trade_amount: Decimal,
        symbol: str,
        market_rule: MarketRule,
    ) -> Decimal:
        """计算过户费。

        过户费率由制度参数时间表给出；旧规则里非沪市为 0。
        """
        return trade_amount * market_rule.transfer_fee_rate

    def calculate_fee(
        self,
        symbol: str,
        side: OrderSide,
        price: Decimal,
        quantity: int,
        trade_date: date | None = None,
    ) -> FeeBreakdown:
        """计算总费用。

        Args:
            symbol: 股票代码
            side: 买卖方向
            price: 成交价格
            quantity: 成交数量

        Returns:
            FeeBreakdown
        """
        market_rule = self.get_market_rule(symbol, trade_date)
        trade_amount = price * quantity

        commission = self.calculate_commission(trade_amount, market_rule)
        stamp_tax = self.calculate_stamp_tax(trade_amount, side, market_rule)
        transfer_fee = self.calculate_transfer_fee(trade_amount, symbol, market_rule)
        total = commission + stamp_tax + transfer_fee

        return FeeBreakdown(
            commission=commission,
            stamp_tax=stamp_tax,
            transfer_fee=transfer_fee,
            total=total,
        )

    def calculate_fee_for_order(
        self,
        order,
        price: Decimal,
        quantity: int,
        trade_date: date | None = None,
    ) -> FeeBreakdown:
        """为订单计算费用。

        Args:
            order: 订单对象
            price: 成交价格
            quantity: 成交数量

        Returns:
            FeeBreakdown
        """
        return self.calculate_fee(
            symbol=order.symbol,
            side=order.side,
            price=price,
            quantity=quantity,
            trade_date=trade_date,
        )


def create_default_fee_calculator() -> FeeCalculator:
    """创建默认费用计算器（含标准市场规则）。"""
    calculator = FeeCalculator()

    # 上海市场
    calculator.register_market_rule(
        MarketRule(
            market="SH",
            limit_ratio=Decimal("0.10"),
            commission_rate=Decimal("0.0003"),
            min_commission=Decimal("5"),
            stamp_tax_rate=Decimal("0.001"),
            transfer_fee_rate=Decimal("0.00002"),
            first_day_no_limit=True,
        )
    )

    # 深圳市场
    calculator.register_market_rule(
        MarketRule(
            market="SZ",
            limit_ratio=Decimal("0.10"),
            commission_rate=Decimal("0.0003"),
            min_commission=Decimal("5"),
            stamp_tax_rate=Decimal("0.001"),
            transfer_fee_rate=Decimal("0"),
            first_day_no_limit=True,
        )
    )

    # 北交所
    calculator.register_market_rule(
        MarketRule(
            market="BJ",
            limit_ratio=Decimal("0.30"),
            commission_rate=Decimal("0.0003"),
            min_commission=Decimal("5"),
            stamp_tax_rate=Decimal("0.001"),
            transfer_fee_rate=Decimal("0"),
            first_day_no_limit=True,
        )
    )

    return calculator
