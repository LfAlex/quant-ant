"""配置化策略回测适配器：ConfigurableStrategy 信号 → 撮合/账户 → 净值与绩效。

验证九条（票 21）的统一回测底座：
- 信号按日/周/月调度；T1_open 在次一交易日开盘成交，current_bar 当日收盘成交
- 撮合沿用 Matcher 的涨跌停/停牌/部分成交/T+1 语义
- 佣金、印花税、滑点、参与率上限均可配，容量扫描直接调整参与率
- 回测期间只读取传入的 bar，不访问外部数据
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast

import numpy as np
import pandas as pd

from quant.account import Account, CorporateActionError
from quant.backtest.market_rules import (
    RuleBook,
    default_rule_book,
    market_of,
)
from quant.backtest.performance import PerformanceCalculator, PerformanceMetrics
from quant.data.adjust import CorporateEvent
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
SIZING_MODEL = "fixed_weight"
EXIT_REASON_LABELS = {
    "rebalance": "调仓卖出",
    "stop_loss": "止损",
    "take_profit": "止盈",
    "max_holding": "持有到期",
    "donchian_exit": "跌破通道新低",
    "ma_break": "跌破均线",
    "box_break": "跌破箱底",
    "climax_exit": "爆量滞涨止盈",
    "trailing_stop": "跟踪止盈",
}
_PRICE_STOP_MODES = ("pct", "candle_low", "atr", "structure")
_CONFIRMED_STOP_MODES = ("ma_break", "box_break")
_EXIT_LAYERS = {
    "take_profit": 1,
    "climax_exit": 1,
    "stop_loss": 2,
    "donchian_exit": 2,
    "ma_break": 2,
    "box_break": 2,
    "trailing_stop": 3,
    "max_holding": 4,
}
_DEAL_TIMINGS = {
    "T1_open": DealTiming.T1_OPEN,
    "current_bar": DealTiming.CURRENT_BAR,
}
_CORPORATE_ACTION_ORDER = {
    "cash_div": 0,
    "share_div": 1,
    "transfer": 2,
    "allotment": 3,
}


def _combine_corporate_events(events: list[CorporateEvent]) -> list[CorporateEvent]:
    """把同日同股的事件合并：现金求和、送转比例求和，避免比例连乘。"""
    unknown = [event for event in events if event.event_type not in _CORPORATE_ACTION_ORDER]
    if unknown:
        raise CorporateActionError(
            f"{events[0].symbol} {events[0].ex_date} 未知公司行动类型：{unknown[0].event_type}"
        )
    cash_events = [event for event in events if event.event_type == "cash_div"]
    share_events = [event for event in events if event.event_type in ("share_div", "transfer")]
    allotments = [event for event in events if event.event_type == "allotment"]
    if len(allotments) > 1:
        raise CorporateActionError(
            f"{events[0].symbol} {events[0].ex_date} 同日存在多笔配股，无法合并"
        )
    result: list[CorporateEvent] = []
    if cash_events:
        result.append(
            CorporateEvent(
                symbol=cash_events[0].symbol,
                ex_date=cash_events[0].ex_date,
                event_type="cash_div",
                cash_per_share=sum((event.cash_per_share for event in cash_events), Decimal("0")),
                source="+".join(dict.fromkeys(event.source or "event" for event in cash_events)),
            )
        )
    if share_events:
        result.append(
            CorporateEvent(
                symbol=share_events[0].symbol,
                ex_date=share_events[0].ex_date,
                event_type=(
                    "transfer"
                    if all(event.event_type == "transfer" for event in share_events)
                    else "share_div"
                ),
                share_ratio=sum((event.share_ratio for event in share_events), Decimal("0")),
                source="+".join(dict.fromkeys(event.source or "event" for event in share_events)),
            )
        )
    result.extend(allotments)
    return result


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


def _event_counts(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        key = f"{event.get('event')}:{event.get('reason')}"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _ema(values: list[float], span: int) -> list[float]:
    multiplier = 2 / (span + 1)
    result: list[float] = []
    current = values[0]
    for value in values:
        current = value * multiplier + current * (1 - multiplier)
        result.append(current)
    return result


def _macd_histogram(closes: list[float]) -> list[float]:
    fast = _ema(closes, 12)
    slow = _ema(closes, 26)
    macd = [f - s for f, s in zip(fast, slow, strict=False)]
    signal = _ema(macd, 9)
    return [m - s for m, s in zip(macd, signal, strict=False)]


@dataclass(frozen=True)
class StrategyRunSettings:
    """单次回测参数。"""

    start: date
    end: date
    initial_cash: float = 1_000_000.0
    lot_size: int = 100
    fee: float = 1.0
    stamp: float = 0.0005
    slippage: float = 0.001
    participation_cap: float = 0.1
    deal: Literal["T1_open", "current_bar"] = "T1_open"
    impact_coef: float | None = None
    max_impact: float | None = None
    risk_free_rate: float = 0.03
    rule_book: RuleBook | None = None
    dividend_tax_rate: float = 0.0

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError(f"回测开始日 {self.start} 晚于结束日 {self.end}")
        if self.initial_cash <= 0:
            raise ValueError("initial_cash 必须为正")
        if self.lot_size <= 0:
            raise ValueError("lot_size 必须为正")
        if self.fee <= 0:
            raise ValueError("fee 是佣金乘子，必须为正")
        for name in ("stamp", "slippage"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} 不能为负")
        for name in ("impact_coef", "max_impact"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} 不能为负")
        if not 0 <= self.dividend_tax_rate < 1:
            raise ValueError("dividend_tax_rate 必须在 [0, 1) 内")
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


_RAW_PRICE_COLUMNS = ("open", "high", "low", "close")


def _prepare_execution_frame(
    bars: pd.DataFrame,
) -> tuple[pd.DataFrame, list[CorporateEvent], bool]:
    """区分执行价与信号价：有 raw_* 时用原始价记账，hfq 只留给收益面板。

    无 raw_* 的调用（测试/旧数据）保持原有 hfq 执行语义，并禁止套用公司行动，
    避免在已含分红的后复权序列上重复计入现金。
    """
    events = list(bars.attrs.get("corporate_events") or [])
    frame = prepare_bars(bars)
    has_raw = all(f"raw_{column}" in frame.columns for column in _RAW_PRICE_COLUMNS)
    frame["_hfq_close"] = frame["close"]
    if not has_raw:
        return frame, events, False

    for column in _RAW_PRICE_COLUMNS:
        frame[column] = pd.to_numeric(frame[f"raw_{column}"], errors="coerce")
    frame["pre_close"] = frame.groupby("symbol", sort=False)["close"].shift(1)
    frame["pre_close"] = frame["pre_close"].fillna(frame["close"])
    _adjust_ex_rights_preclose(frame, events)
    return frame, events, True


def _adjust_ex_rights_preclose(frame: pd.DataFrame, events: list[CorporateEvent]) -> None:
    """除权日的涨跌停/一字板基准用交易所除权参考价，而不是昨收原始价。"""
    if not events:
        return
    by_key: dict[tuple[str, pd.Timestamp], list[CorporateEvent]] = {}
    for event in events:
        by_key.setdefault((event.symbol, pd.Timestamp(event.ex_date)), []).append(event)
    keyed = frame.set_index(["symbol", "trade_date"]).index
    matched = keyed.isin(list(by_key))
    for index, row in frame.loc[matched].iterrows():
        events = by_key[(str(row["symbol"]), pd.Timestamp(row["trade_date"]))]
        cash = sum(
            (float(event.cash_per_share) for event in events if event.event_type == "cash_div"),
            0.0,
        )
        share_ratio = sum(
            (
                float(event.share_ratio)
                for event in events
                if event.event_type in ("share_div", "transfer")
            ),
            0.0,
        )
        price = (float(row["pre_close"]) - cash) / (1 + share_ratio)
        for event in events:
            if (
                event.event_type == "allotment"
                and event.alloc_price is not None
                and event.alloc_ratio is not None
                and event.alloc_ratio > 0
                and price > 0
            ):
                price = (price + float(event.alloc_ratio) * float(event.alloc_price)) / (
                    1 + float(event.alloc_ratio)
                )
        frame.at[index, "pre_close"] = max(price, 0.01)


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
    exit_reasons: dict[str, int] = field(default_factory=dict)
    exit_rules: dict[str, Any] | None = None
    symbol_stats: list[dict[str, Any]] = field(default_factory=list)
    data_missing_flags: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    degraded_reasons: list[str] = field(default_factory=list)
    degraded_factors: dict[str, str] = field(default_factory=dict)
    corporate_actions: list[dict[str, Any]] = field(default_factory=list)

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
                "dividend_tax_rate": self.settings.dividend_tax_rate,
            },
            "metrics": self.metrics_dict(),
            "nav_points": int(len(self.nav)),
            "exit_rules": self.exit_rules,
            "exit_reasons": dict(self.exit_reasons),
            "symbol_stats": list(self.symbol_stats),
            "fill_feasibility": FILL_FEASIBILITY,
            "fill_feasibility_note": FILL_FEASIBILITY_NOTE,
            "rule_version": self.config_hash,
            "sizing_model": SIZING_MODEL,
            "data_missing_flags": list(self.data_missing_flags),
            "events": list(self.events),
            "event_counts": _event_counts(self.events),
            "degraded": self.degraded,
            "degraded_reasons": list(self.degraded_reasons),
            "degraded_factors": dict(self.degraded_factors),
            "corporate_actions": list(self.corporate_actions),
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
        self.frame, self._corporate_events, self._has_raw_execution = _prepare_execution_frame(bars)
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
        self.hfq_close_tbl = self._pivot("_hfq_close")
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
            cast(pd.DataFrame, self.hfq_close_tbl.pct_change(fill_method=None))
        )

        self.account = Account(account_id="validation", cash=Decimal(str(settings.initial_cash)))
        self.rule_book = settings.rule_book or default_rule_book()
        self.rule_set_hash = self.rule_book.hash
        self.fee_calculator = FeeCalculator(self.rule_book, commission_multiplier=settings.fee)
        self.matcher = ChinaMarketMatcher(
            deal_timing=_DEAL_TIMINGS[settings.deal],
            participation_rate_cap=Decimal(str(settings.participation_cap)),
            rule_book=self.rule_book,
            fee_multiplier=settings.fee,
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
        # 配置退出规则后切换到「持有型」模式：掉出 TopN 不卖，只由规则触发退出。
        self.exit_rules = getattr(strategy.config, "exit_rules", None)
        self.exit_rules_payload = (
            self.exit_rules.model_dump() if self.exit_rules is not None else None
        )
        self._day_positions = {ts: i for i, ts in enumerate(self.trading_days)}
        self._entry_index: dict[str, int] = {}
        self._cooldown_until: dict[str, int] = {}
        self._stop_prices: dict[str, Decimal] = {}
        self._stop_levels: dict[str, dict[str, Decimal]] = {}
        self._initial_stops: dict[str, Decimal] = {}
        self._entry_prices: dict[str, float] = {}
        self._high_since_entry: dict[str, float] = {}
        self.exit_reasons: dict[str, int] = {}
        self.events: list[dict[str, Any]] = []
        self._pending_corporate_events = sorted(
            self._corporate_events,
            key=lambda item: (item.ex_date, _CORPORATE_ACTION_ORDER.get(item.event_type, 9)),
        )
        self._corporate_degraded: list[str] = []
        self._seen_corporate_keys: set[tuple[str, date, str]] = set()
        key_counts: dict[tuple[str, date, str], int] = {}
        for item in self._corporate_events:
            key = (item.symbol, item.ex_date, item.event_type)
            key_counts[key] = key_counts.get(key, 0) + 1
        self._conflicted_corporate_keys = {key for key, count in key_counts.items() if count > 1}
        # 个股持仓期市值峰值与最深回撤（按持仓回合重置），用于收益分布统计。
        self._symbol_peaks: dict[str, float] = {}
        self._symbol_drawdown: dict[str, float] = {}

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

    def _worst_buy_rate(self, symbol: str, trade_date: date) -> float:
        """买入预检的最坏成本率：佣金乘子、最大冲击、过户费与卖出印花税。"""
        rule = self.rule_book.resolve_symbol(symbol, trade_date)
        max_impact = (
            self.settings.max_impact
            if self.settings.max_impact is not None
            else float(rule.max_impact)
        )
        return (
            float(rule.commission_rate) * self.settings.fee
            + max_impact
            + float(rule.transfer_fee_rate)
            + float(rule.stamp_tax_rate)
        )

    def _place(
        self,
        ts: pd.Timestamp,
        symbol: str,
        side: OrderSide,
        quantity: int,
        *,
        fill_base: Decimal | None = None,
        exit_reason: str | None = None,
        reason: str | None = None,
    ) -> int:
        if quantity <= 0:
            return 0
        bar = self._bar(ts, symbol)
        if bar is None:
            self._record_block("missing_bar")
            return 0
        if bar.is_suspended and not bar.is_delisting:
            self._record_block("suspended")
            return 0
        self._order_seq += 1
        order = Order(
            order_id=f"{ts.date().isoformat()}-{self._order_seq}-{symbol}",
            symbol=symbol,
            side=side,
            quantity=int(quantity),
            order_date=ts.date(),
        )
        filled = self.matcher.match(order, bar, fill_base=fill_base)
        if filled.filled_quantity <= 0:
            if filled.status == OrderStatus.DEFERRED:
                self._record_block("limit")
            elif filled.status == OrderStatus.REJECTED:
                self._record_block("rejected")
            else:
                self._record_block("no_liquidity")
            return 0
        if filled.status not in (OrderStatus.FILLED, OrderStatus.PARTIAL):
            self._record_block("not_filled")
            return 0
        fee = self.fee_calculator.calculate_fee_for_order(
            filled,
            filled.filled_price or bar.close,
            filled.filled_quantity,
            trade_date=ts.date(),
        )
        position_before = self.account.positions.get(symbol)
        avg_cost_before = (
            float(position_before.avg_cost)
            if position_before is not None and position_before.quantity > 0
            else None
        )
        try:
            self.account.process_order(filled, fee.total)
        except ValueError:
            self._record_block("cash")
            return 0
        if filled.status not in (OrderStatus.FILLED, OrderStatus.PARTIAL):
            self._record_block("t1")
            return 0
        trade = {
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
        if side == OrderSide.SELL and exit_reason is not None:
            trade["exit_reason"] = exit_reason
            self.exit_reasons[exit_reason] = self.exit_reasons.get(exit_reason, 0) + 1
        if side == OrderSide.BUY and reason is not None:
            trade["reason"] = reason
        if side == OrderSide.SELL and avg_cost_before is not None:
            trade["cost"] = round(avg_cost_before, 4)
            trade["pnl"] = round(
                (trade["price"] - avg_cost_before) * trade["quantity"] - trade["fee"], 2
            )
            entry_index = self._entry_index.get(symbol)
            if entry_index is not None:
                trade["holding_days"] = self._day_positions[ts] - entry_index
        self.trades.append(trade)
        if side == OrderSide.BUY:
            self._entry_index.setdefault(symbol, self._day_positions[ts])
            if self.exit_rules is not None and avg_cost_before is None:
                levels, stop = self._entry_stops(ts, symbol, float(trade["price"]))
                if levels:
                    self._stop_levels[symbol] = levels
                    self._stop_prices[symbol] = max(levels.values())
                if stop is not None:
                    self._initial_stops[symbol] = stop
                self._entry_prices[symbol] = float(trade["price"])
                self._high_since_entry[symbol] = float(trade["price"])
        position_after = self.account.positions.get(symbol)
        if side == OrderSide.SELL and position_after is not None and position_after.quantity <= 0:
            self._entry_index.pop(symbol, None)
            self._symbol_peaks.pop(symbol, None)
            self._stop_prices.pop(symbol, None)
            self._stop_levels.pop(symbol, None)
            self._initial_stops.pop(symbol, None)
            self._entry_prices.pop(symbol, None)
            self._high_since_entry.pop(symbol, None)
        return int(filled.filled_quantity)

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
            self._place(ts, symbol, OrderSide.SELL, quantity, exit_reason="rebalance")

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
            worst_rate = self._worst_buy_rate(symbol, ts.date())
            cash = float(self.account.cash)
            affordable = int(cash / (price * (1 + worst_rate)) / self.settings.lot_size)
            affordable *= self.settings.lot_size
            self._place(ts, symbol, OrderSide.BUY, min(delta, affordable), reason="rebalance")

        self.n_rebalances += 1

    # ---- 退出规则（配置 exit_rules 后启用「持有型」模式）----

    def _event(
        self,
        ts: pd.Timestamp,
        symbol: str,
        event: str,
        reason: str,
        detail: str = "",
    ) -> None:
        if not any(
            item["trade_date"] == ts.date().isoformat()
            and item["symbol"] == symbol
            and item["event"] == event
            and item["reason"] == reason
            for item in self.events
        ):
            self.events.append(
                {
                    "trade_date": ts.date().isoformat(),
                    "symbol": symbol,
                    "event": event,
                    "reason": reason,
                    "detail": detail,
                }
            )

    def _exit_fill_price(self, bar: BarData, trigger: Decimal) -> Decimal:
        """触发价成交；跳空越过触发价时按开盘价成交（更不利方向）。"""
        return min(bar.open, trigger)

    def _atr(self, symbol: str, end_index: int, window: int) -> float | None:
        """[end_index-window, end_index) 区间真实波幅均值；数据不足返回 None。"""
        if end_index <= 0 or window <= 0:
            return None
        start = max(0, end_index - window)
        ranges: list[float] = []
        for index in range(start, end_index):
            ts = self.trading_days[index]
            high = self._lookup(self.high_tbl, ts, symbol)
            low = self._lookup(self.low_tbl, ts, symbol)
            close = self._lookup(self.close_tbl, ts, symbol)
            if high is None or low is None or close is None:
                continue
            prev_close = self._lookup(self.preclose_tbl, ts, symbol)
            if prev_close is None and index > 0:
                prev_close = self._lookup(self.close_tbl, self.trading_days[index - 1], symbol)
            if prev_close is None:
                prev_close = close
            ranges.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        if len(ranges) < window:
            return None
        return sum(ranges) / len(ranges)

    def _prior_bullish_low(
        self, ts: pd.Timestamp, symbol: str, entry_price: float
    ) -> Decimal | None:
        """买入日前最近一根阳线的最低价；阳线低点高于买价时视为结构失效。"""
        rules = self.exit_rules
        if rules is None:
            return None
        day_index = self._day_positions[ts]
        for offset in range(1, int(rules.stop_lookback) + 1):
            index = day_index - offset
            if index < 0:
                break
            prev_ts = self.trading_days[index]
            open_price = self._lookup(self.open_tbl, prev_ts, symbol)
            close = self._lookup(self.close_tbl, prev_ts, symbol)
            low = self._lookup(self.low_tbl, prev_ts, symbol)
            if open_price is None or close is None or low is None:
                continue
            if close <= open_price:
                continue
            stop = _dec(low)
            if stop < _dec(entry_price):
                return stop
            break  # 最近的阳线低点已高于买价，结构止损失效，走百分比兜底
        return None

    def _structural_stop(self, ts: pd.Timestamp, symbol: str, entry_price: float) -> Decimal | None:
        """前侧阳线止损：买入日前最近一根阳线的最低价；否则回退百分比止损。"""
        rules = self.exit_rules
        if rules is None:
            return None
        stop = self._prior_bullish_low(ts, symbol, entry_price)
        if stop is not None:
            return stop
        if rules.stop_loss is not None:
            return (_dec(entry_price) * (1 - Decimal(str(rules.stop_loss)))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        return None

    def _initial_stop(
        self,
        ts: pd.Timestamp,
        symbol: str,
        entry_price: float,
        mode: str | None = None,
    ) -> Decimal | None:
        """atr / structure 模式的入场止损；计算不出来时回退百分比止损。"""
        rules = self.exit_rules
        if rules is None:
            return None
        mode = mode or rules.stop_loss_mode
        day_index = self._day_positions[ts]
        entry = _dec(entry_price)
        atr = self._atr(symbol, day_index, int(rules.atr_window))
        stop: Decimal | None = None
        if mode == "atr" and atr is not None:
            stop = entry - _dec(rules.atr_stop_mult * atr)
        elif mode == "structure":
            candidates: list[float] = []
            start = max(0, day_index - int(rules.structure_lookback))
            for index in range(start, day_index):
                low = self._lookup(self.low_tbl, self.trading_days[index], symbol)
                if low is not None:
                    candidates.append(low)
            bullish = self._prior_bullish_low(ts, symbol, entry_price)
            if bullish is not None:
                candidates.append(float(bullish))
            if candidates:
                base = min(candidates)
                if atr is not None:
                    base -= rules.structure_stop_beta * atr
                stop = _dec(base)
        if stop is not None:
            stop = stop.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if stop >= entry:
                stop = None
        if stop is None and rules.stop_loss is not None:
            stop = (entry * (1 - Decimal(str(rules.stop_loss)))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        return stop

    def _pct_stop(self, entry_price: float) -> Decimal | None:
        rules = self.exit_rules
        if rules is None or rules.stop_loss is None:
            return None
        return (_dec(entry_price) * (1 - Decimal(str(rules.stop_loss)))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    def _entry_stops(
        self, ts: pd.Timestamp, symbol: str, entry_price: float
    ) -> tuple[dict[str, Decimal], Decimal | None]:
        """入场时按每个生效止损条件计算价位；返回 (逐条件价位, R 锚点)。

        均线/箱体只做收盘确认，不挂盘中价格止损；其 stop_loss 仅作 R 与兜底锚点。
        唐奇安不产生入场价位。R 锚点取所有可用价位中最高（最紧）的一个。
        """
        rules = self.exit_rules
        if rules is None:
            return {}, None
        levels: dict[str, Decimal] = {}
        anchor: Decimal | None = None
        for mode in dict.fromkeys(rules.effective_stop_modes()):
            level: Decimal | None = None
            if mode == "pct":
                level = self._pct_stop(entry_price)
            elif mode == "candle_low":
                level = self._structural_stop(ts, symbol, entry_price)
            elif mode in ("atr", "structure"):
                level = self._initial_stop(ts, symbol, entry_price, mode=mode)
            elif mode in _CONFIRMED_STOP_MODES:
                level = self._pct_stop(entry_price)
                if level is not None and (anchor is None or level > anchor):
                    anchor = level
                continue
            if level is not None:
                levels[mode] = level
                if anchor is None or level > anchor:
                    anchor = level
        return levels, anchor

    def _update_trailing(self, ts: pd.Timestamp) -> None:
        """收盘后按当日最高价更新次日生效的跟踪止损（只上移不下移）。"""
        rules = self.exit_rules
        if rules is None or rules.trailing_take_profit == "none":
            return
        if rules.uses_multi_exit() and "trailing" not in rules.effective_take_profit_modes():
            return
        day_index = self._day_positions[ts]
        for symbol, position in list(self.account.positions.items()):
            if position.quantity <= 0:
                continue
            entry_index = self._entry_index.get(symbol)
            if entry_index is None or day_index <= entry_index:
                continue
            bar = self._bar(ts, symbol)
            entry = self._entry_prices.get(symbol)
            if bar is None or entry is None:
                continue
            high_since = max(self._high_since_entry.get(symbol, float(bar.high)), float(bar.high))
            self._high_since_entry[symbol] = high_since
            candidate: Decimal | None = None
            if rules.trailing_take_profit == "breakeven":
                initial = self._initial_stops.get(symbol)
                if initial is None:
                    continue
                r_distance = entry - float(initial)
                if r_distance <= 0:
                    continue
                if high_since >= entry + r_distance:
                    candidate = _dec(entry).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            elif rules.trailing_take_profit == "ratchet":
                initial = self._initial_stops.get(symbol)
                if initial is None:
                    continue
                r_distance = entry - float(initial)
                if r_distance <= 0:
                    continue
                if high_since >= entry + 2 * r_distance:
                    atr = self._atr(symbol, day_index + 1, int(rules.atr_window))
                    if atr is None:
                        continue
                    candidate = (_dec(high_since) - _dec(rules.trailing_atr_mult * atr)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                elif high_since >= entry + r_distance:
                    candidate = _dec(entry).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            else:
                atr = self._atr(symbol, day_index + 1, int(rules.atr_window))
                if atr is None:
                    continue
                candidate = (_dec(high_since) - _dec(rules.trailing_atr_mult * atr)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            current = self._stop_prices.get(symbol)
            if candidate is not None and (current is None or candidate > current):
                self._stop_prices[symbol] = candidate

    def _donchian_broken(self, ts: pd.Timestamp, symbol: str, window: int) -> bool:
        """昨日收盘跌破前 window 日最低价（窗口不含昨日）即触发离场。"""
        day_index = self._day_positions[ts]
        prev_index = day_index - 1
        if prev_index < window:
            return False
        prev_close = self._lookup(self.close_tbl, self.trading_days[prev_index], symbol)
        if prev_close is None:
            return False
        lows = [
            self._lookup(self.low_tbl, self.trading_days[index], symbol)
            for index in range(prev_index - window, prev_index)
        ]
        values = [low for low in lows if low is not None]
        if len(values) < window:
            return False
        return prev_close < min(values)

    def _ma_break_broken(self, ts: pd.Timestamp, symbol: str) -> bool:
        """收盘连续 N 日低于 MA（可再减 β×ATR），次日开盘卖。"""
        rules = self.exit_rules
        if rules is None:
            return False
        day_index = self._day_positions[ts]
        last = day_index - 1
        window = int(rules.ma_break_window)
        confirm = int(rules.ma_break_confirm_days)
        if last < window + confirm - 2:
            return False
        for offset in range(confirm):
            index = last - offset
            closes = [
                self._lookup(self.close_tbl, self.trading_days[i], symbol)
                for i in range(index - window + 1, index + 1)
            ]
            values = [close for close in closes if close is not None]
            if len(values) < window:
                return False
            threshold = sum(values) / window
            if rules.ma_break_atr_beta > 0:
                atr = self._atr(symbol, index + 1, int(rules.atr_window))
                if atr is not None:
                    threshold -= rules.ma_break_atr_beta * atr
            if values[-1] >= threshold:
                return False
        return True

    def _box_break_broken(self, ts: pd.Timestamp, symbol: str) -> bool:
        """昨日收盘跌破前 box_lookback 日箱底（可再减 β×ATR），次日开盘卖。"""
        rules = self.exit_rules
        if rules is None:
            return False
        day_index = self._day_positions[ts]
        prev_index = day_index - 1
        lookback = int(rules.box_lookback)
        if prev_index < lookback:
            return False
        prev_close = self._lookup(self.close_tbl, self.trading_days[prev_index], symbol)
        if prev_close is None:
            return False
        lows = [
            self._lookup(self.low_tbl, self.trading_days[index], symbol)
            for index in range(prev_index - lookback, prev_index)
        ]
        values = [low for low in lows if low is not None]
        if len(values) < lookback:
            return False
        threshold = min(values)
        if rules.box_break_atr_beta > 0:
            atr = self._atr(symbol, prev_index + 1, int(rules.atr_window))
            if atr is not None:
                threshold -= rules.box_break_atr_beta * atr
        return prev_close < threshold

    def _top_divergence(self, symbol: str, end_index: int, lookback: int) -> bool:
        """简化顶背驰：价格创 lookback 日新高但 MACD 柱低于前高。"""
        if end_index < lookback + 35:
            return False
        closes: list[float] = []
        for index in range(0, end_index + 1):
            close = self._lookup(self.close_tbl, self.trading_days[index], symbol)
            if close is None:
                return False
            closes.append(close)
        hist = _macd_histogram(closes)
        prev_closes = closes[-lookback - 1 : -1]
        prev_hist = hist[-lookback - 1 : -1]
        if not prev_closes or not prev_hist:
            return False
        if closes[-1] < max(prev_closes):
            return False
        return hist[-1] < max(prev_hist)

    def _climax_trigger(self, ts: pd.Timestamp, symbol: str) -> bool:
        """昨日爆量（量比或 z-score）且（滞涨上影 或 顶背驰）。"""
        rules = self.exit_rules
        if rules is None or not rules.climax_exit:
            return False
        day_index = self._day_positions[ts]
        prev_index = day_index - 1
        if prev_index < 5:
            return False
        bar = self._bar(self.trading_days[prev_index], symbol)
        if bar is None or bar.volume <= 0:
            return False
        volume = float(bar.volume)
        recent = [
            self._lookup(self.volume_tbl, self.trading_days[i], symbol)
            for i in range(prev_index - 4, prev_index + 1)
        ]
        recent_values = [value for value in recent if value is not None and value > 0]
        if len(recent_values) < 5:
            return False
        ratio = volume / (sum(recent_values) / len(recent_values))
        window_start = max(0, prev_index - 19)
        window_values = [
            self._lookup(self.volume_tbl, self.trading_days[i], symbol)
            for i in range(window_start, prev_index + 1)
        ]
        z_score: float | None = None
        if len(window_values) == 20 and all(
            value is not None and value > 0 for value in window_values
        ):
            mean = sum(cast(list[float], window_values)) / 20
            variance = sum((cast(float, value) - mean) ** 2 for value in window_values) / 20
            if variance > 0:
                z_score = (volume - mean) / math.sqrt(variance)
        hot = ratio >= rules.climax_volume_ratio or (
            z_score is not None and z_score >= rules.climax_volume_z
        )
        if not hot:
            return False
        pre_close = self._lookup(self.preclose_tbl, self.trading_days[prev_index], symbol)
        base = pre_close if pre_close is not None else float(bar.pre_close)
        if base <= 0:
            return False
        gain = float(bar.close) / base - 1
        body = abs(float(bar.close) - float(bar.open))
        upper_shadow = float(bar.high) - max(float(bar.open), float(bar.close))
        if gain <= rules.climax_stall_gain and upper_shadow > body * rules.climax_shadow_ratio:
            return True
        return self._top_divergence(symbol, prev_index, int(rules.climax_divergence_lookback))

    def _reached_1r(self, day_index: int, symbol: str) -> bool:
        entry = self._entry_prices.get(symbol)
        initial = self._initial_stops.get(symbol)
        if entry is None or initial is None:
            return False
        distance = entry - float(initial)
        if distance <= 0:
            return False
        high = self._high_since_entry.get(symbol, entry)
        entry_index = self._entry_index.get(symbol, day_index)
        for index in range(entry_index, day_index):
            value = self._lookup(self.high_tbl, self.trading_days[index], symbol)
            if value is not None:
                high = max(high, value)
        return high >= entry + distance

    def _multi_satisfied_modes(
        self, conditions: list[Any], triggered_keys: set[str]
    ) -> tuple[bool, set[str]]:
        """按条件连接符求值：or 开启新组，组内 and；任一组成立即该组条件生效。"""
        groups: list[list[str]] = []
        for condition in conditions:
            if not groups or condition.join == "or":
                groups.append([condition.mode])
            else:
                groups[-1].append(condition.mode)
        active: set[str] = set()
        for group in groups:
            if set(group).issubset(triggered_keys):
                active.update(group)
        return bool(active), active

    def _multi_exit_triggers(
        self,
        ts: pd.Timestamp,
        symbol: str,
        bar: Any,
        close_fill: Decimal,
        avg_cost: Decimal,
    ) -> list[tuple[int, str, Decimal, str]]:
        """多条件退出：返回 (层, 原因, 成交基准, 条件键)。

        条件键用于 all 逻辑判定；同一键可在同日重复触发（如价格止损与跟踪止损）。
        """
        rules = self.exit_rules
        if rules is None:
            return []
        triggers: list[tuple[int, str, Decimal, str]] = []
        levels = self._stop_levels.get(symbol, {})
        for mode in rules.effective_stop_modes():
            if mode in _PRICE_STOP_MODES:
                level = levels.get(mode)
                if level is not None and bar.low <= level:
                    triggers.append((2, "stop_loss", self._exit_fill_price(bar, level), mode))
            elif mode in _CONFIRMED_STOP_MODES:
                broken = (
                    self._ma_break_broken(ts, symbol)
                    if mode == "ma_break"
                    else self._box_break_broken(ts, symbol)
                )
                if broken:
                    triggers.append((2, mode, close_fill, mode))
            elif mode == "donchian_10" and self._donchian_broken(
                ts, symbol, int(rules.donchian_window)
            ):
                triggers.append((2, "donchian_exit", close_fill, mode))

        take_profits = set(rules.effective_take_profit_modes())
        anchor = self._initial_stops.get(symbol)
        if "fixed_r" in take_profits and rules.take_profit_r is not None and anchor is not None:
            target = (avg_cost + Decimal(str(rules.take_profit_r)) * (avg_cost - anchor)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if bar.high >= target:
                triggers.append((1, "take_profit", max(bar.open, target), "fixed_r"))
        if "climax_exit" in take_profits and self._climax_trigger(ts, symbol):
            triggers.append((1, "climax_exit", close_fill, "climax_exit"))
        if "trailing" in take_profits:
            stop_price = self._stop_prices.get(symbol)
            if (
                stop_price is not None
                and anchor is not None
                and stop_price > anchor
                and bar.low <= stop_price
            ):
                triggers.append(
                    (3, "trailing_stop", self._exit_fill_price(bar, stop_price), "trailing")
                )
        return triggers

    def _time_stop_trigger(
        self, symbol: str, day_index: int, close_fill: Decimal
    ) -> tuple[int, str, Decimal] | None:
        rules = self.exit_rules
        entry_index = self._entry_index.get(symbol)
        if (
            rules is None
            or rules.max_holding_days is None
            or entry_index is None
            or day_index - entry_index < rules.max_holding_days
        ):
            return None
        if rules.time_stop_requires_below_1r and self._reached_1r(day_index, symbol):
            return None
        return (4, "max_holding", close_fill)

    def _decide_multi_exit(
        self,
        ts: pd.Timestamp,
        day_index: int,
        symbol: str,
        bar: Any,
        close_fill: Decimal,
        avg_cost: Decimal,
    ) -> tuple[int, str, Decimal] | None:
        rules = self.exit_rules
        if rules is None:
            return None
        triggered = self._multi_exit_triggers(ts, symbol, bar, close_fill, avg_cost)
        triggered_keys = {item[3] for item in triggered}
        stop_conditions = rules.effective_stop_conditions()
        take_profit_conditions = rules.effective_take_profit_conditions()
        time_trigger = self._time_stop_trigger(symbol, day_index, close_fill)

        # 止损、止盈各自按条目连接符求值；两组任一成立即退出，时间止损独立。
        stop_ok, stop_active = self._multi_satisfied_modes(stop_conditions, triggered_keys)
        take_profit_ok, take_profit_active = self._multi_satisfied_modes(
            take_profit_conditions, triggered_keys
        )
        if not (stop_ok or take_profit_ok or time_trigger is not None):
            return None
        active_keys = stop_active | take_profit_active
        candidates: list[tuple[int, str, Decimal, str]] = [
            item for item in triggered if item[3] in active_keys
        ]
        if time_trigger is not None:
            candidates.append((*time_trigger, "max_holding"))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        chosen = candidates[0]
        if len(candidates) > 1:
            self._event(
                ts,
                symbol,
                "exit_committee",
                chosen[1],
                json.dumps(
                    {
                        "joins": {
                            "stop": [item.join for item in stop_conditions],
                            "take_profit": [item.join for item in take_profit_conditions],
                        },
                        "triggers": list(dict.fromkeys(item[1] for item in candidates)),
                        "keys": list(dict.fromkeys(item[3] for item in candidates)),
                    },
                    ensure_ascii=False,
                ),
            )
        return (chosen[0], chosen[1], chosen[2])

    def _sell_position(
        self,
        ts: pd.Timestamp,
        day_index: int,
        symbol: str,
        position: Any,
        trigger: tuple[int, str, Decimal] | None,
    ) -> None:
        if trigger is None:
            return
        rules = self.exit_rules
        if rules is None:
            return
        reason, fill_base = trigger[1], trigger[2]
        quantity = position.available_quantity
        filled = self._place(
            ts,
            symbol,
            OrderSide.SELL,
            quantity,
            fill_base=fill_base,
            exit_reason=reason,
        )
        if filled <= 0:
            self._event(ts, symbol, "rolled_over", "unfilled_exit", f"{reason} 卖单未成交，顺延")
            return
        if self.account.positions[symbol].quantity <= 0:
            self._entry_index.pop(symbol, None)
            self._cooldown_until[symbol] = day_index + int(rules.cooldown_days or 0)

    def _mark_corporate_degraded(self, ts: pd.Timestamp, symbol: str, reason: str) -> None:
        message = f"corporate_action:{symbol}:{ts.date().isoformat()}:{reason}"
        if message not in self._corporate_degraded:
            self._corporate_degraded.append(message)
        self._event(ts, symbol, "corporate_action", "degraded", reason)

    def _record_corporate_skip(
        self,
        ts: pd.Timestamp,
        event: CorporateEvent,
        reason: str,
    ) -> None:
        self.account.corporate_actions.append(
            {
                "date": ts.date().isoformat(),
                "ex_date": event.ex_date.isoformat(),
                "symbol": event.symbol,
                "event_type": event.event_type,
                "status": "skipped",
                "reason": reason,
                "source": event.source,
                "quantity_before": self.account.positions[event.symbol].quantity,
                "quantity_after": self.account.positions[event.symbol].quantity,
                "shares_added": 0,
                "cash_delta": 0.0,
            }
        )

    def _apply_corporate_actions(self, ts: pd.Timestamp) -> None:
        """每个交易日撮合前按除权除息日处理公司行动。"""
        due: list[CorporateEvent] = []
        while (
            self._pending_corporate_events
            and self._pending_corporate_events[0].ex_date <= ts.date()
        ):
            due.append(self._pending_corporate_events.pop(0))
        groups: dict[tuple[str, date], list[CorporateEvent]] = {}
        for event in due:
            groups.setdefault((event.symbol, event.ex_date), []).append(event)
        for group in groups.values():
            self._apply_corporate_group(ts, group)

    def _apply_corporate_group(
        self,
        ts: pd.Timestamp,
        events: list[CorporateEvent],
    ) -> None:
        symbol = events[0].symbol
        position = self.account.positions.get(symbol)
        if position is None or position.quantity <= 0:
            return
        if any(
            (event.symbol, event.ex_date, event.event_type) in self._conflicted_corporate_keys
            for event in events
        ):
            self._mark_corporate_degraded(ts, symbol, "conflicting_events")
            for event in events:
                self._record_corporate_skip(ts, event, "conflicting_events")
            return
        if not self._has_raw_execution:
            self._mark_corporate_degraded(ts, symbol, "raw_price_unavailable")
            for event in events:
                self._record_corporate_skip(ts, event, "raw_price_unavailable")
            return
        try:
            combined = _combine_corporate_events(events)
        except CorporateActionError as exc:
            self._mark_corporate_degraded(ts, symbol, str(exc))
            for event in events:
                self._record_corporate_skip(ts, event, str(exc))
            return
        for event in combined:
            try:
                record = self.account.apply_corporate_event(
                    event,
                    dividend_tax_rate=Decimal(str(self.settings.dividend_tax_rate)),
                )
            except CorporateActionError as exc:
                self._mark_corporate_degraded(ts, symbol, str(exc))
                self._record_corporate_skip(ts, event, str(exc))
                continue
            if record.get("status") != "applied":
                if record.get("reason") == "insufficient_cash":
                    self._event(
                        ts,
                        symbol,
                        "corporate_action",
                        "allotment_rejected",
                        "配股资金不足，已拒配并保留原持仓",
                    )
                continue
            self._adjust_after_corporate_action(event)
            self._event(
                ts,
                symbol,
                "corporate_action",
                event.event_type,
                json.dumps(record, ensure_ascii=False, default=str),
            )

    def _adjust_after_corporate_action(self, event: CorporateEvent) -> None:
        """把止损/入场等价格层级同步到除权后的原始价。"""
        cash = Decimal("0")
        factor = Decimal("1")
        if event.event_type == "cash_div":
            cash = event.cash_per_share
        elif event.event_type in ("share_div", "transfer") and event.share_ratio > 0:
            factor = Decimal("1") / (Decimal("1") + event.share_ratio)
        elif event.event_type == "allotment":
            pre_close = Decimal(str(self.last_close.get(event.symbol, 0.0)))
            if pre_close > 0 and event.alloc_price is not None and event.alloc_ratio is not None:
                factor = (pre_close + event.alloc_ratio * event.alloc_price) / (
                    pre_close * (Decimal("1") + event.alloc_ratio)
                )

        def adjust(value: Decimal) -> Decimal:
            return ((value - cash) * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        for table in (self._stop_prices, self._initial_stops):
            if event.symbol in table and table[event.symbol] > 0:
                table[event.symbol] = adjust(table[event.symbol])
        for mode, level in list(self._stop_levels.get(event.symbol, {}).items()):
            if level > 0:
                self._stop_levels[event.symbol][mode] = adjust(level)
        if event.symbol in self._entry_prices:
            self._entry_prices[event.symbol] = float(
                adjust(Decimal(str(self._entry_prices[event.symbol])))
            )
        if event.symbol in self._high_since_entry:
            self._high_since_entry[event.symbol] = float(
                adjust(Decimal(str(self._high_since_entry[event.symbol])))
            )
        if event.symbol in self._symbol_peaks:
            self._symbol_peaks[event.symbol] = float(
                adjust(Decimal(str(self._symbol_peaks[event.symbol])))
            )
        if event.symbol in self.last_close:
            self.last_close[event.symbol] = float(
                adjust(Decimal(str(self.last_close[event.symbol])))
            )

    def _apply_exits(self, ts: pd.Timestamp, day_index: int) -> None:
        rules = self.exit_rules
        if rules is None:
            return
        stop_ratio = Decimal(str(rules.stop_loss)) if rules.stop_loss is not None else None
        r_multiple = Decimal(str(rules.take_profit_r)) if rules.take_profit_r is not None else None
        committee = rules.exit_stack is not None
        stack = set(rules.exit_stack or ())
        trailing_configured = rules.trailing_take_profit != "none"
        for symbol, position in list(self.account.positions.items()):
            if position.quantity <= 0:
                continue
            if position.buy_date is not None and ts.date() <= position.buy_date:
                continue  # T+1：买入当日不可卖
            bar = self._bar(ts, symbol)
            if bar is None:
                self._event(ts, symbol, "data_gap", "missing_bar", "退出检查缺当日 bar")
                continue
            entry_index = self._entry_index.get(symbol)
            avg_cost = position.avg_cost
            close_fill = bar.open if self.settings.deal == "T1_open" else bar.close
            if rules.uses_multi_exit():
                trigger = self._decide_multi_exit(ts, day_index, symbol, bar, close_fill, avg_cost)
                self._sell_position(ts, day_index, symbol, position, trigger)
                continue
            trigger: tuple[int, str, Decimal] | None = None
            triggers: list[tuple[int, str, Decimal]] = []

            if (
                rules.max_holding_days is not None
                and entry_index is not None
                and day_index - entry_index >= rules.max_holding_days
                and not (rules.time_stop_requires_below_1r and self._reached_1r(day_index, symbol))
            ):
                if committee:
                    triggers.append((4, "max_holding", close_fill))
                else:
                    trigger = (4, "max_holding", close_fill)

            if rules.stop_loss_mode == "donchian_10" and self._donchian_broken(
                ts, symbol, int(rules.donchian_window)
            ):
                if committee:
                    triggers.append((2, "donchian_exit", close_fill))
                elif trigger is None:
                    trigger = (2, "donchian_exit", close_fill)

            confirmed_modes: list[str] = []
            if rules.stop_loss_mode in _CONFIRMED_STOP_MODES:
                confirmed_modes.append(rules.stop_loss_mode)
            if committee:
                confirmed_modes.extend(mode for mode in _CONFIRMED_STOP_MODES if mode in stack)
            for mode in dict.fromkeys(confirmed_modes):
                broken = (
                    self._ma_break_broken(ts, symbol)
                    if mode == "ma_break"
                    else self._box_break_broken(ts, symbol)
                )
                if not broken:
                    continue
                if committee:
                    triggers.append((_EXIT_LAYERS[mode], mode, close_fill))
                elif trigger is None:
                    trigger = (_EXIT_LAYERS[mode], mode, close_fill)

            stop_price: Decimal | None = None
            if avg_cost > 0:
                stop_price = self._stop_prices.get(symbol)
                if stop_price is None and stop_ratio is not None:
                    stop_price = (avg_cost * (1 - stop_ratio)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
            if stop_price is not None and bar.low <= stop_price:
                initial = self._initial_stops.get(symbol)
                stop_reason = "stop_loss"
                if (
                    committee
                    and trailing_configured
                    and initial is not None
                    and stop_price > initial
                ):
                    stop_reason = "trailing_stop"
                stop_trigger = (
                    _EXIT_LAYERS[stop_reason],
                    stop_reason,
                    self._exit_fill_price(bar, stop_price),
                )
                if committee:
                    triggers.append(stop_trigger)
                elif trigger is None:
                    trigger = stop_trigger

            if stop_price is not None and r_multiple is not None:
                target = (avg_cost + r_multiple * (avg_cost - stop_price)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if bar.high >= target:
                    tp_trigger = (1, "take_profit", max(bar.open, target))
                    if committee:
                        triggers.append(tp_trigger)
                    elif trigger is None:
                        trigger = tp_trigger

            if (
                committee
                and rules.climax_exit
                and "climax_exit" in stack
                and self._climax_trigger(ts, symbol)
            ):
                triggers.append((1, "climax_exit", close_fill))

            if committee:
                if not triggers:
                    continue
                triggers.sort(key=lambda item: item[0])
                trigger = triggers[0]
                if len(triggers) > 1:
                    self._event(
                        ts,
                        symbol,
                        "exit_committee",
                        trigger[1],
                        json.dumps(
                            {"triggers": [item[1] for item in triggers]},
                            ensure_ascii=False,
                        ),
                    )

            if trigger is None:
                continue
            self._sell_position(ts, day_index, symbol, position, trigger)

    def _rebalance_hold(self, ts: pd.Timestamp, signals: list[Signal]) -> None:
        """持有型调仓：只补新入选，掉出 TopN 的持仓继续持有等退出规则。"""
        targets = {signal.symbol: float(signal.weight) for signal in signals}
        price_table = self.close_tbl if self.settings.deal == "current_bar" else self.open_tbl
        reference: dict[str, float] = {}
        for symbol in targets:
            price = self._lookup(price_table, ts, symbol)
            if price is None:
                price = self.last_close.get(symbol)
            if price is not None and price > 0:
                reference[symbol] = price

        day_index = self._day_positions[ts]
        total_value = self._mark(ts)
        held = [
            symbol for symbol, position in self.account.positions.items() if position.quantity > 0
        ]
        slots = max(0, self.strategy.config.selection.top_n - len(held))
        for symbol in sorted(targets, key=lambda item: targets[item], reverse=True):
            if slots <= 0:
                break
            position = self.account.positions.get(symbol)
            if position is not None and position.quantity > 0:
                continue  # 已持有：不因排名变化加减仓
            if self._cooldown_until.get(symbol, -1) >= day_index:
                continue
            price = reference.get(symbol)
            if price is None:
                continue
            if self.exit_rules is not None and self.exit_rules.d_max is not None:
                atr = self._atr(symbol, day_index, int(self.exit_rules.atr_window))
                if atr is not None and atr / price > self.exit_rules.d_max:
                    self._event(
                        ts,
                        symbol,
                        "suppressed",
                        "d_max",
                        f"ATR% {atr / price:.4f} > {self.exit_rules.d_max:.4f}",
                    )
                    continue
            target_qty = (
                int(targets[symbol] * total_value / price / self.settings.lot_size)
                * self.settings.lot_size
            )
            worst_rate = self._worst_buy_rate(symbol, ts.date())
            cash = float(self.account.cash)
            affordable = int(cash / (price * (1 + worst_rate)) / self.settings.lot_size)
            affordable *= self.settings.lot_size
            filled = self._place(
                ts,
                symbol,
                OrderSide.BUY,
                min(target_qty, affordable),
                reason="signal",
            )
            if filled > 0:
                slots -= 1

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
                # 回撤按持仓价格峰值计算（不按市值，避免加减仓数量变化造成的假回撤）；
                # 峰值以成本价为底，买入后一路下跌也能看出相对成本的最深浮亏。
                cost_price = float(position.avg_cost)
                peak = max(self._symbol_peaks.get(symbol, cost_price), cost_price, price)
                self._symbol_peaks[symbol] = peak
                if peak > 0:
                    drawdown = price / peak - 1
                    self._symbol_drawdown[symbol] = min(
                        self._symbol_drawdown.get(symbol, 0.0), drawdown
                    )
        return float(self.account.get_total_value(prices))

    def _symbol_stats(self) -> list[dict[str, Any]]:
        by_symbol: dict[str, list[dict[str, Any]]] = {}
        for trade in self.trades:
            by_symbol.setdefault(str(trade["symbol"]), []).append(trade)
        stats: list[dict[str, Any]] = []
        for symbol, rows in by_symbol.items():
            buys = [row for row in rows if row["side"] == "buy"]
            sells = [row for row in rows if row["side"] == "sell"]
            buy_amount = sum(float(row["price"]) * int(row["quantity"]) for row in buys)
            sell_amount = sum(float(row["price"]) * int(row["quantity"]) for row in sells)
            fees = sum(float(row["fee"]) for row in rows)
            pnls = [float(row["pnl"]) for row in sells if "pnl" in row]
            realized = sum(pnls)
            wins = [pnl for pnl in pnls if pnl > 0]
            losses = [pnl for pnl in pnls if pnl < 0]
            decided = len(wins) + len(losses)
            avg_win = sum(wins) / len(wins) if wins else None
            avg_loss = sum(abs(pnl) for pnl in losses) / len(losses) if losses else None
            holds = [int(row["holding_days"]) for row in sells if "holding_days" in row]
            position = self.account.positions.get(symbol)
            open_quantity = position.quantity if position is not None else 0
            open_pnl = 0.0
            if open_quantity > 0 and position is not None:
                last = self.last_close.get(symbol)
                if last is not None:
                    open_pnl = (last - float(position.avg_cost)) * open_quantity
            total_pnl = realized + open_pnl
            stats.append(
                {
                    "symbol": symbol,
                    "trades": len(rows),
                    "buys": len(buys),
                    "sells": len(sells),
                    "buy_amount": _finite(round(buy_amount, 2)),
                    "sell_amount": _finite(round(sell_amount, 2)),
                    "fees": _finite(round(fees, 2)),
                    "realized_pnl": _finite(round(realized, 2)),
                    "open_quantity": int(open_quantity),
                    "open_pnl": _finite(round(open_pnl, 2)),
                    "total_pnl": _finite(round(total_pnl, 2)),
                    "return_pct": _finite(total_pnl / buy_amount) if buy_amount > 0 else None,
                    "win_rate": _finite(len(wins) / decided) if decided else None,
                    "profit_loss_ratio": (
                        _finite(avg_win / avg_loss)
                        if avg_win is not None and avg_loss not in (None, 0)
                        else None
                    ),
                    "avg_holding_days": (_finite(sum(holds) / len(holds)) if holds else None),
                    "max_drawdown_pct": _finite(round(self._symbol_drawdown.get(symbol, 0.0), 6)),
                    "first_trade_date": rows[0]["trade_date"],
                    "last_trade_date": rows[-1]["trade_date"],
                }
            )
        return sorted(stats, key=lambda item: item["total_pnl"] or 0.0, reverse=True)

    def run(self) -> StrategyBacktestResult:
        for index, ts in enumerate(self.trading_days, start=1):
            if self.should_cancel is not None and self.should_cancel():
                raise BacktestCancelled(f"用户在 {ts.date()} 交易边界取消回测")
            self.account.update_date(ts.date())
            self._apply_corporate_actions(cast(pd.Timestamp, ts))
            if self.exit_rules is not None:
                self._apply_exits(cast(pd.Timestamp, ts), self._day_positions[ts])
            executions = self._schedule.get(ts)
            if executions:
                if self.exit_rules is not None:
                    self._rebalance_hold(cast(pd.Timestamp, ts), executions)
                else:
                    self._rebalance(ts, executions)
            self.nav_index.append(cast(pd.Timestamp, ts))
            self.nav_values.append(self._mark(cast(pd.Timestamp, ts)))
            self._update_trailing(cast(pd.Timestamp, ts))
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
        config = self.strategy.config
        degraded_factors = self.strategy.degraded_factor_flags()
        degraded_reasons: list[str] = []
        if config.degraded:
            degraded_reasons.append(str(config.degraded_reason or "degraded"))
        degraded_reasons.extend(
            f"{name}:{reason}" for name, reason in sorted(degraded_factors.items())
        )
        degraded_reasons.extend(self._corporate_degraded)
        return StrategyBacktestResult(
            config_name=config.name,
            config_hash=config.config_hash,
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
            exit_reasons=dict(self.exit_reasons),
            exit_rules=self.exit_rules_payload,
            symbol_stats=self._symbol_stats(),
            data_missing_flags=self.strategy.missing_factor_flags(
                self.settings.start, self.settings.end
            ),
            events=list(self.events),
            degraded=bool(degraded_reasons),
            degraded_reasons=degraded_reasons,
            degraded_factors=degraded_factors,
            corporate_actions=list(self.account.corporate_actions),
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
    rule_book: RuleBook | None = None,
) -> StrategyBacktestResult:
    """运行一次配置化策略回测。"""
    if rebalance not in REBALANCE_FREQUENCIES:
        raise ValueError(f"未知调仓频率 {rebalance!r}，可选 {list(REBALANCE_FREQUENCIES)}")
    if rule_book is not None:
        settings = replace(settings, rule_book=rule_book)
    return _Runner(
        strategy,
        bars,
        benchmark,
        settings,
        rebalance,
        should_cancel=should_cancel,
        on_progress=on_progress,
    ).run()
