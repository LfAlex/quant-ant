"""票 16 测试：撮合器 + 账户 + 费用。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd

from quant.account import Account
from quant.fees import create_default_fee_calculator
from quant.matcher import (
    BarData,
    DealTiming,
    MarketRule,
    Matcher,
    Order,
    OrderSide,
    OrderStatus,
)


def _make_market_rule(
    market: str = "SH",
    limit_ratio: str = "0.10",
) -> MarketRule:
    """创建市场规则。"""
    return MarketRule(
        market=market,
        limit_ratio=Decimal(limit_ratio),
        commission_rate=Decimal("0.0003"),
        min_commission=Decimal("5"),
        stamp_tax_rate=Decimal("0.001"),
        transfer_fee_rate=Decimal("0.00002") if market == "SH" else Decimal("0"),
        first_day_no_limit=True,
    )


def _make_bar(
    trade_date: date = date(2024, 1, 15),
    symbol: str = "600000.SH",
    open: str = "10.00",
    high: str = "10.50",
    low: str = "9.80",
    close: str = "10.20",
    volume: int = 1000000,
    pre_close: str = "10.00",
    is_suspended: bool = False,
    is_delisting: bool = False,
    last_price: str | None = None,
) -> BarData:
    """创建 Bar 数据。"""
    return BarData(
        trade_date=trade_date,
        symbol=symbol,
        open=Decimal(open),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=volume,
        pre_close=Decimal(pre_close),
        is_suspended=is_suspended,
        is_delisting=is_delisting,
        last_price=Decimal(last_price) if last_price else None,
    )


def _make_order(
    order_id: str = "order_1",
    symbol: str = "600000.SH",
    side: OrderSide = OrderSide.BUY,
    quantity: int = 1000,
    price: str | None = None,
    order_date: date = date(2024, 1, 15),
) -> Order:
    """创建订单。"""
    return Order(
        order_id=order_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=Decimal(price) if price else None,
        order_date=order_date,
    )


# ---- 涨跌停价计算 ----


def test_limit_price_calculation_sh():
    """沪市涨跌停价计算（10%）。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    pre_close = Decimal("10.00")
    rule = matcher.get_market_rule("600000.SH")
    limit_up, limit_down = matcher.calculate_limit_price(pre_close, rule)

    assert limit_up == Decimal("11.00")
    assert limit_down == Decimal("9.00")


def test_limit_price_calculation_sz():
    """深市涨跌停价计算（10%）。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SZ", "0.10"))

    pre_close = Decimal("10.00")
    rule = matcher.get_market_rule("000001.SZ")
    limit_up, limit_down = matcher.calculate_limit_price(pre_close, rule)

    assert limit_up == Decimal("11.00")
    assert limit_down == Decimal("9.00")


def test_limit_price_calculation_bj():
    """北交所涨跌停价计算（30%）。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("BJ", "0.30"))

    pre_close = Decimal("10.00")
    rule = matcher.get_market_rule("430047.BJ")
    limit_up, limit_down = matcher.calculate_limit_price(pre_close, rule)

    assert limit_up == Decimal("13.00")
    assert limit_down == Decimal("7.00")


def test_limit_price_rounding():
    """涨跌停价四舍五入到分。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    # 9.87 × 1.1 = 10.857 → 10.86
    pre_close = Decimal("9.87")
    rule = matcher.get_market_rule("600000.SH")
    limit_up, _ = matcher.calculate_limit_price(pre_close, rule)

    assert limit_up == Decimal("10.86")


# ---- 涨停买不进 / 跌停卖不出 ----


def test_limit_up_buy_deferred():
    """涨停买单顺延。"""
    matcher = Matcher(deal_timing=DealTiming.CURRENT_BAR)
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(side=OrderSide.BUY, quantity=1000)
    bar = _make_bar(close="11.00", pre_close="10.00")  # 涨停

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.DEFERRED
    assert result.defer_count == 1


def test_limit_down_sell_deferred():
    """跌停卖单顺延。"""
    matcher = Matcher(deal_timing=DealTiming.CURRENT_BAR)
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(side=OrderSide.SELL, quantity=1000)
    bar = _make_bar(close="9.00", pre_close="10.00")  # 跌停

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.DEFERRED
    assert result.defer_count == 1


def test_limit_up_sell_allowed():
    """涨停可以卖出。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(side=OrderSide.SELL, quantity=1000)
    bar = _make_bar(close="11.00", pre_close="10.00", volume=1000000)  # 涨停

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.FILLED


