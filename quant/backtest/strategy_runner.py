"""配置化策略回测适配器：ConfigurableStrategy 信号 → 撮合/账户 → 净值与绩效。

验证九条（票 21）的统一回测底座：
- 信号按日/周/月调度；T1_open 在次一交易日开盘成交，current_bar 当日收盘成交
- 撮合沿用 Matcher 的涨跌停/停牌/部分成交/T+1 语义
- 佣金、印花税、滑点、参与率上限均可配，容量扫描直接调整参与率
- 回测期间只读取传入的 bar，不访问外部数据
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast

import numpy as np
import pandas as pd

from quant.account import Account
from quant.backtest.performance import PerformanceCalculator, PerformanceMetrics
from quant.fees import FeeCalculator
from quant.matcher import (
    BarData,
    DealTiming,
    MarketRule,
    Matcher,
    Order,
    OrderSide,
    OrderStatus,
)
from quant.strategy.engine import ConfigurableStrategy, Signal

REBALANCE_FREQUENCIES = ("daily", "weekly", "monthly")
FILL_FEASIBILITY = "unverified"
FILL_FEASIBILITY_NOTE = "日频回测不验证盘口成交可行性，真实成交需订单簿回放"
_DEAL_TIMINGS = {
    "T1_open": DealTiming.T1_OPEN,
    "current_bar": DealTiming.CURRENT_BAR,
}
_GROWTH_PREFIXES = ("300", "301", "688", "689")


def _to_date(value: date | pd.Timestamp | str) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    return cast(date, pd.Timestamp(value).date())


def _dec(value: float | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True)
class StrategyRunSettings:
    """单次回测参数。"""

    start: date
    end: date
    initial_cash: float = 1_000_000.0
    lot_size: int = 100
    fee: float = 0.0003
    stamp: float = 0.0005
    slippage: float = 0.001
    participation_cap: float = 0.1
    deal: Literal["T1_open", "current_bar"] = "T1_open"
    impact_coef: float = 0.05
    max_impact: float = 0.02
    risk_free_rate: float = 0.03

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"回测开始日 {self.start} 晚于结束日 {self.end}")
        if self.initial_cash <= 0:
            raise ValueError("initial_cash 必须为正")
        if self.lot_size <= 0:
            raise ValueError("lot_size 必须为正")
        for name in ("fee", "stamp", "slippage", "impact_coef", "max_impact"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 不能为负")
        if not 0 < self.participation_cap <= 1:
            raise ValueError("participation_cap 必须在 (0, 1] 内")
        if self.deal not in _DEAL_TIMINGS:
            raise ValueError(f"未知成交时点 {self.deal!r}，可选 {list(_DEAL_TIMINGS)}")

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        start: date | None = None,
        end: date | None = None,
        **overrides: Any,
    ) -> StrategyRunSettings:
        """以策略配置的回测参数为基线，允许覆盖日期、成本与成交时点。"""
        bt = config.backtest
        params: dict[str, Any] = {
            "start": start or bt.start,
            "end": end or bt.end,
            "initial_cash": bt.initial_cash,
            "fee": bt.fee,
            "stamp": bt.stamp,
            "slippage": bt.slippage,
            "participation_cap": bt.participation_cap,
            "deal": bt.deal,
        }
        params.update(overrides)
        return cls(**params)


class ChinaMarketMatcher(Matcher):
    """按代码识别板块涨跌停比例，并叠加滑点/冲击成本。"""

    def __init__(
        self,
        *,
        deal_timing: DealTiming,
        participation_rate_cap: Decimal,
        fee: float,
        stamp: float,
        slippage: float,
        impact_coef: float,
        max_impact: float,
    ) -> None:
        super().__init__(deal_timing=deal_timing, participation_rate_cap=participation_rate_cap)
        self.slippage = slippage
        self.impact_coef = impact_coef
        self.max_impact = max_impact
        self._rules = {
            "SH": _market_rule("SH", fee, stamp, limit="0.10", transfer="0.00002"),
            "SZ": _market_rule("SZ", fee, stamp, limit="0.10", transfer="0"),
            "SH_GROWTH": _market_rule("SH", fee, stamp, limit="0.20", transfer="0.00002"),
            "SZ_GROWTH": _market_rule("SZ", fee, stamp, limit="0.20", transfer="0"),
            "BJ": _market_rule("BJ", fee, stamp, limit="0.30", transfer="0"),
        }

    def get_market_rule(self, symbol: str) -> MarketRule:
        code, _, suffix = symbol.partition(".")
        if suffix == "BJ":
            return self._rules["BJ"]
        if code.startswith(_GROWTH_PREFIXES):
            return self._rules["SH_GROWTH" if suffix == "SH" else "SZ_GROWTH"]
        return self._rules.get(suffix, self._rules["SH"])

    def calculate_fill_price(self, order: Order, bar: BarData) -> Decimal:
        base = super().calculate_fill_price(order, bar)
        participation = order.quantity / max(bar.volume, 1)
        impact = min(self.slippage + self.impact_coef * participation, self.max_impact)
        multiplier = (
            Decimal(str(1.0 + impact))
            if order.side == OrderSide.BUY
            else Decimal(str(1.0 - impact))
        )
        return (base * multiplier).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _market_rule(
    market: str,
    fee: float,
    stamp: float,
    *,
    limit: str,
    transfer: str,
) -> MarketRule:
    return MarketRule(
        market=market,
        limit_ratio=Decimal(limit),
        commission_rate=Decimal(str(fee)),
        min_commission=Decimal("5"),
        stamp_tax_rate=Decimal(str(stamp)),
        transfer_fee_rate=Decimal(transfer),
        first_day_no_limit=True,
    )


def prepare_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """标准化 bar：日期归一、补齐 high/low/pre_close、识别停牌。"""
    if bars is None or bars.empty:
        raise ValueError("bars 为空")
    df = bars.copy()
    if "trade_date" not in df.columns:
        if "date" in df.columns:
            df = df.rename(columns={"date": "trade_date"})
        else:
            raise ValueError("bars 缺少 trade_date/date 列")
    missing = {"trade_date", "symbol", "open", "close"} - set(df.columns)
    if missing:
        raise ValueError(f"bars 缺少列 {sorted(missing)}")

    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.normalize()
    df["symbol"] = df["symbol"].astype(str)
    for column in ("open", "close", "volume"):
        df[column] = pd.to_numeric(df[column], errors="coerce")
    if "high" not in df.columns:
        df["high"] = df[["open", "close"]].max(axis=1)
    else:
        df["high"] = pd.to_numeric(df["high"], errors="coerce")
    if "low" not in df.columns:
        df["low"] = df[["open", "close"]].min(axis=1)
    else:
        df["low"] = pd.to_numeric(df["low"], errors="coerce")
    if "pre_close" not in df.columns:
        df["pre_close"] = df.groupby("symbol", sort=False)["close"].shift(1)
    df["pre_close"] = pd.to_numeric(df["pre_close"], errors="coerce")
    df["pre_close"] = df["pre_close"].fillna(df["close"])

    if "is_suspended" in df.columns:
        suspended = cast(pd.Series, df["is_suspended"]).fillna(False).astype(bool)
    elif "tradestatus" in df.columns:
        status = cast(pd.Series, pd.to_numeric(df["tradestatus"], errors="coerce"))
        suspended = status.fillna(1).eq(0)
    else:
        suspended = pd.Series(False, index=df.index)
    df["_suspended"] = suspended | df["volume"].fillna(0).le(0)

    if "is_delisting" not in df.columns:
        df["is_delisting"] = False
    df["is_delisting"] = df["is_delisting"].fillna(False).astype(bool)
    if "last_price" not in df.columns:
        df["last_price"] = np.nan
    df["last_price"] = pd.to_numeric(df["last_price"], errors="coerce")

    df = df.sort_values(["trade_date", "symbol"]).reset_index(drop=True)
    return cast(
        pd.DataFrame,
        df.drop_duplicates(subset=["trade_date", "symbol"], keep="last"),
    )


def _normalize_index(values: Any) -> pd.DatetimeIndex:
    return cast(
        pd.DatetimeIndex,
        cast(Any, pd.DatetimeIndex(pd.to_datetime(values))).normalize(),
    )


def normalize_benchmark(
    benchmark: pd.Series | pd.DataFrame,
    index: pd.DatetimeIndex | None = None,
) -> pd.Series:
    """标准化基准价格序列，并可对齐到给定交易日。"""
    if isinstance(benchmark, pd.Series):
        series = cast(pd.Series, pd.to_numeric(benchmark.copy(), errors="coerce"))
        idx = _normalize_index(series.index)
        series.index = idx
        series = cast(pd.Series, series[~idx.duplicated(keep="last")]).sort_index()
    else:
        df = benchmark.copy()
        if "trade_date" not in df.columns and "date" in df.columns:
            df = df.rename(columns={"date": "trade_date"})
        missing = {"trade_date", "close"} - set(df.columns)
        if missing:
            raise ValueError(f"benchmark 缺少列 {sorted(missing)}")
        idx = _normalize_index(df["trade_date"])
        series = pd.Series(
            cast(Any, pd.to_numeric(df["close"], errors="coerce")).to_numpy(),
            index=idx,
            dtype=float,
        )
        unique = ~idx.duplicated(keep="last")
        series = cast(pd.Series, series.loc[unique]).sort_index()
    if series.empty:
        raise ValueError("benchmark 为空")
    series.name = "benchmark"
    if index is not None:
        series = cast(pd.Series, series.reindex(index))
    return cast(pd.Series, series)


@dataclass
class StrategyBacktestResult:
    """一次配置化策略回测的结果。"""

    config_name: str
    config_hash: str
    settings: StrategyRunSettings
    rebalance: str
    nav: pd.Series
    daily_returns: pd.Series
    benchmark_returns: pd.Series
    metrics: PerformanceMetrics
    trades: list[dict[str, Any]]
    fills: int
    blocked: dict[str, int]
    n_signals: int
    n_signal_days: int
    n_rebalances: int
    final_nav: float

    @property
    def start(self) -> date:
        return self.settings.start

    @property
    def end(self) -> date:
        return self.settings.end

    def metrics_dict(self) -> dict[str, Any]:
        data = self.metrics.to_dict()
        data.update(
            {
                "final_nav": self.final_nav,
                "n_trades": len(self.trades),
                "fills": self.fills,
                "blocked": dict(self.blocked),
                "n_signals": self.n_signals,
                "n_signal_days": self.n_signal_days,
                "n_rebalances": self.n_rebalances,
            }
        )
        return {
            key: _finite(value) if isinstance(value, float) else value
            for key, value in data.items()
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_name": self.config_name,
            "config_hash": self.config_hash,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "rebalance": self.rebalance,
            "settings": {
                "initial_cash": self.settings.initial_cash,
                "fee": self.settings.fee,
                "stamp": self.settings.stamp,
                "slippage": self.settings.slippage,
                "participation_cap": self.settings.participation_cap,
                "deal": self.settings.deal,
                "lot_size": self.settings.lot_size,
            },
            "metrics": self.metrics_dict(),
            "nav_points": int(len(self.nav)),
            "fill_feasibility": FILL_FEASIBILITY,
            "fill_feasibility_note": FILL_FEASIBILITY_NOTE,
        }


class BacktestCancelled(Exception):
    """用户在安全边界取消回测。"""


class _Runner:
    """单次回测的事件循环。"""

    def __init__(
        self,
        strategy: ConfigurableStrategy,
        bars: pd.DataFrame,
        benchmark: pd.Series | pd.DataFrame,
        settings: StrategyRunSettings,
        rebalance: str,
        should_cancel: Callable[[], bool] | None = None,
        on_progress: Callable[[int, int, str], None] | None = None,
    ) -> None:
        self.strategy = strategy
        self.settings = settings
        self.rebalance = rebalance
        self.should_cancel = should_cancel
        self.on_progress = on_progress
        self.frame = prepare_bars(bars)
        start_ts = pd.Timestamp(settings.start)
        end_ts = pd.Timestamp(settings.end)
        self.frame = cast(
            pd.DataFrame,
            self.frame[
                (self.frame["trade_date"] >= start_ts) & (self.frame["trade_date"] <= end_ts)
            ],
        )
        if self.frame.empty:
            raise ValueError("区间内无 bar 数据")
        self.trading_days: pd.DatetimeIndex = _normalize_index(
            sorted(self.frame["trade_date"].unique())
        )
        self.open_tbl = self._pivot("open")
        self.close_tbl = self._pivot("close")
        self.high_tbl = self._pivot("high")
        self.low_tbl = self._pivot("low")
        self.volume_tbl = self._pivot("volume")
        self.preclose_tbl = self._pivot("pre_close")
        self.suspended_tbl = self._pivot("_suspended")
        self.delisting_tbl = self._pivot("is_delisting")
        self.last_tbl = self._pivot("last_price")

        self.benchmark = normalize_benchmark(benchmark)
        aligned = self.benchmark.reindex(self.trading_days).ffill()
        self.benchmark_returns = cast(pd.Series, aligned.pct_change(fill_method=None).fillna(0.0))
        self.strategy.set_return_panel(
            cast(pd.DataFrame, self.close_tbl.pct_change(fill_method=None))
        )

        self.account = Account(account_id="validation", cash=Decimal(str(settings.initial_cash)))
        self.fee_calculator = FeeCalculator()
        for market in ("SH", "SZ", "BJ"):
            self.fee_calculator.register_market_rule(
                _market_rule(market, settings.fee, settings.stamp, limit="0.10", transfer="0")
            )
        self.matcher = ChinaMarketMatcher(
            deal_timing=_DEAL_TIMINGS[settings.deal],
            participation_rate_cap=Decimal(str(settings.participation_cap)),
            fee=settings.fee,
            stamp=settings.stamp,
            slippage=settings.slippage,
            impact_coef=settings.impact_coef,
            max_impact=settings.max_impact,
        )

        self.trades: list[dict[str, Any]] = []
        self.blocked: dict[str, int] = {}
        self.last_close: dict[str, float] = {}
        self.nav_values: list[float] = []
        self.nav_index: list[pd.Timestamp] = []
        self.n_signals = 0
        self.n_signal_days = 0
        self.n_rebalances = 0
        self._order_seq = 0
        self._signal_dates_list = self._signal_dates()
        self._progress_total = len(self.trading_days) + len(self._signal_dates_list)
        self._schedule = self._build_schedule()

    # ---- 数据访问 ----

    def _pivot(self, column: str) -> pd.DataFrame:
        return cast(
            pd.DataFrame,
            self.frame.pivot_table(
                index="trade_date", columns="symbol", values=column, aggfunc="last"
            ),
        )

    @staticmethod
    def _lookup(table: pd.DataFrame, ts: pd.Timestamp, symbol: str) -> float | None:
        if symbol not in table.columns or ts not in table.index:
            return None
        value = table.at[ts, symbol]
        if pd.isna(value):
            return None
        return float(value)

    def _bar(self, ts: pd.Timestamp, symbol: str) -> BarData | None:
        open_price = self._lookup(self.open_tbl, ts, symbol)
        close = self._lookup(self.close_tbl, ts, symbol)
        if open_price is None or close is None:
            return None
        high = self._lookup(self.high_tbl, ts, symbol) or max(open_price, close)
        low = self._lookup(self.low_tbl, ts, symbol) or min(open_price, close)
        volume = self._lookup(self.volume_tbl, ts, symbol)
        pre_close = self._lookup(self.preclose_tbl, ts, symbol) or close
        suspended = bool(self._lookup(self.suspended_tbl, ts, symbol))
        delisting = bool(self._lookup(self.delisting_tbl, ts, symbol))
        last_price = self._lookup(self.last_tbl, ts, symbol)
        return BarData(
            trade_date=ts.date(),
            symbol=symbol,
            open=_dec(open_price),
            high=_dec(high),
            low=_dec(low),
            close=_dec(close),
            volume=int(volume or 0),
            pre_close=_dec(pre_close),
            is_suspended=suspended,
            is_delisting=delisting,
            last_price=_dec(last_price) if last_price is not None else None,
        )

    # ---- 调度 ----

    def _signal_dates(self) -> list[date]:
        strategy_days = [
            day
            for day in self.strategy.trade_dates
            if self.settings.start <= day <= self.settings.end
        ]
        if not strategy_days:
            return []
        if self.rebalance == "daily":
            return strategy_days
        series = pd.Series(strategy_days, index=pd.DatetimeIndex(pd.to_datetime(strategy_days)))
        day_index = cast(pd.DatetimeIndex, series.index)
        if self.rebalance == "weekly":
            grouped = series.groupby(day_index.to_period("W")).min()
        else:
            grouped = series.groupby(day_index.to_period("M")).min()
        return sorted(_to_date(value) for value in grouped.to_list())

    def _build_schedule(self) -> dict[pd.Timestamp, list[Signal]]:
        schedule: dict[pd.Timestamp, list[Signal]] = {}
        previous: dict[str, float] = {}
        positions = {ts: i for i, ts in enumerate(self.trading_days)}
        for index, signal_day in enumerate(self._signal_dates_list, start=1):
            if self.should_cancel is not None and self.should_cancel():
                raise BacktestCancelled("用户在信号生成阶段取消回测")
            try:
                signals = self.strategy.generate_signals(signal_day, previous_weights=previous)
            except ValueError:
                continue
            if self.on_progress is not None:
                self.on_progress(index, self._progress_total, f"生成 {signal_day} 信号")
            previous = {signal.symbol: signal.weight for signal in signals}
            self.n_signals += len(signals)
            self.n_signal_days += 1
            signal_ts = pd.Timestamp(signal_day)
            if signal_ts not in positions:
                continue
            if self.settings.deal == "current_bar":
                fill_ts = signal_ts
            else:
                idx = positions[signal_ts] + 1
                if idx >= len(self.trading_days):
                    continue
                fill_ts = cast(pd.Timestamp, self.trading_days[idx])
            schedule.setdefault(cast(pd.Timestamp, fill_ts), []).extend(signals)
        return schedule

    # ---- 执行 ----

    def _record_block(self, reason: str) -> None:
        self.blocked[reason] = self.blocked.get(reason, 0) + 1

    def _place(self, ts: pd.Timestamp, symbol: str, side: OrderSide, quantity: int) -> None:
        if quantity <= 0:
            return
        bar = self._bar(ts, symbol)
        if bar is None:
            self._record_block("missing_bar")
            return
        if bar.is_suspended and not bar.is_delisting:
            self._record_block("suspended")
            return
        self._order_seq += 1
        order = Order(
            order_id=f"{ts.date().isoformat()}-{self._order_seq}-{symbol}",
            symbol=symbol,
            side=side,
            quantity=int(quantity),
            order_date=ts.date(),
        )
        filled = self.matcher.match(order, bar)
        if filled.filled_quantity <= 0:
            if filled.status == OrderStatus.DEFERRED:
                self._record_block("limit")
            elif filled.status == OrderStatus.REJECTED:
                self._record_block("rejected")
            else:
                self._record_block("no_liquidity")
            return
        if filled.status not in (OrderStatus.FILLED, OrderStatus.PARTIAL):
            self._record_block("not_filled")
            return
        fee = self.fee_calculator.calculate_fee_for_order(
            filled, filled.filled_price or bar.close, filled.filled_quantity
        )
        try:
            self.account.process_order(filled, fee.total)
        except ValueError:
            self._record_block("cash")
            return
        if filled.status not in (OrderStatus.FILLED, OrderStatus.PARTIAL):
            self._record_block("t1")
            return
        self.trades.append(
            {
                "trade_date": ts.date().isoformat(),
                "symbol": symbol,
                "side": filled.side.value,
                "quantity": int(filled.filled_quantity),
                "price": float(filled.filled_price or bar.close),
                "fee": float(fee.total),
                "commission": float(fee.commission),
                "stamp_tax": float(fee.stamp_tax),
                "transfer_fee": float(fee.transfer_fee),
            }
        )

    def _rebalance(self, ts: pd.Timestamp, signals: list[Signal]) -> None:
        targets = {signal.symbol: float(signal.weight) for signal in signals}
        price_table = self.close_tbl if self.settings.deal == "current_bar" else self.open_tbl
        reference: dict[str, float] = {}
        for symbol in set(targets) | set(self.account.positions):
            price = self._lookup(price_table, ts, symbol)
            if price is None:
                price = self.last_close.get(symbol)
            if price is not None and price > 0:
                reference[symbol] = price

        prices_for_value = {symbol: _dec(price) for symbol, price in reference.items()}
        total_value = float(self.account.get_total_value(prices_for_value))
        desired: dict[str, int] = {}
        for symbol, weight in targets.items():
            price = reference.get(symbol)
            if price is None:
                continue
            desired[symbol] = (
                int(weight * total_value / price / self.settings.lot_size) * self.settings.lot_size
            )

        for symbol, position in list(self.account.positions.items()):
            if position.quantity <= 0:
                continue
            target_qty = desired.get(symbol, 0)
            delta = position.quantity - target_qty
            if delta <= 0:
                continue
            available = position.available_quantity
            quantity = available if target_qty == 0 else min(delta, available)
            self._place(ts, symbol, OrderSide.SELL, quantity)

        for symbol in sorted(targets, key=lambda item: targets[item], reverse=True):
            target_qty = desired.get(symbol, 0)
            current = self.account.positions.get(symbol)
            held = current.quantity if current is not None else 0
            delta = target_qty - held
            if delta <= 0:
                continue
            price = reference.get(symbol)
            if price is None:
                continue
            worst_rate = (
                self.settings.fee
                + self.settings.max_impact
                + (0.00002 if symbol.endswith(".SH") else 0.0)
                + 0.0005
            )
            cash = float(self.account.cash)
            affordable = int(cash / (price * (1 + worst_rate)) / self.settings.lot_size)
            affordable *= self.settings.lot_size
            self._place(ts, symbol, OrderSide.BUY, min(delta, affordable))

        self.n_rebalances += 1

    def _mark(self, ts: pd.Timestamp) -> float:
        prices: dict[str, Decimal] = {}
        for symbol, position in self.account.positions.items():
            if position.quantity <= 0:
                continue
            close = self._lookup(self.close_tbl, ts, symbol)
            if close is not None and close > 0:
                self.last_close[symbol] = close
            price = self.last_close.get(symbol)
            if price is not None and price > 0:
                prices[symbol] = _dec(price)
        return float(self.account.get_total_value(prices))

    def run(self) -> StrategyBacktestResult:
        for index, ts in enumerate(self.trading_days, start=1):
            if self.should_cancel is not None and self.should_cancel():
                raise BacktestCancelled(f"用户在 {ts.date()} 交易边界取消回测")
            self.account.update_date(ts.date())
            executions = self._schedule.get(ts)
            if executions:
                self._rebalance(ts, executions)
            self.nav_index.append(cast(pd.Timestamp, ts))
            self.nav_values.append(self._mark(cast(pd.Timestamp, ts)))
            if self.on_progress is not None:
                self.on_progress(
                    len(self._signal_dates_list) + index,
                    self._progress_total,
                    f"完成 {ts.date()} 回测",
                )

        nav = pd.Series(
            self.nav_values,
            index=pd.DatetimeIndex(self.nav_index),
            name="nav",
            dtype=float,
        )
        daily_returns = cast(pd.Series, nav.pct_change(fill_method=None).fillna(0.0))
        benchmark_returns = self.benchmark_returns.reindex(nav.index).fillna(0.0)
        calculator = PerformanceCalculator(risk_free_rate=self.settings.risk_free_rate)
        metrics = calculator.calculate_all_metrics(
            nav_curve=nav,
            daily_returns=daily_returns,
            trades=self.trades,
            benchmark_returns=benchmark_returns,
        )
        return StrategyBacktestResult(
            config_name=self.strategy.config.name,
            config_hash=self.strategy.config.config_hash,
            settings=self.settings,
            rebalance=self.rebalance,
            nav=nav,
            daily_returns=daily_returns,
            benchmark_returns=benchmark_returns,
            metrics=metrics,
            trades=self.trades,
            fills=len(self.trades),
            blocked=dict(self.blocked),
            n_signals=self.n_signals,
            n_signal_days=self.n_signal_days,
            n_rebalances=self.n_rebalances,
            final_nav=float(nav.iloc[-1]) if len(nav) else self.settings.initial_cash,
        )


def run_strategy_backtest(
    strategy: ConfigurableStrategy,
    bars: pd.DataFrame,
    benchmark: pd.Series | pd.DataFrame,
    settings: StrategyRunSettings,
    *,
    rebalance: str = "monthly",
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> StrategyBacktestResult:
    """运行一次配置化策略回测。"""
    if rebalance not in REBALANCE_FREQUENCIES:
        raise ValueError(f"未知调仓频率 {rebalance!r}，可选 {list(REBALANCE_FREQUENCIES)}")
    return _Runner(
        strategy,
        bars,
        benchmark,
        settings,
        rebalance,
        should_cancel=should_cancel,
        on_progress=on_progress,
    ).run()
