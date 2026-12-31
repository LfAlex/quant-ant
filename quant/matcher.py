"""撮合器核心：deal 成交逻辑（ADR-0001）。

规格：详细设计 §8.1
- deal 时点可配置：T1_open（默认）/ current_bar
- 涨跌停价：前收 × 比例，四舍五入到分
- 涨停买不进（顺延）、跌停卖不出
- 停牌不可成交
- 退市日按 last_price 强平
- 部分成交 = min(订单量, bar成交量 × 参与率上限)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Any, cast

import pandas as pd


class DealTiming(Enum):
    """成交时点。"""

    T1_OPEN = "T1_open"  # 次日开盘价（默认）
    CURRENT_BAR = "current_bar"  # 当前 bar 收盘价


class OrderSide(Enum):
    """订单方向。"""

    BUY = "buy"
    SELL = "sell"


class OrderStatus(Enum):
    """订单状态。"""

    PENDING = "pending"  # 待成交
    FILLED = "filled"  # 已成交
    PARTIAL = "partial"  # 部分成交
    DEFERRED = "deferred"  # 顺延
    REJECTED = "rejected"  # 拒绝
    CANCELLED = "cancelled"  # 已撤销


@dataclass
class Order:
    """订单。"""

    order_id: str
    symbol: str
    side: OrderSide
    quantity: int
    price: Decimal | None = None  # 限价单价格，None 表示市价单
    order_date: date = None  # type: ignore
    status: OrderStatus = OrderStatus.PENDING
    filled_quantity: int = 0
    filled_price: Decimal | None = None
    deal_date: date | None = None
    defer_count: int = 0
    reject_reason: str | None = None


@dataclass
class BarData:
    """Bar 数据。"""

    trade_date: date
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    pre_close: Decimal  # 前收盘价
    is_suspended: bool = False  # 是否停牌
    is_delisting: bool = False  # 是否退市日
    last_price: Decimal | None = None  # 退市日最后成交价


@dataclass
class MarketRule:
    """市场规则。"""

    market: str  # SH/SZ/BJ
    limit_ratio: Decimal  # 涨跌停比例
    commission_rate: Decimal  # 佣金率
    min_commission: Decimal  # 最低佣金
    stamp_tax_rate: Decimal  # 印花税率
    transfer_fee_rate: Decimal  # 过户费率
    first_day_no_limit: bool  # 首日无涨跌停


class Matcher:
    """撮合器。"""

    def __init__(
        self,
        deal_timing: DealTiming = DealTiming.T1_OPEN,
        participation_rate_cap: Decimal = Decimal("0.1"),  # 参与率上限 10%
    ):
        self.deal_timing = deal_timing
        self.participation_rate_cap = participation_rate_cap
        self.market_rules: dict[str, MarketRule] = {}

    def register_market_rule(self, rule: MarketRule) -> None:
        """注册市场规则。"""
        self.market_rules[rule.market] = rule

    def get_market_rule(self, symbol: str, trade_date: date | None = None) -> MarketRule:
        """获取市场规则；trade_date 供按制度时间表解析的子类使用。"""
        # 根据 symbol 判断市场
        if symbol.endswith(".SH"):
            return self.market_rules["SH"]
        elif symbol.endswith(".SZ"):
            return self.market_rules["SZ"]
        elif symbol.endswith(".BJ"):
            return self.market_rules["BJ"]
        else:
            raise ValueError(f"Unknown market for symbol: {symbol}")

    def calculate_limit_price(
        self,
        pre_close: Decimal,
        market_rule: MarketRule,
    ) -> tuple[Decimal, Decimal]:
        """计算涨跌停价。

        Returns:
            (limit_up_price, limit_down_price)
        """
        ratio = market_rule.limit_ratio

        # 涨停价 = 前收 × (1 + 比例)，四舍五入到分
        limit_up = (pre_close * (1 + ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # 跌停价 = 前收 × (1 - 比例)，四舍五入到分
        limit_down = (pre_close * (1 - ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        return limit_up, limit_down

    def can_trade(
        self,
        order: Order,
        bar: BarData,
        market_rule: MarketRule,
        fill_base: Decimal | None = None,
    ) -> tuple[bool, str]:
        """检查是否可以成交。

        Returns:
            (can_trade, reason)
        """
        # 停牌不可成交
        if bar.is_suspended:
            return False, "suspended"

        # 退市日特殊处理
        if bar.is_delisting:
            return True, "delisting"

        # 计算涨跌停价
        limit_up, limit_down = self.calculate_limit_price(bar.pre_close, market_rule)

        # 涨停买不进
        reference = fill_base
        if reference is None:
            reference = bar.open if self.deal_timing == DealTiming.T1_OPEN else bar.close
        if order.side == OrderSide.BUY and reference >= limit_up:
            return False, "limit_up"

        # 跌停卖不出
        if order.side == OrderSide.SELL and reference <= limit_down:
            return False, "limit_down"

        return True, "ok"

    def calculate_fill_quantity(
        self,
        order: Order,
        bar: BarData,
    ) -> int:
        """计算成交数量（考虑参与率上限）。"""
        # 部分成交 = min(订单量, bar成交量 × 参与率上限)
        max_fill = int(bar.volume * self.participation_rate_cap)
        remaining = order.quantity - order.filled_quantity
        return min(remaining, max_fill)

    def calculate_fill_price(
        self,
        order: Order,
        bar: BarData,
        fill_base: Decimal | None = None,
    ) -> Decimal:
        """计算成交价格。

        `fill_base` 供止损/止盈等触发单使用：成交价以触发价为基准，
        仍在子类里叠加滑点与冲击成本。
        """
        if fill_base is not None:
            return fill_base
        if self.deal_timing == DealTiming.T1_OPEN:
            # T+1 开盘价成交（这里简化为当前 bar 开盘价）
            return bar.open
        else:
            # 当前 bar 收盘价
            return bar.close

    def match(
        self,
        order: Order,
        bar: BarData,
        *,
        fill_base: Decimal | None = None,
    ) -> Order:
        """撮合订单。"""
        market_rule = self.get_market_rule(order.symbol, bar.trade_date)

        # 退市日强平
        if bar.is_delisting and bar.last_price is not None:
            order.status = OrderStatus.FILLED
            order.filled_quantity = order.quantity
            order.filled_price = bar.last_price
            order.deal_date = bar.trade_date
            return order

        # 检查是否可以成交
        can_trade, reason = self.can_trade(order, bar, market_rule, fill_base)

        if not can_trade:
            if reason == "limit_up" or reason == "limit_down":
                # 涨跌停顺延
                order.status = OrderStatus.DEFERRED
                order.defer_count += 1
            else:
                # 停牌拒绝
                order.status = OrderStatus.REJECTED
            return order

        # 计算成交数量和价格
        fill_qty = self.calculate_fill_quantity(order, bar)
        fill_price = self.calculate_fill_price(order, bar, fill_base)
        if order.price is not None and (
            (order.side == OrderSide.BUY and fill_price > order.price)
            or (order.side == OrderSide.SELL and fill_price < order.price)
        ):
            order.status = OrderStatus.DEFERRED
            order.defer_count += 1
            return order

        # 更新订单状态
        order.filled_quantity += fill_qty
        order.filled_price = fill_price
        order.deal_date = bar.trade_date

        if order.filled_quantity >= order.quantity:
            order.status = OrderStatus.FILLED
        elif order.filled_quantity > 0:
            order.status = OrderStatus.PARTIAL
        else:
            order.status = OrderStatus.PENDING

        return order

    def match_orders(
        self,
        orders: list[Order],
        bars: pd.DataFrame,
    ) -> list[Order]:
        """批量撮合订单。

        Args:
            orders: 订单列表
            bars: Bar 数据 DataFrame (trade_date, symbol, open, high, low, close, volume, ...)

        Returns:
            撮合后的订单列表
        """
        results = []

        for order in orders:
            # 找到对应的 bar
            order_bars = cast(pd.DataFrame, bars[bars["symbol"] == order.symbol])

            if order_bars.empty:
                order.status = OrderStatus.REJECTED
                results.append(order)
                continue

            # 按日期排序
            order_bars = order_bars.sort_values("trade_date")

            # 撮合
            previous_volume = 0
            previous_close = None
            for bar_row in cast(list[dict[str, Any]], order_bars.to_dict("records")):
                timestamp = pd.Timestamp(bar_row["trade_date"])
                if timestamp is pd.NaT:
                    raise ValueError("Missing trade date")
                day = cast(date, timestamp.date())
                next_open = self.deal_timing == DealTiming.T1_OPEN
                volume = int(bar_row["volume"])
                liquidity = previous_volume if next_open else volume
                pre_close = bar_row.get("pre_close")
                if cast(bool, pd.isna(pre_close)):
                    pre_close = previous_close or bar_row["open"]
                previous_volume = volume
                previous_close = bar_row["close"]
                if order.order_date and (
                    day < order.order_date or (next_open and day == order.order_date)
                ):
                    continue
                bar = BarData(
                    trade_date=day,
                    symbol=bar_row["symbol"],
                    open=Decimal(str(bar_row["open"])),
                    high=Decimal(str(bar_row["high"])),
                    low=Decimal(str(bar_row["low"])),
                    close=Decimal(str(bar_row["close"])),
                    volume=liquidity,
                    pre_close=Decimal(str(pre_close)),
                    is_suspended=bool(bar_row.get("is_suspended", False)),
                    is_delisting=bool(bar_row.get("is_delisting", False)),
                    last_price=(
                        Decimal(str(bar_row["last_price"]))
                        if cast(bool, pd.notna(bar_row.get("last_price")))
                        else None
                    ),
                )

                order = self.match(order, bar)

                if order.status in [OrderStatus.FILLED, OrderStatus.REJECTED]:
                    break

            results.append(order)

        return results
