"""Market-specific execution and transaction costs."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from quant.backtest.market_rules import RuleBook, market_of
from quant.matcher import BarData, DealTiming, MarketRule, Matcher, Order, OrderSide


class ChinaMarketMatcher(Matcher):
    """按制度参数时间表解析板块涨跌停、参与率与冲击成本。"""

    def __init__(
        self,
        *,
        deal_timing: DealTiming,
        participation_rate_cap: Decimal,
        rule_book: RuleBook,
        fee_multiplier: float,
        slippage: float,
        impact_coef: float | None = None,
        max_impact: float | None = None,
    ) -> None:
        super().__init__(deal_timing=deal_timing, participation_rate_cap=participation_rate_cap)
        self.rule_book = rule_book
        self.fee_multiplier = fee_multiplier
        self.slippage = slippage
        self.impact_coef = impact_coef
        self.max_impact = max_impact

    def get_market_rule(self, symbol: str, trade_date: date | None = None) -> MarketRule:
        if trade_date is None:
            raise ValueError("按制度时间表撮合必须提供交易日期")
        return self.rule_book.resolve_symbol(symbol, trade_date).to_market_rule(
            market=market_of(symbol),
            fee_multiplier=self.fee_multiplier,
        )

    def calculate_fill_quantity(self, order: Order, bar: BarData) -> int:
        rule = self.rule_book.resolve_symbol(order.symbol, bar.trade_date)
        max_fill = int(bar.volume * rule.participation_cap)
        remaining = order.quantity - order.filled_quantity
        return min(remaining, max_fill)

    def calculate_fill_price(
        self,
        order: Order,
        bar: BarData,
        fill_base: Decimal | None = None,
    ) -> Decimal:
        base = super().calculate_fill_price(order, bar, fill_base)
        rule = self.rule_book.resolve_symbol(order.symbol, bar.trade_date)
        participation = order.quantity / max(bar.volume, 1)
        impact_coef = self.impact_coef if self.impact_coef is not None else float(rule.impact_coef)
        max_impact = self.max_impact if self.max_impact is not None else float(rule.max_impact)
        impact = min(
            self.slippage + impact_coef * participation,
            max_impact,
        )
        multiplier = (
            Decimal(str(1.0 + impact))
            if order.side == OrderSide.BUY
            else Decimal(str(1.0 - impact))
        )
        return (base * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
