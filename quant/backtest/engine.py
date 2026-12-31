"""回测事件循环引擎。

规格：详细设计 §8.1
- 按交易日推进
- 加载当前及历史 bar（禁未来数据）
- 策略信号 → 订单 → 撮合 → 账户/现金/持仓更新 → 记录成交
- 回测期间零外部数据访问
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast

import pandas as pd

from quant.account import Account
from quant.fees import FeeCalculator
from quant.matcher import BarData, DealTiming, Matcher, Order, OrderStatus


class Strategy(Protocol):
    """策略协议。"""

    def generate_signals(
        self,
        trade_date: date,
        bars: pd.DataFrame,
        account: Account,
    ) -> list[Order]:
        """生成交易信号。"""
        ...


@dataclass
class TradeRecord:
    """成交记录。"""

    trade_date: date
    order_id: str
    symbol: str
    side: str
    quantity: int
    price: Decimal
    fee: Decimal
    commission: Decimal
    stamp_tax: Decimal
    transfer_fee: Decimal


@dataclass
class BacktestResult:
    """回测结果。"""

    strategy_name: str
    start_date: date
    end_date: date
    initial_cash: Decimal
    final_cash: Decimal
    nav_curve: pd.Series  # 净值曲线
    trades: list[TradeRecord] = field(default_factory=list)
    daily_returns: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转换为字典。"""
        # 将 Timestamp 索引转换为字符串
        nav_curve_dict = {str(k): v for k, v in self.nav_curve.to_dict().items()}

        return {
            "strategy_name": self.strategy_name,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "initial_cash": str(self.initial_cash),
            "final_cash": str(self.final_cash),
            "nav_curve": nav_curve_dict,
            "trades": [
                {
                    "trade_date": t.trade_date.isoformat(),
                    "order_id": t.order_id,
                    "symbol": t.symbol,
                    "side": t.side,
                    "quantity": t.quantity,
                    "price": str(t.price),
                    "fee": str(t.fee),
                    "commission": str(t.commission),
                    "stamp_tax": str(t.stamp_tax),
                    "transfer_fee": str(t.transfer_fee),
                }
                for t in self.trades
            ],
            "metrics": self.metrics,
        }

    def to_json(self) -> str:
        """转换为 JSON。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


class BacktestEngine:
    """回测引擎。"""

    def __init__(
        self,
        strategy: Strategy,
        initial_cash: Decimal = Decimal("1000000"),
        matcher: Matcher | None = None,
        fee_calculator: FeeCalculator | None = None,
    ):
        self.strategy = strategy
        self.initial_cash = initial_cash
        self.matcher = matcher or Matcher()
        self.fee_calculator = fee_calculator or FeeCalculator()
        self.account = Account(account_id="backtest", cash=initial_cash)
        self.trades: list[TradeRecord] = []
        self.nav_history: list[tuple[date, Decimal]] = []

    def run(
        self,
        bars_data: pd.DataFrame,
        start_date: date,
        end_date: date,
    ) -> BacktestResult:
        """运行回测。

        Args:
            bars_data: Bar 数据 DataFrame (trade_date, symbol, open, high, low, close, volume, ...)
            start_date: 开始日期
            end_date: 结束日期

        Returns:
            BacktestResult
        """
        # 过滤日期范围
        # 转换日期类型以匹配
        frame: pd.DataFrame = bars_data.copy()
        if hasattr(frame["trade_date"], "dt"):
            frame["trade_date"] = frame["trade_date"].dt.date

        frame = cast(
            pd.DataFrame,
            frame[(frame["trade_date"] >= start_date) & (frame["trade_date"] <= end_date)],
        ).copy()

        # 按日期排序
        frame = cast(pd.DataFrame, frame.sort_values("trade_date"))

        account = Account(account_id="backtest", cash=self.initial_cash)
        trades: list[TradeRecord] = []
        nav_history: list[tuple[date, Decimal]] = []
        strategy = deepcopy(self.strategy)
        pending: list[Order] = []
        next_open = self.matcher.deal_timing == DealTiming.T1_OPEN
        previous: dict[str, tuple[Decimal, int]] = {}
        end = 0
        columns = ["symbol", "close", "volume"]
        for day, current_bars in frame.groupby("trade_date", sort=False):
            trade_date = cast(date, day)
            account.update_date(trade_date)
            end += len(current_bars)
            history = frame.iloc[:end]
            orders = (
                pending if next_open else strategy.generate_signals(trade_date, history, account)
            )

            # 撮合订单
            for order in orders:
                # 找到对应的 bar
                bar_rows = current_bars[current_bars["symbol"] == order.symbol]
                if bar_rows.empty:
                    continue

                bar_row = bar_rows.iloc[0]
                last_close, last_volume = previous.get(
                    order.symbol, (Decimal(str(bar_row["open"])), 0)
                )
                pre_close = bar_row.get("pre_close")
                bar = BarData(
                    trade_date=trade_date,
                    symbol=bar_row["symbol"],
                    open=Decimal(str(bar_row["open"])),
                    high=Decimal(str(bar_row["high"])),
                    low=Decimal(str(bar_row["low"])),
                    close=Decimal(str(bar_row["close"])),
                    volume=last_volume if next_open else int(bar_row["volume"]),
                    pre_close=Decimal(str(pre_close)) if pd.notna(pre_close) else last_close,
                    is_suspended=bool(bar_row.get("is_suspended", False)),
                    is_delisting=bool(bar_row.get("is_delisting", False)),
                    last_price=(
                        Decimal(str(bar_row["last_price"]))
                        if pd.notna(bar_row.get("last_price"))
                        else None
                    ),
                )

                # 撮合
                filled_order = self.matcher.match(order, bar)

                # 计算费用
                if filled_order.status in [OrderStatus.FILLED, OrderStatus.PARTIAL]:
                    fee_breakdown = self.fee_calculator.calculate_fee_for_order(
                        filled_order,
                        filled_order.filled_price or bar.close,
                        filled_order.filled_quantity,
                    )

                    # 更新账户（可能被 T+1 校验拒绝）
                    account.process_order(filled_order, fee_breakdown.total)

                    if filled_order.status not in [
                        OrderStatus.FILLED,
                        OrderStatus.PARTIAL,
                    ]:
                        continue

                    # 记录成交
                    trades.append(
                        TradeRecord(
                            trade_date=trade_date,
                            order_id=filled_order.order_id,
                            symbol=filled_order.symbol,
                            side=filled_order.side.value,
                            quantity=filled_order.filled_quantity,
                            price=filled_order.filled_price or bar.close,
                            fee=fee_breakdown.total,
                            commission=fee_breakdown.commission,
                            stamp_tax=fee_breakdown.stamp_tax,
                            transfer_fee=fee_breakdown.transfer_fee,
                        )
                    )

            # 记录净值
            previous = {}
            for symbol, close, volume in current_bars[columns].itertuples(index=False, name=None):
                if pd.notna(close) and close > 0:
                    previous[symbol] = (Decimal(str(close)), int(volume) if pd.notna(volume) else 0)
            prices = {symbol: data[0] for symbol, data in previous.items()}
            nav = account.get_total_value(prices)
            nav_history.append((trade_date, nav))
            if next_open:
                pending = strategy.generate_signals(trade_date, history, account)

        # 构建结果
        nav_series = pd.Series(
            [float(nav) for _, nav in nav_history],
            index=pd.DatetimeIndex([dt for dt, _ in nav_history]),
            name="nav",
        )

        daily_returns = nav_series.pct_change().fillna(0)

        result = BacktestResult(
            strategy_name=self.strategy.__class__.__name__,
            start_date=start_date,
            end_date=end_date,
            initial_cash=self.initial_cash,
            final_cash=nav_series.iloc[-1] if len(nav_series) > 0 else self.initial_cash,
            nav_curve=nav_series / float(self.initial_cash),  # 归一化
            trades=trades,
            daily_returns=daily_returns,
        )

        self.account = account
        self.trades = trades
        self.nav_history = nav_history
        return result

    def save_result(self, result: BacktestResult, output_path: Path) -> None:
        """保存回测结果。"""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(result.to_json())