def test_limit_down_buy_allowed():
    """跌停可以买入。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(side=OrderSide.BUY, quantity=1000)
    bar = _make_bar(close="9.00", pre_close="10.00", volume=1000000)  # 跌停

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.FILLED


# ---- 停牌 / 退市 ----


def test_suspended_order_rejected():
    """停牌日订单拒绝。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(quantity=1000)
    bar = _make_bar(is_suspended=True)

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.REJECTED


def test_delisting_forced_liquidation():
    """退市日强平。"""
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(side=OrderSide.SELL, quantity=1000)
    bar = _make_bar(is_delisting=True, last_price="0.50")

    result = matcher.match(order, bar)

    assert result.status == OrderStatus.FILLED
    assert result.filled_price == Decimal("0.50")
    assert result.filled_quantity == 1000


# ---- T+1 校验 ----


def test_t1_violation_sell_rejected():
    """T+1：当日买入当日卖出被拒绝。"""
    account = Account(account_id="test_account")
    account.update_date(date(2024, 1, 15))

    # 买入
    buy_order = _make_order(side=OrderSide.BUY, quantity=1000)
    buy_order.status = OrderStatus.FILLED
    buy_order.filled_quantity = 1000
    buy_order.filled_price = Decimal("10.00")
    account.process_buy(buy_order)

    # 当日卖出
    sell_order = _make_order(side=OrderSide.SELL, quantity=1000)
    can_sell, reason = account.can_sell(sell_order)

    assert not can_sell
    assert reason == "T+1_violation"


def test_t1_next_day_sell_allowed():
    """T+1：次日可以卖出。"""
    account = Account(account_id="test_account")

    # 第一天买入
    account.update_date(date(2024, 1, 15))
    buy_order = _make_order(side=OrderSide.BUY, quantity=1000)
    buy_order.status = OrderStatus.FILLED
    buy_order.filled_quantity = 1000
    buy_order.filled_price = Decimal("10.00")
    account.process_buy(buy_order)

    # 第二天卖出
    account.update_date(date(2024, 1, 16))
    sell_order = _make_order(side=OrderSide.SELL, quantity=1000)
    can_sell, reason = account.can_sell(sell_order)

    assert can_sell
    assert reason == "ok"


# ---- 费用计算 ----


def test_commission_minimum_5_yuan():
    """最低佣金 5 元。"""
    calculator = create_default_fee_calculator()

    # 小额交易：1000 × 10 = 10000 元
    # 佣金 = 10000 × 0.0003 = 3 元 < 5 元
    fee = calculator.calculate_fee(
        symbol="600000.SH",
        side=OrderSide.BUY,
        price=Decimal("10.00"),
        quantity=1000,
    )

    assert fee.commission == Decimal("5")


def test_stamp_tax_seller_only():
    """印花税仅卖方。"""
    calculator = create_default_fee_calculator()

    # 买入：无印花税
    fee_buy = calculator.calculate_fee(
        symbol="600000.SH",
        side=OrderSide.BUY,
        price=Decimal("10.00"),
        quantity=10000,
    )
    assert fee_buy.stamp_tax == Decimal("0")

    # 卖出：有印花税
    fee_sell = calculator.calculate_fee(
        symbol="600000.SH",
        side=OrderSide.SELL,
        price=Decimal("10.00"),
        quantity=10000,
    )
    assert fee_sell.stamp_tax > Decimal("0")


def test_transfer_fee_shanghai_only():
    """过户费仅沪市。"""
    calculator = create_default_fee_calculator()

    # 沪市：有过户费
    fee_sh = calculator.calculate_fee(
        symbol="600000.SH",
        side=OrderSide.BUY,
        price=Decimal("10.00"),
        quantity=10000,
    )
    assert fee_sh.transfer_fee > Decimal("0")

    # 深市：无过户费
    fee_sz = calculator.calculate_fee(
        symbol="000001.SZ",
        side=OrderSide.BUY,
        price=Decimal("10.00"),
        quantity=10000,
    )
    assert fee_sz.transfer_fee == Decimal("0")


# ---- 部分成交 ----


def test_partial_fill_participation_rate():
    """部分成交：参与率上限。"""
    matcher = Matcher(participation_rate_cap=Decimal("0.1"))  # 10%
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(quantity=10000)
    bar = _make_bar(volume=50000)  # 成交量 50000

    # 最大成交 = 50000 × 10% = 5000
    result = matcher.match(order, bar)

    assert result.status == OrderStatus.PARTIAL
    assert result.filled_quantity == 5000


def test_partial_fill_order_quantity_limit():
    """部分成交：订单数量限制。"""
    matcher = Matcher(participation_rate_cap=Decimal("0.1"))
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(quantity=3000)
    bar = _make_bar(volume=50000)  # 最大可成交 5000

    # 订单只有 3000，全部成交
    result = matcher.match(order, bar)

    assert result.status == OrderStatus.FILLED
    assert result.filled_quantity == 3000


