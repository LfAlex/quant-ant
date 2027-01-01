"""rqalpha 语义对照器（ADR-0001 B1 决策）。

规格：详细设计 §8.2
- 本地 PG/Parquet 日线经 AbstractDataSource 喂入 rqalpha
- 同信号、同区间、同初始现金跑双引擎
- 只断言四条行为语义：涨停不可买、跌停不可卖、停牌不可交易、T+1 禁卖日
- 不比较逐笔盈亏
- rqalpha 不配置 benchmark（规避 issue #917）；基准收益由自研绩效模块计算
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import numpy as np
import pandas as pd
from rqalpha.const import INSTRUMENT_TYPE, SIDE, TRADING_CALENDAR_TYPE
from rqalpha.core.events import EVENT
from rqalpha.interface import AbstractDataSource, AbstractMod
from rqalpha.model.instrument import Instrument

from quant.backtest.engine import BacktestEngine, BacktestResult
from quant.backtest.performance import PerformanceCalculator
from quant.data.adjust import CorporateEvent
from quant.fees import FeeCalculator
from quant.matcher import DealTiming, MarketRule, Matcher, Order, OrderSide

REQUIRED_BEHAVIORS = (
    "limit_up_buy",
    "limit_down_sell",
    "suspended",
    "t1_same_day",
)

_SUFFIX_TO_RQALPHA = {"SH": "XSHG", "SZ": "XSHE", "BJ": "BJSE"}
_RQALPHA_TO_SUFFIX = {v: k for k, v in _SUFFIX_TO_RQALPHA.items()}
_EXCHANGE_BY_SUFFIX = {"SH": "XSHG", "SZ": "XSHE", "BJ": "BJSE"}

_BAR_DTYPE = np.dtype(
    [
        ("datetime", "u8"),
        ("open", "f8"),
        ("close", "f8"),
        ("high", "f8"),
        ("low", "f8"),
        ("volume", "f8"),
        ("total_turnover", "f8"),
        ("limit_up", "f8"),
        ("limit_down", "f8"),
        ("prev_close", "f8"),
    ]
)

_REQUIRED_COLUMNS = ("trade_date", "symbol", "open", "high", "low", "close", "volume")

# rqalpha interface 要求的分红/拆股结构化数组字段
_DIVIDEND_DTYPE = np.dtype(
    [
        ("book_closure_date", "<i8"),
        ("announcement_date", "<i8"),
        ("dividend_cash_before_tax", "<f8"),
        ("ex_dividend_date", "<i8"),
        ("payable_date", "<i8"),
        ("round_lot", "<f8"),
    ]
)
_SPLIT_DTYPE = np.dtype([("ex_date", "<i8"), ("split_factor", "<f8")])

# corporate_event.cash_per_share 是每股税前现金；rqalpha 用
# dividend_cash_before_tax / round_lot 还原每股分红，故 round_lot 取 1 保持口径。
_ROUND_LOT_SHARES = 1.0
_PAYABLE_LAG_DAYS = 3


def to_rqalpha_symbol(symbol: str) -> str:
    """600000.SH -> 600000.XSHG。"""
    code, _, suffix = symbol.partition(".")
    suffix = suffix.upper()
    if not code or suffix not in _SUFFIX_TO_RQALPHA:
        raise ValueError(f"无法识别的 A 股代码: {symbol}")
    return f"{code}.{_SUFFIX_TO_RQALPHA[suffix]}"


def from_rqalpha_symbol(symbol: str) -> str:
    """600000.XSHG -> 600000.SH。"""
    code, _, suffix = symbol.partition(".")
    suffix = suffix.upper()
    if not code or suffix not in _RQALPHA_TO_SUFFIX:
        raise ValueError(f"无法识别的 rqalpha 代码: {symbol}")
    return f"{code}.{_RQALPHA_TO_SUFFIX[suffix]}"


def _limit_ratio(symbol: str) -> Decimal:
    code, _, suffix = symbol.partition(".")
    suffix = suffix.upper()
    if suffix == "BJ":
        return Decimal("0.30")
    if code.startswith(("300", "301", "688", "689")):
        return Decimal("0.20")
    return Decimal("0.10")


def _limit_prices(symbol: str, pre_close: Decimal) -> tuple[Decimal, Decimal]:
    ratio = _limit_ratio(symbol)
    limit_up = (pre_close * (1 + ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    limit_down = (pre_close * (1 - ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return limit_up, limit_down


def _compact_date_int(value: Any) -> int:
    """任意日期表示 -> YYYYMMDD。"""
    if isinstance(value, (int, np.integer)):
        number = int(value)
        return number // 1000000 if number > 100000000 else number
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.year * 10000 + value.month * 100 + value.day
    raise TypeError(f"不支持的日期类型: {type(value)!r}")


def _bar_datetime_int(value: Any) -> int:
    """任意日期表示 -> YYYYMMDD000000（rqalpha bar datetime 格式）。"""
    return _compact_date_int(value) * 1000000


def _as_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _normalize_bars(bars: pd.DataFrame) -> pd.DataFrame:
    missing = [column for column in _REQUIRED_COLUMNS if column not in bars.columns]
    if missing:
        raise ValueError(f"bars 缺少列 {missing}")

    frame = bars.copy()
    timestamps = cast(Any, pd.to_datetime(frame["trade_date"], errors="raise"))
    frame["trade_date"] = timestamps.dt.date
    frame["symbol"] = frame["symbol"].astype(str)

    numeric_columns = ["open", "high", "low", "close", "volume"]
    if "pre_close" not in frame.columns:
        frame["pre_close"] = frame["close"]
    numeric_columns.append("pre_close")
    for column in numeric_columns:
        frame[column] = pd.to_numeric(frame[column], errors="raise")

    if "is_suspended" not in frame.columns:
        frame["is_suspended"] = False
    frame["is_suspended"] = frame["is_suspended"].fillna(False).astype(bool)

    duplicated = frame.duplicated(subset=["symbol", "trade_date"])
    if bool(duplicated.any()):
        raise ValueError("bars 存在重复的 (symbol, trade_date)")

    for symbol in frame["symbol"].unique():
        to_rqalpha_symbol(str(symbol))

    out = frame.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    return cast(pd.DataFrame, out)


@dataclass(frozen=True)
class ParitySignal:
    """一条用于对照的交易指令。"""

    signal_id: str
    trade_date: date
    symbol: str
    side: OrderSide
    quantity: int
    behavior: str
    expected_fill: bool


@dataclass
class ParityCheck:
    """单条信号的对照结果。"""

    signal_id: str
    behavior: str
    trade_date: str
    symbol: str
    side: str
    expected_fill: bool
    quant_filled: bool
    rqalpha_filled: bool

    @property
    def passed(self) -> bool:
        return self.expected_fill == self.quant_filled == self.rqalpha_filled

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_id": self.signal_id,
            "behavior": self.behavior,
            "trade_date": self.trade_date,
            "symbol": self.symbol,
            "side": self.side,
            "expected_fill": self.expected_fill,
            "quant_filled": self.quant_filled,
            "rqalpha_filled": self.rqalpha_filled,
            "passed": self.passed,
        }


class ParityGateError(AssertionError):
    """行为语义不一致。"""

    def __init__(self, report: ParityReport):
        self.report = report
        differences = json.dumps(report.differences, ensure_ascii=False, indent=2)
        super().__init__(f"rqalpha 语义对照未通过，差异如下：\n{differences}")


@dataclass
class ParityReport:
    """对照报告。"""

    start_date: date
    end_date: date
    initial_cash: Decimal
    checks: list[ParityCheck]
    quant_trades: list[dict[str, Any]]
    rqalpha_trades: list[dict[str, Any]]
    rqalpha_benchmark_configured: bool
    benchmark: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    @property
    def differences(self) -> list[dict[str, Any]]:
        return [check.to_dict() for check in self.checks if not check.passed]

    @property
    def behavior_summary(self) -> dict[str, dict[str, Any]]:
        summary: dict[str, dict[str, Any]] = {}
        for check in self.checks:
            bucket = summary.setdefault(
                check.behavior,
                {"signals": 0, "failures": 0, "passed": True},
            )
            bucket["signals"] += 1
            if not check.passed:
                bucket["failures"] += 1
                bucket["passed"] = False
        return summary

    @property
    def required_behaviors_covered(self) -> bool:
        summary = self.behavior_summary
        return all(
            behavior in summary and summary[behavior]["passed"] for behavior in REQUIRED_BEHAVIORS
        )

    def assert_parity(self) -> None:
        if not self.required_behaviors_covered:
            raise ParityGateError(self)
        if not self.passed:
            raise ParityGateError(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "initial_cash": str(self.initial_cash),
            "passed": self.passed,
            "required_behaviors_covered": self.required_behaviors_covered,
            "rqalpha_benchmark_configured": self.rqalpha_benchmark_configured,
            "benchmark": self.benchmark,
            "behaviors": self.behavior_summary,
            "checks": [check.to_dict() for check in self.checks],
            "differences": self.differences,
            "quant_trades": self.quant_trades,
            "rqalpha_trades": self.rqalpha_trades,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target


class LocalBarDataSource(AbstractDataSource):
    """把本地日线 DataFrame 适配为 rqalpha 数据源。"""

    def __init__(
        self,
        bars: pd.DataFrame,
        events: Sequence[CorporateEvent] | None = None,
        *,
        price_basis: str = "raw",
    ) -> None:
        """events：corporate_event 表事件，供 rqalpha 自行处理除权除息/送转。

        喂入的价格必须是不复权原始价——rqalpha 会按事件再调整一次，
        用复权价 + 事件 = 双重调整，直接拒绝而不是静默算错。
        """
        if price_basis != "raw":
            raise ValueError(
                f"rqalpha 对照必须使用不复权价（price_basis='raw'），收到 {price_basis!r}"
            )
        frame = _normalize_bars(bars)
        self._frame = frame
        self._arrays: dict[str, np.ndarray] = {}
        self._positions: dict[str, dict[int, int]] = {}
        self._suspended: dict[str, set[int]] = {}
        self._instruments: dict[str, Instrument] = {}
        self._canonical_to_oid: dict[str, str] = {}
        self._oid_to_canonical: dict[str, str] = {}
        self._events_by_symbol: dict[str, list[CorporateEvent]] = {}
        self._dividends: dict[str, np.ndarray] = {}
        self._splits: dict[str, np.ndarray] = {}
        self.skipped_allotments = 0
        for event in events or ():
            self._events_by_symbol.setdefault(event.symbol, []).append(event)
        self._trading_dates = pd.DatetimeIndex(
            sorted(set(cast(Iterable[date], frame["trade_date"].unique())))
        )
        self._build()

    def _build(self) -> None:
        frame = self._frame
        for raw_symbol, group in frame.groupby("symbol", sort=True):
            symbol = str(raw_symbol)
            oid = to_rqalpha_symbol(symbol)
            ordered = group.sort_values("trade_date")
            records = np.zeros(len(ordered), dtype=_BAR_DTYPE)
            positions: dict[int, int] = {}
            suspended: set[int] = set()

            for index, raw_row in enumerate(ordered.itertuples(index=False)):
                row = cast(Any, raw_row)
                day = cast(date, row.trade_date)
                compact = day.year * 10000 + day.month * 100 + day.day
                pre_close = _as_decimal(row.pre_close)
                limit_up, limit_down = _limit_prices(symbol, pre_close)
                volume = float(row.volume)
                records["datetime"][index] = compact * 1000000
                records["open"][index] = float(row.open)
                records["close"][index] = float(row.close)
                records["high"][index] = float(row.high)
                records["low"][index] = float(row.low)
                records["volume"][index] = volume
                records["total_turnover"][index] = float(row.close) * volume
                records["limit_up"][index] = float(limit_up)
                records["limit_down"][index] = float(limit_down)
                records["prev_close"][index] = float(pre_close)
                positions[compact] = index
                if bool(row.is_suspended):
                    suspended.add(compact)

            self._arrays[oid] = records
            self._positions[oid] = positions
            self._suspended[oid] = suspended
            self._canonical_to_oid[symbol] = oid
            self._oid_to_canonical[oid] = symbol
            self._instruments[oid] = self._make_instrument(symbol, oid, ordered)
            self._attach_corporate_actions(symbol, oid)

    def _attach_corporate_actions(self, symbol: str, oid: str) -> None:
        """corporate_event → rqalpha 分红/拆股结构化数组。

        corporate_event 未存股权登记日与派息日：登记日近似取除权日前一自然日，
        派息日近似取除权日 + 3 自然日（只影响 rqalpha 侧现金入账时点，不影响成交断言）。
        配股（allotment）rqalpha bundle 无对应字段，计数后跳过。
        """
        events = self._events_by_symbol.get(symbol)
        if not events:
            return

        dividends: list[tuple[int, int, float, int, int, float]] = []
        splits: list[tuple[int, float]] = []
        for event in sorted(events, key=lambda item: item.ex_date):
            if event.event_type == "cash_div" and event.cash_per_share:
                ex_int = _compact_date_int(event.ex_date)
                announcement = (
                    _compact_date_int(event.announce_date) if event.announce_date else ex_int
                )
                dividends.append(
                    (
                        _compact_date_int(event.ex_date - timedelta(days=1)),
                        announcement,
                        float(event.cash_per_share),
                        ex_int,
                        _compact_date_int(event.ex_date + timedelta(days=_PAYABLE_LAG_DAYS)),
                        _ROUND_LOT_SHARES,
                    )
                )
            elif event.event_type in ("share_div", "transfer") and event.share_ratio:
                splits.append((_bar_datetime_int(event.ex_date), 1.0 + float(event.share_ratio)))
            elif event.event_type == "allotment":
                self.skipped_allotments += 1

        if dividends:
            self._dividends[oid] = np.array(dividends, dtype=_DIVIDEND_DTYPE)
        if splits:
            self._splits[oid] = np.array(splits, dtype=_SPLIT_DTYPE)

    def _make_instrument(self, symbol: str, oid: str, ordered: pd.DataFrame) -> Instrument:
        code, _, suffix = symbol.partition(".")
        listed = cast(date, ordered["trade_date"].iloc[0])
        payload = {
            "order_book_id": oid,
            "symbol": code,
            "type": "CS",
            "exchange": _EXCHANGE_BY_SUFFIX[suffix.upper()],
            "board_type": "MainBoard",
            "listed_date": listed.isoformat(),
            "de_listed_date": "2999-12-31",
            "market_tplus": 1,
            "round_lot": 100,
            "status": "Active",
            "special_type": "Normal",
            "sector_code": "",
            "sector_code_name": "",
            "industry_code": "",
            "industry_name": "",
            "concept_names": [],
            "trading_code": code,
        }
        return Instrument(payload)

    def _resolve_oid(self, id_or_sym: str) -> str | None:
        if id_or_sym in self._instruments:
            return id_or_sym
        return self._canonical_to_oid.get(id_or_sym)

    def get_instruments(
        self,
        id_or_syms: Iterable[str] | None = None,
        types: Iterable[INSTRUMENT_TYPE] | None = None,
    ) -> Iterable[Instrument]:
        if id_or_syms is not None:
            seen: set[str] = set()
            for value in id_or_syms:
                oid = self._resolve_oid(value)
                if oid is not None and oid not in seen:
                    seen.add(oid)
                    yield self._instruments[oid]
            return
        allowed = set(types) if types is not None else None
        for instrument in self._instruments.values():
            if allowed is None or instrument.type in allowed:
                yield instrument

    def get_trading_calendars(self) -> dict[TRADING_CALENDAR_TYPE, pd.DatetimeIndex]:
        return {TRADING_CALENDAR_TYPE.CN_STOCK: self._trading_dates}

    def get_yield_curve(self, start_date: Any, end_date: Any, tenor: Any = None) -> None:
        """无风险收益率曲线：本地库未存国债收益率，返回 None（rqalpha 按 0 处理）。

        对照只断言成交语义，不使用无风险利率；若后续接入利率源在此补齐。
        """
        return None

    def get_dividend(self, instrument: Instrument) -> np.ndarray | None:
        """结构化分红数组（无分红记录返回 None）。"""
        return self._dividends.get(instrument.order_book_id)

    def get_split(self, instrument: Instrument) -> np.ndarray | None:
        """结构化拆股/送转数组（无事件返回 None）。"""
        return self._splits.get(instrument.order_book_id)

    def get_bar(self, instrument: Instrument, dt: Any, frequency: str) -> Any:
        if frequency != "1d":
            raise NotImplementedError(f"LocalBarDataSource 仅支持日线，收到 {frequency}")
        oid = instrument.order_book_id
        records = self._arrays.get(oid)
        positions = self._positions.get(oid)
        if records is None or positions is None:
            return None
        index = positions.get(_compact_date_int(dt))
        if index is None:
            return None
        return records[index]

    def get_open_auction_bar(self, instrument: Instrument, dt: Any) -> dict[str, Any] | None:
        bar = self.get_bar(instrument, dt, "1d")
        if bar is None:
            return None
        payload = {
            key: bar[key]
            for key in ("datetime", "open", "limit_up", "limit_down", "volume", "total_turnover")
        }
        payload["last"] = payload["open"]
        return payload

    def get_open_auction_volume(self, instrument: Instrument, dt: Any) -> float:
        bar = self.get_open_auction_bar(instrument, dt)
        if bar is None:
            return float("nan")
        return float(bar["volume"])

    def history_bars(
        self,
        instrument: Instrument,
        bar_count: int | None,
        frequency: str,
        fields: str | list[str] | None,
        dt: datetime,
        skip_suspended: bool = True,
        include_now: bool = False,
        adjust_type: str = "pre",
        adjust_orig: datetime | None = None,
    ) -> Any:
        if frequency != "1d":
            raise NotImplementedError(f"LocalBarDataSource 仅支持日线，收到 {frequency}")
        records = self._arrays.get(instrument.order_book_id)
        if records is None or len(records) == 0:
            return np.empty(0, dtype=_BAR_DTYPE)

        view = records[records["volume"] > 0] if skip_suspended else records
        end = int(view["datetime"].searchsorted(_bar_datetime_int(dt), side="right"))
        start = 0 if bar_count is None else max(0, end - int(bar_count))
        result = view[start:end]
        if fields is None:
            return result
        if isinstance(fields, str):
            return result[fields]
        missing = [name for name in fields if name not in (result.dtype.names or ())]
        if missing:
            raise ValueError(f"history_bars 不支持字段 {missing}")
        return cast(Any, result)[list(fields)]

    def is_suspended(self, order_book_id: str, dates: Sequence[Any]) -> list[bool]:
        oid = self._resolve_oid(order_book_id)
        if oid is None:
            return [False] * len(dates)
        suspended = self._suspended[oid]
        return [_compact_date_int(item) in suspended for item in dates]

    def is_st_stock(self, order_book_id: str, dates: Sequence[Any]) -> list[bool]:
        return [False] * len(dates)

    def available_data_range(self, frequency: str) -> tuple[date, date]:
        days = cast(Any, self._frame["trade_date"])
        return days.min(), days.max()

    def get_trading_minutes_for(
        self,
        instrument: Instrument,
        trading_dt: datetime,
    ) -> list[datetime]:
        return []

    def current_snapshot(self, instrument: Instrument, frequency: str, dt: Any) -> None:
        raise NotImplementedError("LocalBarDataSource 不支持分钟快照")


@dataclass
class _ActiveRun:
    data_source: LocalBarDataSource
    trades: list[dict[str, Any]] = field(default_factory=list)


_ACTIVE_RUN: _ActiveRun | None = None


def _record_trade(event: Any) -> None:
    if _ACTIVE_RUN is None:
        return
    trade = event.trade
    _ACTIVE_RUN.trades.append(
        {
            "trade_date": trade.trading_datetime.date().isoformat(),
            "symbol": from_rqalpha_symbol(trade.order_book_id),
            "side": "buy" if trade.side == SIDE.BUY else "sell",
            "quantity": int(trade.last_quantity),
            "price": float(trade.last_price),
        }
    )


class _ParityDataSourceMod(AbstractMod):
    """把 LocalBarDataSource 注入 rqalpha，并收集成交事件。"""

    def start_up(self, env: Any, mod_config: Any) -> None:
        if _ACTIVE_RUN is None:
            raise RuntimeError("rqalpha 语义对照数据源尚未注入")
        env.set_data_source(_ACTIVE_RUN.data_source)
        env.event_bus.add_listener(EVENT.TRADE, _record_trade)

    def tear_down(self, code: Any, exception: BaseException | None = None) -> None:
        return None


def load_mod() -> AbstractMod:
    return _ParityDataSourceMod()


__config__ = {"enabled": True, "priority": 0}


class _ScheduleStrategy:
    """把信号表转成自研引擎可执行的策略。"""

    def __init__(self, signals: Sequence[ParitySignal]):
        self._signals = list(signals)

    def generate_signals(
        self,
        trade_date: date,
        bars: pd.DataFrame,
        account: Any,
    ) -> list[Order]:
        return [
            Order(
                order_id=signal.signal_id,
                symbol=signal.symbol,
                side=signal.side,
                quantity=signal.quantity,
                order_date=trade_date,
            )
            for signal in self._signals
            if signal.trade_date == trade_date
        ]


def _rqalpha_source_code(signals: Sequence[ParitySignal]) -> str:
    entries = [
        {
            "date": signal.trade_date.isoformat(),
            "symbol": to_rqalpha_symbol(signal.symbol),
            "quantity": signal.quantity if signal.side == OrderSide.BUY else -signal.quantity,
        }
        for signal in signals
    ]
    payload = json.dumps(entries)
    return (
        "import json\n"
        f"SCHEDULE = json.loads({payload!r})\n"
        "\n"
        "def handle_bar(context, bar_dict):\n"
        "    current = context.now.date().isoformat()\n"
        "    for item in SCHEDULE:\n"
        "        if item['date'] == current:\n"
        "            order_shares(item['symbol'], item['quantity'])\n"
    )


def _zero_fee_rule(market: str, limit_ratio: Decimal) -> MarketRule:
    return MarketRule(
        market=market,
        limit_ratio=limit_ratio,
        commission_rate=Decimal("0"),
        min_commission=Decimal("0"),
        stamp_tax_rate=Decimal("0"),
        transfer_fee_rate=Decimal("0"),
        first_day_no_limit=True,
    )


def _run_quant_engine(
    bars: pd.DataFrame,
    signals: Sequence[ParitySignal],
    start_date: date,
    end_date: date,
    initial_cash: Decimal,
) -> BacktestResult:
    matcher = Matcher(
        deal_timing=DealTiming.CURRENT_BAR,
        participation_rate_cap=Decimal("1"),
    )
    fees = FeeCalculator()
    market_rules = (
        ("SH", Decimal("0.10")),
        ("SZ", Decimal("0.10")),
        ("BJ", Decimal("0.30")),
    )
    for market, ratio in market_rules:
        rule = _zero_fee_rule(market, ratio)
        matcher.register_market_rule(rule)
        fees.register_market_rule(rule)

    engine = BacktestEngine(
        strategy=_ScheduleStrategy(signals),
        initial_cash=initial_cash,
        matcher=matcher,
        fee_calculator=fees,
    )
    return engine.run(bars, start_date, end_date)


def _rqalpha_config(start_date: date, end_date: date, initial_cash: Decimal) -> Any:
    from rqalpha.utils.config import parse_config

    config_args = {
        "base": {
            "start_date": start_date,
            "end_date": end_date,
            "frequency": "1d",
            "run_type": "b",
            "accounts": {"stock": float(initial_cash)},
            "benchmark": None,
            "capital_gain_tax_rate": 0,
        },
        "mod": {
            "parity": {"enabled": True, "lib": __name__, "priority": 0},
            "sys_analyser": {"enabled": False},
            "sys_progress": {"enabled": False},
            "sys_risk": {"enabled": False},
            "sys_scheduler": {"enabled": False},
            "sys_simulation": {
                "enabled": True,
                "matching_type": "current_bar",
                "slippage": 0,
                "volume_limit": False,
                "inactive_limit": True,
                "price_limit": True,
            },
            "sys_transaction_cost": {
                "enabled": True,
                "stock_commission_multiplier": 0,
                "stock_min_commission": 0,
                "tax_multiplier": 0,
            },
        },
        "extra": {"log_level": "error"},
    }
    return parse_config(config_args)


def _run_rqalpha_engine(
    bars: pd.DataFrame,
    signals: Sequence[ParitySignal],
    start_date: date,
    end_date: date,
    initial_cash: Decimal,
    events: Sequence[CorporateEvent] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    global _ACTIVE_RUN
    from rqalpha import main as rqalpha_main
    from rqalpha.utils.logger import user_system_log

    config = _rqalpha_config(start_date, end_date, initial_cash)
    benchmark_configured = getattr(config.base, "benchmark", None) is not None
    active = _ActiveRun(data_source=LocalBarDataSource(bars, events))
    _ACTIVE_RUN = active
    try:
        # RQAlpha 6.4.1 仍调用 Logbook 已弃用的 warn，保留原级别和拒单原因。
        with patch.object(user_system_log, "warn", user_system_log.warning):
            rqalpha_main.run(config, source_code=_rqalpha_source_code(signals))
    finally:
        _ACTIVE_RUN = None
    return active.trades, benchmark_configured


def _trade_rows(result: BacktestResult) -> list[dict[str, Any]]:
    return [
        {
            "trade_date": trade.trade_date.isoformat(),
            "symbol": trade.symbol,
            "side": trade.side,
            "quantity": trade.quantity,
            "price": float(trade.price),
        }
        for trade in result.trades
    ]


def _fill_keys(rows: Iterable[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {(str(row["trade_date"]), str(row["symbol"]), str(row["side"])) for row in rows}


def _normalize_benchmark(benchmark: pd.Series) -> pd.Series:
    values = cast(Any, pd.to_numeric(benchmark, errors="coerce"))
    index = cast(Any, pd.DatetimeIndex(pd.to_datetime(benchmark.index))).normalize()
    series = pd.Series(values.to_numpy(), index=index, dtype=float)
    unique = ~series.index.duplicated(keep="last")
    return cast(pd.Series, series.loc[unique].dropna().sort_index())


def _benchmark_section(
    daily_returns: pd.Series,
    benchmark: pd.Series | None,
) -> dict[str, Any]:
    section: dict[str, Any] = {
        "computed_by": "quant.backtest.performance",
        "daily_returns": {},
        "information_ratio": None,
    }
    if benchmark is None:
        return section

    normalized = _normalize_benchmark(benchmark)
    benchmark_returns = normalized.pct_change().fillna(0)
    section["daily_returns"] = {
        cast(pd.Timestamp, index).date().isoformat(): float(value)
        for index, value in benchmark_returns.items()
    }
    calculator = PerformanceCalculator()
    section["information_ratio"] = calculator.calculate_information_ratio(
        daily_returns,
        benchmark_returns,
    )
    return section


def run_parity(
    bars: pd.DataFrame,
    signals: Sequence[ParitySignal],
    initial_cash: Decimal = Decimal("1000000"),
    benchmark: pd.Series | None = None,
    events: Sequence[CorporateEvent] | None = None,
) -> ParityReport:
    """双引擎跑同一信号表，返回行为语义对照报告。

    events（corporate_event 表事件）只喂 rqalpha 侧：它据此处理除权除息与送转。
    自研引擎消费价格序列（复权口径由调用方决定），因此两侧仅在**无事件区间**
    或调用方传入不复权价时才可比。
    """
    if not signals:
        raise ValueError("signals 不能为空")

    frame = _normalize_bars(bars)
    signal_list = list(signals)
    known_symbols = set(cast(Iterable[str], frame["symbol"].unique()))
    known_dates = set(cast(Iterable[date], frame["trade_date"].unique()))
    for signal in signal_list:
        if signal.symbol not in known_symbols:
            raise ValueError(f"信号 {signal.signal_id} 的标的无本地行情: {signal.symbol}")
        if signal.trade_date not in known_dates:
            raise ValueError(f"信号 {signal.signal_id} 的日期无本地行情: {signal.trade_date}")

    start_date = min(known_dates)
    end_date = max(known_dates)

    quant_result = _run_quant_engine(frame, signal_list, start_date, end_date, initial_cash)
    rqalpha_trades, benchmark_configured = _run_rqalpha_engine(
        frame,
        signal_list,
        start_date,
        end_date,
        initial_cash,
        events,
    )

    quant_rows = _trade_rows(quant_result)
    quant_fills = _fill_keys(quant_rows)
    rqalpha_fills = _fill_keys(rqalpha_trades)

    checks = []
    for signal in signal_list:
        key = (signal.trade_date.isoformat(), signal.symbol, signal.side.value)
        checks.append(
            ParityCheck(
                signal_id=signal.signal_id,
                behavior=signal.behavior,
                trade_date=signal.trade_date.isoformat(),
                symbol=signal.symbol,
                side=signal.side.value,
                expected_fill=signal.expected_fill,
                quant_filled=key in quant_fills,
                rqalpha_filled=key in rqalpha_fills,
            )
        )

    benchmark_payload = _benchmark_section(quant_result.daily_returns, benchmark)
    benchmark_payload["configured_in_rqalpha"] = benchmark_configured

    return ParityReport(
        start_date=start_date,
        end_date=end_date,
        initial_cash=initial_cash,
        checks=checks,
        quant_trades=quant_rows,
        rqalpha_trades=rqalpha_trades,
        rqalpha_benchmark_configured=benchmark_configured,
        benchmark=benchmark_payload,
    )
