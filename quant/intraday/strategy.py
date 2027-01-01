"""日内策略基类与样例（票 46）。

只做观察与判定，不直接下单；order 由 P3 网关负责。
1min/5min 基类共用同一快照契约，5min 由 1min 聚合得到。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import StrEnum
from typing import Any, cast

import pandas as pd

from quant.data.minute_store import MINUTE_COLUMNS

SESSION_MINUTES = 240
_OPEN = time(9, 30)
_AM_CLOSE = time(11, 30)
_PM_OPEN = time(13, 0)


class IntradayFrequency(StrEnum):
    M1 = "1min"
    M5 = "5min"


class IntradayAction(StrEnum):
    WATCH = "watch"
    CONFIRM = "confirm"
    ABANDON = "abandon"
    EXIT = "exit"


@dataclass(frozen=True)
class IntradaySnapshot:
    symbol: str
    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "datetime": self.datetime.isoformat(),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "amount": self.amount,
        }


@dataclass(frozen=True)
class IntradaySignal:
    symbol: str
    observed_at: datetime
    action: IntradayAction
    rule: str
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "observed_at": self.observed_at.isoformat(),
            "action": self.action.value,
            "rule": self.rule,
            "reason": self.reason,
            "metrics": dict(self.metrics),
        }


def trading_minutes_elapsed(moment: datetime | pd.Timestamp) -> int:
    """开盘后的交易分钟数（午休不计），09:31 → 1。"""
    clock = moment.time() if isinstance(moment, datetime) else moment.to_pydatetime().time()
    if clock < _OPEN:
        return 0
    if clock <= _AM_CLOSE:
        minutes = (clock.hour - _OPEN.hour) * 60 + clock.minute - _OPEN.minute
    elif clock < _PM_OPEN:
        minutes = 120
    else:
        minutes = 120 + (clock.hour - _PM_OPEN.hour) * 60 + clock.minute - _PM_OPEN.minute
    return max(0, min(SESSION_MINUTES, minutes))


def frame_to_snapshots(frame: pd.DataFrame) -> list[IntradaySnapshot]:
    required = set(MINUTE_COLUMNS)
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"分钟线缺少列：{sorted(missing)}")
    if frame.empty:
        return []
    ordered = frame.sort_values(["symbol", "datetime"])
    snapshots: list[IntradaySnapshot] = []
    for stamp, symbol, opening, high, low, close, volume, amount in ordered[
        MINUTE_COLUMNS
    ].itertuples(index=False, name=None):
        if pd.isna(stamp):
            raise ValueError("分钟线时间缺失")
        moment = cast(pd.Timestamp, pd.Timestamp(stamp))
        naive = moment.tz_localize(None) if moment.tzinfo is not None else moment
        snapshots.append(
            IntradaySnapshot(
                symbol=str(symbol).upper(),
                datetime=naive.to_pydatetime(),
                open=float(opening),
                high=float(high),
                low=float(low),
                close=float(close),
                volume=float(volume),
                amount=float(amount),
            )
        )
    return snapshots


def resample_bars(frame: pd.DataFrame, frequency: IntradayFrequency) -> pd.DataFrame:
    """1min → 目标频率；5min 聚合 open/high/low/close/volume/amount。"""
    if frequency == IntradayFrequency.M1 or frame.empty:
        return frame.copy()
    aggregated: list[pd.DataFrame] = []
    for symbol, group in frame.groupby("symbol", sort=False):
        indexed = group.set_index("datetime").sort_index()
        bars = indexed.resample("5min", closed="right", label="right").agg(
            {
                "open": "first",
                "high": "max",
                "low": "min",
                "close": "last",
                "volume": "sum",
                "amount": "sum",
            }
        )
        bars = cast(pd.DataFrame, bars).dropna(subset=["close"]).reset_index()
        bars["symbol"] = str(symbol)
        aggregated.append(bars.loc[:, MINUTE_COLUMNS])
    if not aggregated:
        return frame.iloc[0:0].copy()
    return (
        pd.concat(aggregated, ignore_index=True)
        .sort_values(["symbol", "datetime"])
        .reset_index(drop=True)
    )


@dataclass
class IntradayContext:
    """单标的盘中状态：累计成交、VWAP、开盘缺口与量比投影。"""

    symbol: str
    prev_close: float | None = None
    prev_amount: float | None = None
    open_price: float | None = None
    cum_volume: float = 0.0
    cum_amount: float = 0.0
    session_high: float | None = None
    session_low: float | None = None
    last: IntradaySnapshot | None = None
    bars_seen: int = 0

    def update(self, snapshot: IntradaySnapshot) -> None:
        if snapshot.symbol != self.symbol:
            raise ValueError(f"快照标的 {snapshot.symbol} 与上下文 {self.symbol} 不一致")
        if self.last is not None and snapshot.datetime <= self.last.datetime:
            raise ValueError("快照时间必须严格递增")
        if self.open_price is None:
            self.open_price = snapshot.open
            self.session_high = snapshot.high
            self.session_low = snapshot.low
        else:
            self.session_high = max(self.session_high or snapshot.high, snapshot.high)
            self.session_low = min(self.session_low or snapshot.low, snapshot.low)
        self.cum_volume += max(0.0, snapshot.volume)
        self.cum_amount += max(0.0, snapshot.amount)
        self.last = snapshot
        self.bars_seen += 1

    @property
    def vwap(self) -> float | None:
        if self.cum_volume > 0:
            return self.cum_amount / self.cum_volume
        return self.last.close if self.last is not None else None

    @property
    def open_gap(self) -> float | None:
        if self.prev_close and self.prev_close > 0 and self.open_price is not None:
            return self.open_price / self.prev_close - 1.0
        return None

    @property
    def elapsed_minutes(self) -> int:
        return trading_minutes_elapsed(self.last.datetime) if self.last is not None else 0

    @property
    def projected_money_rate(self) -> float | None:
        if not self.prev_amount or self.prev_amount <= 0:
            return None
        elapsed = max(1, self.elapsed_minutes)
        return self.cum_amount * SESSION_MINUTES / (self.prev_amount * elapsed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "prev_close": self.prev_close,
            "prev_amount": self.prev_amount,
            "open_price": self.open_price,
            "price": self.last.close if self.last is not None else None,
            "vwap": self.vwap,
            "open_gap": self.open_gap,
            "cum_volume": self.cum_volume,
            "cum_amount": self.cum_amount,
            "projected_money_rate": self.projected_money_rate,
            "session_high": self.session_high,
            "session_low": self.session_low,
            "elapsed_minutes": self.elapsed_minutes,
            "bars_seen": self.bars_seen,
        }


class IntradayStrategy(ABC):
    """单标的、单次运行的日内策略基类。"""

    name = "base"
    frequency = IntradayFrequency.M1

    def __init__(self, symbol: str | None = None) -> None:
        self.symbol = symbol.upper() if symbol else None

    @abstractmethod
    def on_snapshot(
        self, snapshot: IntradaySnapshot, context: IntradayContext
    ) -> IntradaySignal | None:
        raise NotImplementedError

    def run(
        self,
        bars: pd.DataFrame,
        *,
        prev_close: float | None = None,
        prev_amount: float | None = None,
        context: IntradayContext | None = None,
    ) -> list[IntradaySignal]:
        prepared = resample_bars(bars, self.frequency)
        if prepared.empty:
            return []
        symbols = sorted(set(prepared["symbol"].astype(str).str.upper()))
        if len(symbols) != 1:
            raise ValueError(f"策略单次运行只接受单一标的，当前 {symbols}")
        if self.symbol is None:
            self.symbol = symbols[0]
        elif self.symbol != symbols[0]:
            raise ValueError(f"策略标的 {self.symbol} 与行情 {symbols[0]} 不一致")
        if context is None:
            context = IntradayContext(self.symbol, prev_close=prev_close, prev_amount=prev_amount)
        signals: list[IntradaySignal] = []
        for snapshot in frame_to_snapshots(prepared):
            context.update(snapshot)
            signal = self.on_snapshot(snapshot, context)
            if signal is not None:
                signals.append(signal)
        return signals


class OneMinuteStrategy(IntradayStrategy):
    frequency = IntradayFrequency.M1


class FiveMinuteStrategy(IntradayStrategy):
    frequency = IntradayFrequency.M5


class AuctionConfirmStrategy(OneMinuteStrategy):
    """竞价确认：首根分钟线跳空落在区间且量比投影达标即确认。"""

    name = "auction_confirm"

    def __init__(
        self,
        gap_range: tuple[float, float] = (-0.02, 0.03),
        min_projected_money_rate: float = 0.0,
        symbol: str | None = None,
    ) -> None:
        super().__init__(symbol)
        self.gap_range = (float(gap_range[0]), float(gap_range[1]))
        self.min_projected_money_rate = float(min_projected_money_rate)

    def on_snapshot(
        self, snapshot: IntradaySnapshot, context: IntradayContext
    ) -> IntradaySignal | None:
        if context.bars_seen > 1:
            return None
        gap = context.open_gap
        if gap is None:
            return None
        low, high = self.gap_range
        metrics = context.to_dict()
        if not low <= gap <= high:
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.ABANDON,
                "open_gap",
                f"开盘跳空 {gap:.4%} 不在 [{low:.2%}, {high:.2%}]",
                metrics,
            )
        money = context.projected_money_rate
        if self.min_projected_money_rate > 0 and (
            money is None or money < self.min_projected_money_rate
        ):
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.ABANDON,
                "money_rate",
                f"首分钟量比投影 {money} 低于 {self.min_projected_money_rate}",
                metrics,
            )
        return IntradaySignal(
            snapshot.symbol,
            snapshot.datetime,
            IntradayAction.CONFIRM,
            "auction",
            f"竞价跳空 {gap:.4%} 落在区间且量比达标",
            metrics,
        )


class OpeningRangeBreakoutStrategy(FiveMinuteStrategy):
    """开盘区间突破：区间内只观察，突破上沿确认、跌破下沿放弃。"""

    name = "opening_range_breakout"

    def __init__(
        self,
        range_minutes: int = 30,
        buffer: float = 0.0,
        min_projected_money_rate: float = 0.0,
        symbol: str | None = None,
    ) -> None:
        super().__init__(symbol)
        self.range_minutes = max(1, int(range_minutes))
        self.buffer = max(0.0, float(buffer))
        self.min_projected_money_rate = float(min_projected_money_rate)
        self._range_high: float | None = None
        self._range_low: float | None = None
        self._finished = False

    def on_snapshot(
        self, snapshot: IntradaySnapshot, context: IntradayContext
    ) -> IntradaySignal | None:
        if self._finished:
            return None
        metrics = context.to_dict()
        if context.elapsed_minutes <= self.range_minutes:
            self._range_high = max(self._range_high or snapshot.high, snapshot.high)
            self._range_low = min(self._range_low or snapshot.low, snapshot.low)
            return None
        assert self._range_high is not None and self._range_low is not None
        upper = self._range_high * (1 + self.buffer)
        lower = self._range_low * (1 - self.buffer)
        if snapshot.close > upper:
            money = context.projected_money_rate
            if money is not None and money < self.min_projected_money_rate:
                return None
            self._finished = True
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.CONFIRM,
                "range_breakout",
                f"收盘 {snapshot.close} 突破开盘区间上沿 {upper:.3f}",
                metrics,
            )
        if snapshot.close < lower:
            self._finished = True
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.ABANDON,
                "range_breakdown",
                f"收盘 {snapshot.close} 跌破开盘区间下沿 {lower:.3f}",
                metrics,
            )
        return None


class VwapPullbackStrategy(OneMinuteStrategy):
    """回踩均价：跌破 VWAP 放弃；回踩后重新站上 VWAP 确认。"""

    name = "vwap_pullback"

    def __init__(
        self,
        tolerance: float = 0.005,
        min_bars: int = 5,
        symbol: str | None = None,
    ) -> None:
        super().__init__(symbol)
        self.tolerance = max(0.0, float(tolerance))
        self.min_bars = max(1, int(min_bars))
        self._touched = False
        self._finished = False

    def on_snapshot(
        self, snapshot: IntradaySnapshot, context: IntradayContext
    ) -> IntradaySignal | None:
        if self._finished or context.bars_seen < self.min_bars:
            return None
        vwap = context.vwap
        if vwap is None:
            return None
        metrics = context.to_dict()
        if snapshot.close < vwap * (1 - self.tolerance):
            self._finished = True
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.ABANDON,
                "vwap_break",
                f"收盘 {snapshot.close:.3f} 跌破均价 {vwap:.3f}",
                metrics,
            )
        if self._touched and snapshot.close >= vwap:
            self._finished = True
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.CONFIRM,
                "vwap_reclaim",
                f"回踩后收盘 {snapshot.close:.3f} 站上均价 {vwap:.3f}",
                metrics,
            )
        if snapshot.low <= vwap * (1 + self.tolerance):
            self._touched = True
        return None


class StopLossTakeProfitStrategy(OneMinuteStrategy):
    """持仓止损止盈：只产生 exit 信号，不负责下单。"""

    name = "stop_loss_take_profit"

    def __init__(
        self,
        entry_price: float,
        stop_loss: float = 0.03,
        take_profit: float = 0.06,
        symbol: str | None = None,
    ) -> None:
        super().__init__(symbol)
        if entry_price <= 0:
            raise ValueError("entry_price 必须为正")
        self.entry_price = float(entry_price)
        self.stop_loss = max(0.0, float(stop_loss))
        self.take_profit = max(0.0, float(take_profit))
        self._finished = False

    def on_snapshot(
        self, snapshot: IntradaySnapshot, context: IntradayContext
    ) -> IntradaySignal | None:
        if self._finished:
            return None
        stop = self.entry_price * (1 - self.stop_loss)
        take = self.entry_price * (1 + self.take_profit)
        if snapshot.close <= stop or snapshot.close >= take:
            self._finished = True
            rule = "stop_loss" if snapshot.close <= stop else "take_profit"
            reason = (
                f"收盘 {snapshot.close:.3f} 触及止损 {stop:.3f}"
                if rule == "stop_loss"
                else f"收盘 {snapshot.close:.3f} 触及止盈 {take:.3f}"
            )
            return IntradaySignal(
                snapshot.symbol,
                snapshot.datetime,
                IntradayAction.EXIT,
                rule,
                reason,
                context.to_dict(),
            )
        return None


__all__ = [
    "SESSION_MINUTES",
    "AuctionConfirmStrategy",
    "FiveMinuteStrategy",
    "IntradayAction",
    "IntradayContext",
    "IntradayFrequency",
    "IntradaySignal",
    "IntradaySnapshot",
    "IntradayStrategy",
    "OneMinuteStrategy",
    "OpeningRangeBreakoutStrategy",
    "StopLossTakeProfitStrategy",
    "VwapPullbackStrategy",
    "frame_to_snapshots",
    "resample_bars",
    "trading_minutes_elapsed",
]