# ---- 成交时点 ----


def test_deal_timing_t1_open():
    """T+1 开盘价成交。"""
    matcher = Matcher(deal_timing=DealTiming.T1_OPEN)
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(quantity=1000)
    bar = _make_bar(open="10.50", close="10.20")

    result = matcher.match(order, bar)

    assert result.filled_price == Decimal("10.50")


def test_deal_timing_current_bar():
    """当前 bar 收盘价成交。"""
    matcher = Matcher(deal_timing=DealTiming.CURRENT_BAR)
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))

    order = _make_order(quantity=1000)
    bar = _make_bar(open="10.50", close="10.20")

    result = matcher.match(order, bar)

    assert result.filled_price == Decimal("10.20")


# ---- 综合测试 ----


def test_full_trade_flow():
    """完整交易流程。"""
    # 初始化
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule("SH", "0.10"))
    calculator = create_default_fee_calculator()
    account = Account(account_id="test_account", cash=Decimal("1000000"))

    # 第一天：买入
    account.update_date(date(2024, 1, 15))
    buy_order = _make_order(side=OrderSide.BUY, quantity=1000)
    bar = _make_bar(volume=1000000)
    buy_result = matcher.match(buy_order, bar)

    fee = calculator.calculate_fee_for_order(
        buy_order,
        buy_result.filled_price or Decimal("10.20"),
        buy_result.filled_quantity,
    )
    account.process_order(buy_order, fee.total)

    assert buy_result.status == OrderStatus.FILLED
    assert account.positions["600000.SH"].quantity == 1000

    # 第二天：卖出
    account.update_date(date(2024, 1, 16))
    sell_order = _make_order(side=OrderSide.SELL, quantity=1000)
    sell_result = matcher.match(sell_order, bar)

    fee = calculator.calculate_fee_for_order(
        sell_order,
        sell_result.filled_price or Decimal("10.20"),
        sell_result.filled_quantity,
    )
    account.process_order(sell_order, fee.total)

    assert sell_result.status == OrderStatus.FILLED
    assert account.positions["600000.SH"].quantity == 0


def test_open_limits_ignore_close_and_respect_order_price():
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule())
    for side, blocked, limit in [(OrderSide.BUY, "11", "9"), (OrderSide.SELL, "9", "11")]:
        bar = _make_bar(open="10", close=blocked)
        assert matcher.match(_make_order(side=side), bar).status == OrderStatus.FILLED
        deferred = matcher.match(_make_order(side=side, price=limit), bar)
        assert deferred.status == OrderStatus.DEFERRED
        assert deferred.filled_quantity == 0 and deferred.deal_date is None
        bar = _make_bar(open=blocked, close="10")
        assert matcher.match(_make_order(side=side), bar).status == OrderStatus.DEFERRED


def test_add_then_sell_old_position_and_carry_missing_mark():
    account = Account("test", cash=Decimal(5000))
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule())
    symbol = "600000.SH"
    for day in (15, 16):
        account.update_date(date(2024, 1, day))
        bar = _make_bar(trade_date=account.current_date, open="10")
        account.process_order(matcher.match(_make_order(quantity=100), bar))
    sell = matcher.match(_make_order(side=OrderSide.SELL, quantity=100), bar)
    account.process_order(sell)
    assert account.positions[symbol].quantity == 100
    assert not account.can_sell(sell)[0]
    assert account.get_total_value({symbol: Decimal(11)}) == 5100
    assert account.get_total_value({}) == 5100
    assert account.get_portfolio_summary({})["positions"][symbol]["market_value"] == 1100


def test_trigger_cannot_sell_at_lower_limit():
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule())
    order = _make_order(side=OrderSide.SELL)
    bar = _make_bar(open="9.5", low="9", close="9.2")
    assert matcher.match(order, bar, fill_base=Decimal(9)).status == OrderStatus.DEFERRED


def test_batch_matching_uses_prior_liquidity_and_order_date():
    matcher = Matcher()
    matcher.register_market_rule(_make_market_rule())
    bars = pd.DataFrame(
        [
            vars(_make_bar(trade_date=date(2024, 1, day), open=price, volume=volume))
            for day, price, volume in [(12, "10", 5000), (15, "10", 10000), (16, "10.5", 1)]
        ]
    )
    result = matcher.match_orders([_make_order()], bars)[0]
    assert result.deal_date == date(2024, 1, 16)
    assert result.filled_quantity == 1000
    assert result.filled_price == Decimal("10.5")
