"""A 股日线双盲训练：冻结样本、逐根推进、交易结算与安全投影。"""

from __future__ import annotations

import random
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast

import pandas as pd

from quant.core.numeric import numeric_series
from quant.data.adjust import CorporateEvent
from quant.data.minute_store import normalize_minute_frame
from quant.data.minutes import aggregate_minute_bars
from quant.factor.indicators import MA_WINDOWS, add_technical_indicators, normalize_ma_windows
from quant.fees import FeeBreakdown, create_default_fee_calculator
from quant.matcher import MarketRule, OrderSide
from quant.stock_detail import build_kline, estimate_chip_distribution

TOTAL_BARS = 150
TOTAL_BAR_OPTIONS = (60, 90, 150)
INITIAL_VISIBLE_BARS = 60
INDICATOR_WARMUP_BARS = 60
LOT_SIZE = 100
INITIAL_CASH = Decimal("10000")
TrainingAction = Literal["buy", "sell", "hold"]
TrainingPeriod = Literal["day", "week", "month", "intraday", "5", "10", "15", "30", "60"]
TrainingPosition = Literal["full", "half", "third", "quarter"]
BASE_PERIODS = ("day", "week", "month")
MINUTE_PERIODS = ("5", "10", "15", "30", "60")
V5_PERIODS = ("intraday", *BASE_PERIODS, *MINUTE_PERIODS)
POSITION_PARTS: dict[TrainingPosition, tuple[int, int]] = {
    "full": (1, 1),
    "half": (1, 2),
    "third": (1, 3),
    "quarter": (1, 4),
}

TRAINING_CONFIG: dict[str, Any] = {
    "period": "day",
    "adjust": "raw",
    "total_bars": TOTAL_BARS,
    "initial_visible_bars": INITIAL_VISIBLE_BARS,
    "indicator_warmup_bars": INDICATOR_WARMUP_BARS,
    "initial_cash": "10000",
    "lot_size": LOT_SIZE,
    "position": "long_only_selectable_position",
    "deal": "current_close",
    "commission_rate": "0.0003",
    "min_commission": "5",
    "stamp_tax_rate": "0.0005",
    "slippage": "0",
}


class TrainingError(ValueError):
    """训练数据或状态错误。"""


class TrainingConflict(TrainingError):
    """非法操作或 revision 冲突，会话保持不变。"""


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _number(value: Any) -> float | None:
    return None if value is None or pd.isna(value) else float(value)


def _fee_calculator() -> Any:
    calculator = create_default_fee_calculator()
    for market, transfer_rate in (("SH", "0.00002"), ("SZ", "0"), ("BJ", "0")):
        calculator.register_market_rule(
            MarketRule(
                market=market,
                limit_ratio=Decimal("0.30" if market == "BJ" else "0.10"),
                commission_rate=Decimal("0.0003"),
                min_commission=Decimal("5"),
                stamp_tax_rate=Decimal("0.0005"),
                transfer_fee_rate=Decimal(transfer_rate),
                first_day_no_limit=True,
            )
        )
    return calculator


def calculate_fee(
    symbol: str, action: Literal["buy", "sell"], price: Decimal, quantity: int
) -> FeeBreakdown:
    side = OrderSide.BUY if action == "buy" else OrderSide.SELL
    return _fee_calculator().calculate_fee(symbol, side, price, quantity)


def max_affordable_quantity(symbol: str, cash: Decimal, price: Decimal) -> int:
    """按现金和全部买入费用计算可负担的最大整手数量。"""
    if price <= 0:
        return 0
    quantity = int(cash / (price * LOT_SIZE)) * LOT_SIZE
    while quantity > 0:
        fee = calculate_fee(symbol, "buy", price, quantity)
        if price * quantity + fee.total <= cash:
            return quantity
        quantity -= LOT_SIZE
    return 0


def _fee_dict(fee: FeeBreakdown) -> dict[str, float]:
    return {
        "commission": float(fee.commission),
        "stamp_tax": float(fee.stamp_tax),
        "transfer_fee": float(fee.transfer_fee),
        "total": float(fee.total),
    }


def _valid_daily(raw: pd.DataFrame) -> pd.DataFrame:
    required = {"date", "open", "high", "low", "close", "volume"}
    if raw.empty or not required.issubset(raw.columns):
        return pd.DataFrame()
    frame = raw.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.date
    for column in ("open", "high", "low", "close", "volume", "amount"):
        if column in frame:
            frame[column] = numeric_series(frame[column])
    frame = frame.dropna(subset=["date", "open", "high", "low", "close", "volume"])
    valid = (frame[["open", "high", "low", "close"]] > 0).all(axis=1)
    valid &= frame["volume"] >= 0
    valid &= frame["high"] >= frame[["open", "close", "low"]].max(axis=1)
    valid &= frame["low"] <= frame[["open", "close", "high"]].min(axis=1)
    if "tradestatus" in frame:
        valid &= numeric_series(frame["tradestatus"]).fillna(0) == 1
    return (
        frame.loc[valid]
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )


def _validate_period(period: str) -> TrainingPeriod:
    if period not in V5_PERIODS:
        raise TrainingError(f"不支持的训练周期：{period}")
    return period  # type: ignore[return-value]


def _period_key(value: Any, period: TrainingPeriod) -> Any:
    if period == "day":
        return value
    timestamp = cast(pd.Timestamp, pd.Timestamp(value))
    return timestamp.to_period("W-FRI" if period == "week" else "M")


def _period_groups(bars: list[dict[str, Any]], period: TrainingPeriod) -> list[tuple[int, int]]:
    """返回每日序列聚合后的起止下标，分组规则与 build_kline 一致。"""
    if period == "day":
        return [(index, index) for index in range(len(bars))]
    groups: list[tuple[int, int]] = []
    for index, bar in enumerate(bars):
        key = _period_key(bar["date"], period)
        if groups and _period_key(bars[groups[-1][0]]["date"], period) == key:
            groups[-1] = (groups[-1][0], index)
        else:
            groups.append((index, index))
    return groups


def _daily_frame(bars: list[dict[str, Any]]) -> pd.DataFrame:
    columns = ("date", "open", "high", "low", "close", "volume", "amount", "turnover_rate")
    return pd.DataFrame([{column: bar.get(column) for column in columns} for bar in bars])


def create_snapshot(
    raw: pd.DataFrame,
    symbol: str,
    name: str,
    *,
    period: TrainingPeriod = "day",
    total_bars: int = TOTAL_BARS,
    events: list[CorporateEvent] | None = None,
    rng: random.Random | None = None,
    minute_coverage: tuple[date, date] | None = None,
    affordable_cash: Decimal | float | str | None = None,
) -> dict[str, Any]:
    """冻结日线历史和完整训练窗口；period 仅决定初始视图。

    ``minute_coverage`` 限定训练窗口（含 60 日暖机）必须落在已缓存分钟区间内，
    命中缓存时无需再下载；``affordable_cash`` 过滤首日买不起 1 手的窗口，
    保证开局就能交易，而不是先给一局再提示资金不足。
    """
    initial_period = _validate_period(period)
    if initial_period not in BASE_PERIODS:
        raise TrainingError("新训练初始视图仅支持日、周或月线")
    if total_bars not in TOTAL_BAR_OPTIONS:
        raise TrainingError("训练天数仅支持 60、90 或 150 个交易日")
    frame = _valid_daily(raw)
    minimum = INDICATOR_WARMUP_BARS + total_bars
    if frame.empty:
        raise TrainingError(f"{symbol} 没有有效日线")
    all_bars = build_kline(
        frame,
        symbol,
        events=[],
        period="day",
        adjust="raw",
        limit=len(frame),
    )
    if len(all_bars) < minimum:
        raise TrainingError(f"{symbol} 有效日线不足 {minimum} 根")
    month_groups = _period_groups(all_bars, "month")
    if len(month_groups) < 60:
        raise TrainingError(f"{symbol} 有效月线不足 60 根，无法为三周期指标暖机")
    # 训练首根日/周/月 K 线均可计算 MA60，公司行为仍只检查 60 日暖机及训练窗口。
    minimum_start = max(INDICATOR_WARMUP_BARS, month_groups[59][0])
    starts = list(range(minimum_start, len(all_bars) - total_bars + 1))
    (rng or random).shuffle(starts)
    cash = _decimal(affordable_cash) if affordable_cash is not None else None
    event_dates = [event.ex_date for event in events or [] if event.symbol == symbol]
    all_dates = [datetime.fromisoformat(item["date"]).date() for item in all_bars]
    for start in starts:
        end = start + total_bars - 1
        warmup_index = start - INDICATOR_WARMUP_BARS
        warmup_start = (
            all_dates[warmup_index - 1] + timedelta(days=1) if warmup_index > 0 else all_dates[0]
        )
        sample_end = all_dates[end]
        if any(warmup_start <= day <= sample_end for day in event_dates):
            continue
        if minute_coverage is not None:
            coverage_start, coverage_end = minute_coverage
            first_minute_date = all_dates[max(0, warmup_index)]
            if first_minute_date < coverage_start or sample_end > coverage_end:
                continue
        if cash is not None and (
            max_affordable_quantity(symbol, cash, _decimal(all_bars[start]["close"])) < LOT_SIZE
        ):
            continue
        return {
            "version": 4,
            "symbol": symbol,
            "name": name,
            "initial_period": initial_period,
            "all_bars": all_bars,
            "bars": deepcopy(all_bars[start : end + 1]),
            "training_start": start,
            "training_end": end,
        }
    raise TrainingError(f"{symbol} 没有满足双盲训练要求的历史窗口")


def _minute_rows(frame: pd.DataFrame, ma_windows: object = None) -> list[dict[str, Any]]:
    windows = normalize_ma_windows(ma_windows)
    rows: list[dict[str, Any]] = []
    for item in frame.to_dict(orient="records"):
        stamp = cast(pd.Timestamp, pd.Timestamp(item["datetime"]))
        rows.append(
            {
                "datetime": stamp.isoformat(),
                "date": stamp.date().isoformat(),
                "time": stamp.strftime("%H:%M"),
                **{
                    column: _number(item.get(column))
                    for column in (
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "amount",
                        "pct_change",
                        "change",
                        "dif",
                        "dea",
                        "macd",
                        "k",
                        "d",
                        "j",
                        "rsi",
                        "boll_mid",
                        "boll_upper",
                        "boll_lower",
                    )
                },
                "ma": {str(window): _number(item.get(f"ma{window}")) for window in windows},
            }
        )
    return rows


def _with_ma(bars: list[dict[str, Any]], ma_windows: tuple[int, ...]) -> list[dict[str, Any]]:
    """按请求周期重算日线均线；快照只预存默认 5/10/20/60。"""
    close = pd.Series([bar["close"] for bar in bars], dtype=float)
    series = {
        window: cast(pd.Series, close.rolling(window, min_periods=window).mean())
        for window in ma_windows
    }
    return [
        {
            **bar,
            "ma": {str(window): _number(series[window].iloc[index]) for window in ma_windows},
        }
        for index, bar in enumerate(bars)
    ]


def create_minute_snapshot(snapshot: dict[str, Any], raw_minutes: pd.DataFrame) -> dict[str, Any]:
    """把真实 5 分钟历史冻结到 v4 快照；缺日或每日不足 48 根时拒绝窗口。"""
    if int(snapshot.get("version", 1)) != 4:
        raise TrainingError("仅 v4 日线快照可以升级为分钟训练")
    if raw_minutes.empty:
        raise TrainingError(f"{snapshot['symbol']} 没有有效 5 分钟历史")
    try:
        frame = normalize_minute_frame(raw_minutes)
    except (TypeError, ValueError) as exc:
        raise TrainingError(f"分钟历史格式无效：{exc}") from exc
    frame = frame[frame["symbol"] == snapshot["symbol"]].copy()
    if frame.empty:
        raise TrainingError(f"{snapshot['symbol']} 没有有效 5 分钟历史")
    valid = (frame[["open", "high", "low", "close"]] > 0).all(axis=1)
    valid &= frame["volume"] >= 0
    valid &= frame["high"] >= frame[["open", "close", "low"]].max(axis=1)
    valid &= frame["low"] <= frame[["open", "close", "high"]].min(axis=1)
    frame = frame.loc[valid].sort_values("datetime").reset_index(drop=True)

    daily_start = max(0, int(snapshot["training_start"]) - INDICATOR_WARMUP_BARS)
    daily_end = int(snapshot["training_end"])
    expected_dates = [bar["date"] for bar in snapshot["all_bars"][daily_start : daily_end + 1]]
    frame = frame[frame["datetime"].dt.date >= datetime.fromisoformat(expected_dates[0]).date()]
    frame = frame[
        frame["datetime"].dt.date <= datetime.fromisoformat(expected_dates[-1]).date()
    ].copy()
    frame["date"] = frame["datetime"].dt.date.astype(str)
    counts = frame.groupby("date").size().to_dict()
    if set(counts) != set(expected_dates) or any(counts.get(day) != 48 for day in expected_dates):
        raise TrainingError(f"{snapshot['symbol']} 分钟历史必须与日线逐日对应且每天 48 根")
    frame = frame.sort_values("datetime").reset_index(drop=True)
    first_training_date = snapshot["bars"][0]["date"]
    first_training_positions = frame.index[frame["date"] == first_training_date].tolist()
    if len(first_training_positions) != 48:
        raise TrainingError("首个训练日缺少完整 5 分钟历史")
    indicators = add_technical_indicators(frame)
    result = deepcopy(snapshot)
    result.update(
        {
            "version": 5,
            "minute_frequency": "5",
            "all_minute_bars": _minute_rows(indicators),
            "minute_training_start": first_training_positions[0],
            "initial_minute_cursor": first_training_positions[-1],
        }
    )
    return result


@dataclass
class TrainingSession:
    session_id: str
    snapshot: dict[str, Any]
    config: dict[str, Any] = field(default_factory=lambda: deepcopy(TRAINING_CONFIG))
    status: Literal["active", "finished"] = "active"
    current_index: int = INITIAL_VISIBLE_BARS - 1
    minute_cursor: int | None = None
    revision: int = 0
    cash: Decimal = INITIAL_CASH
    quantity: int = 0
    open_round_trip: dict[str, Any] | None = None
    closed_round_trips: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    def __post_init__(self) -> None:
        self.cash = _decimal(self.cash)
        self.config["deal"] = "current_close"
        if self.is_v5:
            if self.minute_cursor is None:
                self.minute_cursor = int(self.snapshot["initial_minute_cursor"])
            minute_date = self.minute_bars[self.minute_cursor]["date"]
            daily_dates = [bar["date"] for bar in self.bars]
            self.current_index = daily_dates.index(minute_date)
        if not self.equity_curve:
            self.equity_curve = [self._equity_point()]

    @classmethod
    def create(
        cls, snapshot: dict[str, Any], *, initial_cash: Decimal | str | float | None = None
    ) -> TrainingSession:
        config = deepcopy(TRAINING_CONFIG)
        config["period"] = snapshot.get("period", snapshot.get("initial_period", "day"))
        config["total_bars"] = len(snapshot["bars"])
        version = int(snapshot.get("version", 1))
        is_v4 = version >= 4
        config["initial_visible_bars"] = 1 if is_v4 else INITIAL_VISIBLE_BARS
        starting_cash = INITIAL_CASH if initial_cash is None else _decimal(initial_cash)
        config["initial_cash"] = str(starting_cash)
        return cls(
            session_id=str(uuid.uuid4()),
            snapshot=snapshot,
            config=config,
            current_index=0 if is_v4 else INITIAL_VISIBLE_BARS - 1,
            minute_cursor=(int(snapshot["initial_minute_cursor"]) if version >= 5 else None),
            cash=starting_cash,
        )

    @property
    def symbol(self) -> str:
        return str(self.snapshot["symbol"])

    @property
    def switchable(self) -> bool:
        return int(self.snapshot.get("version", 1)) >= 3

    @property
    def is_v5(self) -> bool:
        return int(self.snapshot.get("version", 1)) >= 5

    @property
    def minute_bars(self) -> list[dict[str, Any]]:
        return list(self.snapshot.get("all_minute_bars", []))

    @property
    def minute_training_start(self) -> int:
        return int(self.snapshot.get("minute_training_start", 0))

    @property
    def initial_visible_bars(self) -> int:
        return 1 if int(self.snapshot.get("version", 1)) >= 4 else INITIAL_VISIBLE_BARS

    @property
    def period(self) -> TrainingPeriod:
        return self.snapshot.get("period", self.config.get("period", "day"))

    @property
    def initial_cash(self) -> Decimal:
        return _decimal(self.config.get("initial_cash", INITIAL_CASH))

    def _resolve_period(self, period: TrainingPeriod | None) -> TrainingPeriod:
        if self.switchable:
            selected = _validate_period(period or self.config.get("period", "day"))
            if not self.is_v5 and selected not in BASE_PERIODS:
                raise TrainingError("旧训练仅支持日、周、月周期")
            return selected
        return self.period

    @property
    def bars(self) -> list[dict[str, Any]]:
        """v2/v3 返回训练窗口；v1 旧快照继续返回原始 bars。"""
        return list(self.snapshot["bars"])

    @property
    def all_bars(self) -> list[dict[str, Any]]:
        return list(self.snapshot.get("all_bars", []))

    @property
    def training_start(self) -> int:
        return int(self.snapshot.get("training_start", 0))

    @property
    def visible_bars(self) -> list[dict[str, Any]]:
        return self.bars[: self.current_index + 1]

    def _project_bar(
        self,
        source: dict[str, Any],
        *,
        cursor: int,
        training_index: int | None,
        training_day_start: int | None = None,
        training_day_end: int | None = None,
        is_partial: bool | None = None,
    ) -> dict[str, Any]:
        bar = {
            "index": training_index if training_index is not None else cursor,
            "seq": training_index + 1 if training_index is not None else cursor + 1,
            "cursor": cursor,
            "training_index": training_index,
            **{
                key: source.get(key)
                for key in (
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "amount",
                    "turnover_rate",
                    "pct_change",
                    "change",
                    "dif",
                    "dea",
                    "macd",
                    "k",
                    "d",
                    "j",
                    "rsi",
                    "boll_mid",
                    "boll_upper",
                    "boll_lower",
                    "ma",
                )
            },
        }
        if self.switchable:
            bar["training_day_start"] = training_day_start
            bar["training_day_end"] = training_day_end
            bar["is_partial"] = bool(is_partial)
        if self.status == "finished":
            bar["date"] = source["date"]
        return bar

    def _minute_frame(self, bars: list[dict[str, Any]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "datetime": bar["datetime"],
                    "symbol": self.symbol,
                    **{
                        key: bar[key]
                        for key in ("open", "high", "low", "close", "volume", "amount")
                    },
                }
                for bar in bars
            ]
        )

    def _build_minute_entries(
        self,
        period: str,
        bars: list[dict[str, Any]],
        *,
        indicators: bool = True,
        ma_windows: object = None,
    ) -> list[dict[str, Any]]:
        if not bars:
            return []
        aggregated = aggregate_minute_bars(self._minute_frame(bars), period)
        end_cursors: list[int] = []
        position = 0
        for stamp in aggregated["datetime"]:
            target = cast(pd.Timestamp, pd.Timestamp(stamp))
            while (
                position + 1 < len(bars)
                and cast(pd.Timestamp, pd.Timestamp(bars[position + 1]["datetime"])) <= target
            ):
                position += 1
            end_cursors.append(position)
        aggregated["datetime"] = [pd.Timestamp(bars[cursor]["datetime"]) for cursor in end_cursors]
        rows = _minute_rows(
            add_technical_indicators(aggregated, ma_windows=ma_windows)
            if indicators
            else aggregated,
            ma_windows,
        )
        start_cursor = 0
        entries: list[dict[str, Any]] = []
        for cursor, (end_cursor, source) in enumerate(zip(end_cursors, rows, strict=True)):
            entries.append(
                {
                    "source": source,
                    "period_cursor": cursor,
                    "cursor": end_cursor,
                    "start_cursor": start_cursor,
                    "is_partial": False,
                }
            )
            start_cursor = end_cursor + 1
        return entries

    def _minute_period_entries(
        self, period: str, *, revealed_only: bool, ma_windows: object = None
    ) -> list[dict[str, Any]]:
        all_bars = self.minute_bars
        if not revealed_only:
            return self._build_minute_entries(period, all_bars, ma_windows=ma_windows)
        full_entries = self._build_minute_entries(
            period, all_bars, indicators=False, ma_windows=ma_windows
        )
        assert self.minute_cursor is not None
        entries = self._build_minute_entries(
            period,
            all_bars[: self.minute_cursor + 1],
            ma_windows=ma_windows,
        )
        for index, entry in enumerate(entries):
            entry["is_partial"] = entry["cursor"] < full_entries[index]["cursor"]
        return entries

    def _project_minute_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        source = entry["source"]
        daily_dates = [bar["date"] for bar in self.bars]
        training_index = (
            daily_dates.index(source["date"]) if source["date"] in daily_dates else None
        )
        bar = self._project_bar(
            source,
            cursor=entry["period_cursor"],
            training_index=training_index,
            training_day_start=training_index,
            training_day_end=training_index,
            is_partial=entry["is_partial"],
        )
        bar.update(
            {
                "index": entry["cursor"],
                "seq": entry["cursor"] + 1,
                "minute_cursor": entry["cursor"],
                "time": source["time"],
            }
        )
        if self.status == "finished":
            bar["datetime"] = source["datetime"]
        return bar

    def _visible_minute_bars(self, period: str, ma_windows: object = None) -> list[dict[str, Any]]:
        source_period = "5" if period == "intraday" else period
        entries = self._minute_period_entries(
            source_period, revealed_only=True, ma_windows=ma_windows
        )
        if period == "intraday":
            current_date = self.bars[self.current_index]["date"]
            selected = [entry for entry in entries if entry["source"]["date"] == current_date]
        else:
            history = [entry for entry in entries if entry["cursor"] < self.minute_training_start]
            training = [entry for entry in entries if entry["cursor"] >= self.minute_training_start]
            selected = history[-INDICATOR_WARMUP_BARS:] + training
        return [self._project_minute_entry(entry) for entry in selected]

    def _current_day_is_partial(self) -> bool:
        if not self.is_v5:
            return False
        assert self.minute_cursor is not None
        current_date = self.bars[self.current_index]["date"]
        return self.minute_bars[self.minute_cursor]["datetime"] != next(
            bar["datetime"] for bar in reversed(self.minute_bars) if bar["date"] == current_date
        )

    def _v5_visible_daily(self) -> list[dict[str, Any]]:
        assert self.minute_cursor is not None
        current_global = self.training_start + self.current_index
        daily = deepcopy(self.all_bars[:current_global])
        current_source = deepcopy(self.all_bars[current_global])
        if self._current_day_is_partial():
            current_date = current_source["date"]
            revealed = [
                bar
                for bar in self.minute_bars[: self.minute_cursor + 1]
                if bar["date"] == current_date
            ]
            current_source.update(
                {
                    "open": revealed[0]["open"],
                    "high": max(bar["high"] for bar in revealed),
                    "low": min(bar["low"] for bar in revealed),
                    "close": revealed[-1]["close"],
                    "volume": sum(bar["volume"] or 0 for bar in revealed),
                    "amount": sum(bar["amount"] or 0 for bar in revealed),
                    "turnover_rate": None,
                }
            )
        daily.append(current_source)
        return daily

    def _period_entries(
        self,
        period: TrainingPeriod,
        *,
        revealed_only: bool,
        ma_windows: object = None,
    ) -> list[dict[str, Any]]:
        windows = normalize_ma_windows(ma_windows)
        daily = self.all_bars
        if revealed_only:
            daily = (
                self._v5_visible_daily()
                if self.is_v5
                else daily[: self.training_start + self.current_index + 1]
            )
        if period == "day" and not self.is_v5:
            sources = daily if windows == MA_WINDOWS else _with_ma(daily, windows)
        else:
            sources = build_kline(
                _daily_frame(daily),
                self.symbol,
                events=[],
                period=period,  # type: ignore[arg-type]
                adjust="raw",
                limit=len(daily),
                ma_windows=windows,
            )
        groups = _period_groups(daily, period)
        full_groups = _period_groups(self.all_bars, period)
        current_global = self.training_start + self.current_index
        return [
            {
                "source": source,
                "cursor": cursor,
                "global_start": groups[cursor][0],
                "global_end": groups[cursor][1],
                "is_partial": (
                    revealed_only
                    and (
                        (
                            period != "day"
                            and groups[cursor][1] - groups[cursor][0]
                            < full_groups[cursor][1] - full_groups[cursor][0]
                        )
                        or (
                            self.is_v5
                            and groups[cursor][0] <= current_global <= groups[cursor][1]
                            and self._current_day_is_partial()
                        )
                    )
                ),
            }
            for cursor, source in enumerate(sources)
        ]

    def _project_entry(self, entry: dict[str, Any], period: TrainingPeriod) -> dict[str, Any]:
        start = entry["global_start"] - self.training_start
        end = entry["global_end"] - self.training_start
        intersects = end >= 0 and start < len(self.bars)
        day_start = max(0, start) if intersects else None
        day_end = min(len(self.bars) - 1, end) if intersects else None
        return self._project_bar(
            entry["source"],
            cursor=entry["cursor"],
            training_index=day_start if period == "day" else None,
            training_day_start=day_start,
            training_day_end=day_end,
            is_partial=entry["is_partial"],
        )

    def _visible_period_bars(
        self, period: TrainingPeriod, ma_windows: object = None
    ) -> list[dict[str, Any]]:
        if self.is_v5 and period not in BASE_PERIODS:
            return self._visible_minute_bars(period, ma_windows=ma_windows)
        entries = self._period_entries(period, revealed_only=True, ma_windows=ma_windows)
        training_entries = [
            entry for entry in entries if entry["global_end"] >= self.training_start
        ]
        if int(self.snapshot.get("version", 1)) < 4:
            selected = training_entries
        else:
            history_entries = [
                entry for entry in entries if entry["global_end"] < self.training_start
            ]
            selected = history_entries[-INDICATOR_WARMUP_BARS:] + training_entries
        return [self._project_entry(entry, period) for entry in selected]

    def _v5_minute_bar_page(
        self,
        period: TrainingPeriod,
        cursor: int,
        direction: Literal["before", "after"],
        limit: int,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        empty = {"bars": [], "has_more_before": False, "has_more_after": False}
        source_period = "5" if period == "intraday" else period
        entries = self._minute_period_entries(
            source_period, revealed_only=self.status == "active", ma_windows=ma_windows
        )
        if not entries:
            return empty
        if cursor < -1 or cursor > len(entries):
            raise TrainingError("K 线游标超出范围")
        if self.status == "active":
            if direction == "after":
                return empty
            lower = 0
            upper = sum(entry["cursor"] < self.minute_training_start for entry in entries) - 1
        else:
            lower, upper = 0, len(entries) - 1
        if direction == "before":
            first, last = max(lower, cursor - limit), min(upper, cursor - 1)
        else:
            first, last = max(lower, cursor + 1), min(upper, cursor + limit)
        selected = entries[first : last + 1] if first <= last else []
        return {
            "bars": [self._project_minute_entry(entry) for entry in selected],
            "has_more_before": bool(selected and first > lower),
            "has_more_after": bool(selected and last < upper),
        }

    def _v3_bar_page(
        self,
        period: TrainingPeriod,
        cursor: int,
        direction: Literal["before", "after"],
        limit: int,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        empty = {"bars": [], "has_more_before": False, "has_more_after": False}
        entries = self._period_entries(
            period, revealed_only=self.status == "active", ma_windows=ma_windows
        )
        if not entries:
            return empty
        if cursor < -1 or cursor > len(entries):
            raise TrainingError("K 线游标超出范围")
        if self.status == "active":
            if direction == "after":
                return empty
            lower = 0
            upper = sum(entry["global_end"] < self.training_start for entry in entries) - 1
        else:
            lower, upper = 0, len(entries) - 1
        if direction == "before":
            first, last = max(lower, cursor - limit), min(upper, cursor - 1)
        else:
            first, last = max(lower, cursor + 1), min(upper, cursor + limit)
        selected = entries[first : last + 1] if first <= last else []
        return {
            "bars": [self._project_entry(entry, period) for entry in selected],
            "has_more_before": bool(selected and first > lower),
            "has_more_after": bool(selected and last < upper),
        }

    def bar_page(
        self,
        cursor: int,
        direction: Literal["before", "after"],
        limit: int,
        period: TrainingPeriod | None = None,
        ma_windows: object = None,
    ) -> dict[str, Any]:
        """各周期独立游标分页；活跃训练只开放训练起点之前的脱敏上下文。"""
        if self.switchable:
            selected_period = self._resolve_period(period)
            if self.is_v5 and selected_period not in BASE_PERIODS:
                return self._v5_minute_bar_page(
                    selected_period, cursor, direction, limit, ma_windows=ma_windows
                )
            return self._v3_bar_page(
                selected_period, cursor, direction, limit, ma_windows=ma_windows
            )
        empty = {"bars": [], "has_more_before": False, "has_more_after": False}
        windows = normalize_ma_windows(ma_windows)
        all_bars = self.all_bars
        if not all_bars:
            return empty
        if windows != MA_WINDOWS:
            all_bars = _with_ma(all_bars, windows)
        if cursor < -1 or cursor > len(all_bars):
            raise TrainingError("K 线游标超出范围")
        if self.status == "active":
            if direction == "after":
                return empty
            lower, upper = 0, self.training_start - 1
        else:
            lower, upper = 0, len(all_bars) - 1
        if direction == "before":
            first = max(lower, cursor - limit)
            last = min(upper, cursor - 1)
        else:
            first = max(lower, cursor + 1)
            last = min(upper, cursor + limit)
        indices = list(range(first, last + 1)) if first <= last else []
        bars = [
            self._project_bar(
                all_bars[index],
                cursor=index,
                training_index=(
                    index - self.training_start
                    if self.training_start <= index < self.training_start + len(self.bars)
                    else None
                ),
            )
            for index in indices
        ]
        return {
            "bars": bars,
            "has_more_before": bool(indices and indices[0] > lower),
            "has_more_after": bool(indices and indices[-1] < upper),
        }

    def chip_distribution(
        self, period: TrainingPeriod, cursor: int, window: int = 120
    ) -> dict[str, Any]:
        """按脱敏游标估算筹码，只使用当前会话已揭示的冻结行情。"""
        if period == "intraday" or (period not in BASE_PERIODS and not self.is_v5):
            raise TrainingError("当前训练周期不支持筹码分布")
        if not 30 <= window <= 250:
            raise TrainingError("筹码窗口须在 30～250 个交易日之间")
        revealed_only = self.status == "active"
        if self.is_v5 and period not in BASE_PERIODS:
            entries = self._minute_period_entries(period, revealed_only=revealed_only)
            selected = next((entry for entry in entries if entry["period_cursor"] == cursor), None)
            if selected is None:
                raise TrainingError("筹码游标超出已揭示范围")
            daily = self._v5_visible_daily() if revealed_only else self.all_bars
            selected_date = selected["source"]["date"]
            end_index = next(
                (
                    index
                    for index in range(len(daily) - 1, -1, -1)
                    if daily[index]["date"] <= selected_date
                ),
                None,
            )
        else:
            entries = self._period_entries(period, revealed_only=revealed_only)
            selected = next((entry for entry in entries if entry["cursor"] == cursor), None)
            if selected is None:
                raise TrainingError("筹码游标超出已揭示范围")
            if revealed_only:
                daily = (
                    self._v5_visible_daily()
                    if self.is_v5
                    else self.all_bars[: self.training_start + self.current_index + 1]
                )
            else:
                daily = self.all_bars
            end_index = selected["global_end"]
        if end_index is None:
            raise TrainingError("筹码游标超出已揭示范围")
        payload = estimate_chip_distribution(
            pd.DataFrame(daily[: end_index + 1]),
            self.symbol,
            events=[],
            window=window,
        )
        payload.pop("as_of", None)
        return {
            "cursor": cursor,
            "revision": self.revision,
            **payload,
            "window": window,
            "adjust": "raw",
            "estimated": True,
            "method": f"近 {window} 个交易日量价按价格区间分配，并以 60 日半衰期衰减",
        }

    @property
    def last_price(self) -> Decimal:
        if self.is_v5:
            assert self.minute_cursor is not None
            return _decimal(self.minute_bars[self.minute_cursor]["close"])
        return _decimal(self.visible_bars[-1]["close"])

    @property
    def market_value(self) -> Decimal:
        return self.last_price * self.quantity

    @property
    def equity(self) -> Decimal:
        return self.cash + self.market_value

    def _check_revision(self, expected_revision: int) -> None:
        if self.status != "active":
            raise TrainingConflict("训练已结束，不能继续操作")
        if expected_revision != self.revision:
            raise TrainingConflict("训练进度已变化，请刷新后重试")

    def _equity_point(
        self, index: int | None = None, minute_cursor: int | None = None
    ) -> dict[str, Any]:
        if self.is_v5:
            cursor = self.minute_cursor if minute_cursor is None else minute_cursor
            assert cursor is not None
            minute_date = self.minute_bars[cursor]["date"]
            point_index = [bar["date"] for bar in self.bars].index(minute_date)
            equity = self.cash + _decimal(self.minute_bars[cursor]["close"]) * self.quantity
            return {
                "index": point_index,
                "seq": point_index + 1,
                "minute_cursor": cursor,
                "equity": float(equity),
            }
        point_index = self.current_index if index is None else index
        equity = self.cash + _decimal(self.bars[point_index]["close"]) * self.quantity
        return {
            "index": point_index,
            "seq": point_index + 1,
            "equity": float(equity),
        }

    def _execute_sell(
        self,
        price: Decimal,
        sell_index: int,
        *,
        forced: bool,
        price_source: str,
        quantity: int | None = None,
    ) -> tuple[int, FeeBreakdown]:
        traded_quantity = self.quantity if quantity is None else quantity
        if traded_quantity < LOT_SIZE or traded_quantity > self.quantity:
            raise TrainingConflict("卖出数量不足 100 股或超过当前持仓")
        if self.open_round_trip is None:
            raise TrainingError("持仓缺少买入往返记录")
        fee = calculate_fee(self.symbol, "sell", price, traded_quantity)
        proceeds = price * traded_quantity - fee.total
        self.cash += proceeds
        open_trip = self.open_round_trip
        total_cost = _decimal(open_trip["total_cost"])
        cost_ratio = Decimal(traded_quantity) / Decimal(self.quantity)
        cost_basis = total_cost if traded_quantity == self.quantity else total_cost * cost_ratio
        allocated_buy_fees = {
            key: float(_decimal(value) * cost_ratio) for key, value in open_trip["buy_fees"].items()
        }
        pnl = proceeds - cost_basis
        self.closed_round_trips.append(
            {
                **open_trip,
                "quantity": traded_quantity,
                "total_cost": float(cost_basis),
                "buy_fees": allocated_buy_fees,
                "sell_index": sell_index,
                "sell_price": float(price),
                "net_proceeds": float(proceeds),
                "sell_fees": _fee_dict(fee),
                "pnl": float(pnl),
                "return_pct": float(pnl / cost_basis * 100),
                "forced": forced,
                "sell_price_source": price_source,
            }
        )
        remaining_quantity = self.quantity - traded_quantity
        self.quantity = remaining_quantity
        if remaining_quantity:
            self.open_round_trip = {
                **open_trip,
                "quantity": remaining_quantity,
                "total_cost": float(total_cost - cost_basis),
                "buy_fees": {
                    key: float(_decimal(value) - _decimal(allocated_buy_fees[key]))
                    for key, value in open_trip["buy_fees"].items()
                },
            }
        else:
            self.open_round_trip = None
        return traded_quantity, fee

    def _minute_day_bounds(self, training_index: int) -> tuple[int, int]:
        day = self.bars[training_index]["date"]
        positions = [index for index, bar in enumerate(self.minute_bars) if bar["date"] == day]
        if not positions:
            raise TrainingError("训练日缺少分钟数据")
        return positions[0], positions[-1]

    def _v5_step(self, period: TrainingPeriod) -> tuple[int, int, int, int]:
        assert self.minute_cursor is not None
        decision_minute = self.minute_cursor
        if period in ("intraday", "5"):
            execution_minute = decision_minute
            revealed_minute = decision_minute + 1
        elif period in MINUTE_PERIODS:
            entries = self._build_minute_entries(period, self.minute_bars, indicators=False)
            current_entry = next(
                (
                    index
                    for index, entry in enumerate(entries)
                    if entry["start_cursor"] <= decision_minute <= entry["cursor"]
                ),
                None,
            )
            if current_entry is None or current_entry + 1 >= len(entries):
                raise TrainingConflict("训练已到最后一个分钟周期")
            next_entry = entries[current_entry + 1]
            execution_minute = decision_minute
            revealed_minute = next_entry["cursor"]
        else:
            decision = self.current_index
            if period == "day":
                revealed = decision + 1
                if revealed >= len(self.bars):
                    raise TrainingConflict("训练已到最后一个交易日")
            else:
                current_key = _period_key(self.bars[decision]["date"], period)
                next_period = next(
                    (
                        index
                        for index in range(decision + 1, len(self.bars))
                        if _period_key(self.bars[index]["date"], period) != current_key
                    ),
                    None,
                )
                if next_period is None:
                    # 已处于训练区间最后一个周/月：没有下一个周期可揭示，
                    # 退化为揭示到训练结束，避免尾段切到周/月后操作按钮全部不可用。
                    if decision + 1 >= len(self.bars):
                        raise TrainingConflict("训练已到最后一个交易日")
                    revealed = len(self.bars) - 1
                else:
                    revealed = next_period
                    next_key = _period_key(self.bars[next_period]["date"], period)
                    while (
                        revealed + 1 < len(self.bars)
                        and _period_key(self.bars[revealed + 1]["date"], period) == next_key
                    ):
                        revealed += 1
            execution_minute = decision_minute
            revealed_minute = self._minute_day_bounds(revealed)[1]
        if revealed_minute >= len(self.minute_bars):
            raise TrainingConflict("训练已到最后一个分钟周期")
        daily_dates = [bar["date"] for bar in self.bars]
        execution_index = daily_dates.index(self.minute_bars[execution_minute]["date"])
        revealed_index = daily_dates.index(self.minute_bars[revealed_minute]["date"])
        return execution_index, revealed_index, execution_minute, revealed_minute

    def _step_indices(self, period: TrainingPeriod) -> tuple[int, int]:
        if self.is_v5:
            execution, revealed, _execution_minute, _revealed_minute = self._v5_step(period)
            return execution, revealed
        decision = self.current_index
        if not self.switchable or period == "day":
            revealed = decision + 1
            if revealed >= len(self.bars):
                raise TrainingConflict("训练已到最后一个交易日")
            return decision, revealed
        current_key = _period_key(self.bars[decision]["date"], period)
        next_period = next(
            (
                index
                for index in range(decision + 1, len(self.bars))
                if _period_key(self.bars[index]["date"], period) != current_key
            ),
            None,
        )
        if next_period is None:
            # 最后一个周/月：同 v5，揭示到训练结束而不是拒绝操作。
            if decision + 1 >= len(self.bars):
                raise TrainingConflict("训练已到最后一个交易日")
            return decision, len(self.bars) - 1
        next_key = _period_key(self.bars[next_period]["date"], period)
        revealed = next_period
        while (
            revealed + 1 < len(self.bars)
            and _period_key(self.bars[revealed + 1]["date"], period) == next_key
        ):
            revealed += 1
        return decision, revealed

    def next_available(self) -> dict[str, bool]:
        periods = V5_PERIODS if self.is_v5 else BASE_PERIODS
        if self.status != "active":
            return {period: False for period in periods}
        result: dict[str, bool] = {}
        for period in periods:
            try:
                self._step_indices(period)  # type: ignore[arg-type]
            except TrainingConflict:
                result[period] = False
            else:
                result[period] = True
        return result

    def apply_action(
        self,
        action: TrainingAction,
        expected_revision: int,
        period: TrainingPeriod | None = None,
        position: TrainingPosition = "full",
    ) -> dict[str, Any]:
        self._check_revision(expected_revision)
        if action not in ("buy", "sell", "hold"):
            raise TrainingError("未知训练操作")
        if position not in POSITION_PARTS:
            raise TrainingError("未知仓位比例")
        if not self.switchable and period is not None and period != self.period:
            raise TrainingConflict("旧训练的周期固定，不能切换")
        selected_period = self._resolve_period(period)
        if action == "sell" and self.quantity == 0:
            raise TrainingConflict("当前为空仓，不能卖出")

        decision_index = self.current_index
        decision_minute = self.minute_cursor if self.is_v5 else None
        execution_minute: int | None = None
        revealed_minute: int | None = None
        if self.is_v5:
            (
                execution_index,
                revealed_index,
                execution_minute,
                revealed_minute,
            ) = self._v5_step(selected_period)
            current_bar = self.minute_bars[execution_minute]
        else:
            execution_index, revealed_index = self._step_indices(selected_period)
            current_bar = self.bars[execution_index]
        price = _decimal(current_bar["close"])
        traded_quantity = 0
        numerator, denominator = POSITION_PARTS[position]
        fee = FeeBreakdown(Decimal(0), Decimal(0), Decimal(0), Decimal(0))

        if action == "buy":
            budget = self.cash * numerator / denominator
            traded_quantity = max_affordable_quantity(self.symbol, budget, price)
            if traded_quantity < LOT_SIZE:
                # 比例预算（如半仓）可能因整手下限买不到 100 股，但可用现金本身够一手
                # （典型场景：全仓买入→半仓卖出回笼资金→再半仓买入）。此时回退用全部
                # 可用现金保底买一手，避免误报 409 导致操作无法提交。
                traded_quantity = max_affordable_quantity(self.symbol, self.cash, price)
                if traded_quantity < LOT_SIZE:
                    lot_cost = (
                        price * LOT_SIZE + calculate_fee(self.symbol, "buy", price, LOT_SIZE).total
                    )
                    raise TrainingConflict(
                        f"可用资金 {self.cash:.2f} 元，按当前 K 线收盘价 {price:.2f} 元"
                        f"买入 100 股约需 {lot_cost:.2f} 元（含费用），资金不足"
                    )
            fee = calculate_fee(self.symbol, action, price, traded_quantity)
            fee_dict = _fee_dict(fee)
            total_cost = price * traded_quantity + fee.total
            previous_quantity = self.quantity
            previous_trip = self.open_round_trip
            self.cash -= total_cost
            self.quantity += traded_quantity
            if previous_trip:
                self.open_round_trip = {
                    **previous_trip,
                    "buy_price": float(
                        (
                            _decimal(previous_trip["buy_price"]) * previous_quantity
                            + price * traded_quantity
                        )
                        / self.quantity
                    ),
                    "quantity": self.quantity,
                    "total_cost": float(_decimal(previous_trip["total_cost"]) + total_cost),
                    "buy_fees": {
                        key: float(
                            _decimal(previous_trip["buy_fees"][key]) + _decimal(fee_dict[key])
                        )
                        for key in fee_dict
                    },
                }
            else:
                self.open_round_trip = {
                    "buy_index": execution_index,
                    "buy_minute_cursor": execution_minute,
                    "buy_price": float(price),
                    "quantity": traded_quantity,
                    "total_cost": float(total_cost),
                    "buy_fees": fee_dict,
                }
        elif action == "sell":
            traded_quantity = self.quantity * numerator // denominator // LOT_SIZE * LOT_SIZE
            if traded_quantity < LOT_SIZE and self.quantity >= LOT_SIZE:
                # 持仓只有 1 手时，半仓/三分之一仓按比例取整为 0；保底卖 1 手，
                # 避免快捷键绕过前端禁用后提交失败。
                traded_quantity = LOT_SIZE
            traded_quantity, fee = self._execute_sell(
                price,
                execution_index,
                forced=False,
                price_source="close",
                quantity=traded_quantity,
            )
            if self.is_v5:
                self.closed_round_trips[-1]["sell_minute_cursor"] = execution_minute

        self.current_index = revealed_index
        if self.is_v5:
            self.minute_cursor = revealed_minute
        self.revision += 1
        record = {
            "action_seq": len(self.actions) + 1,
            "decision_index": decision_index,
            "execution_index": execution_index,
            "revealed_index": revealed_index,
            "decision_minute_cursor": decision_minute,
            "execution_minute_cursor": execution_minute,
            "revealed_minute_cursor": revealed_minute,
            "seq": revealed_index + 1,
            "period": selected_period,
            "action": action,
            "forced": False,
            "price_source": "close" if action != "hold" else None,
            "price": float(price) if action != "hold" else None,
            "quantity": traded_quantity,
            "fees": _fee_dict(fee),
            "cash_after": float(self.cash),
            "quantity_after": self.quantity,
            "equity_after": float(self.equity),
        }
        self.actions.append(record)
        if self.is_v5:
            assert decision_minute is not None and revealed_minute is not None
            for cursor in range(decision_minute + 1, revealed_minute + 1):
                self.equity_curve.append(self._equity_point(minute_cursor=cursor))
        else:
            for index in range(decision_index + 1, revealed_index + 1):
                self.equity_curve.append(self._equity_point(index))
        self.updated_at = datetime.now(UTC)
        at_end = (
            self.minute_cursor == len(self.minute_bars) - 1
            if self.is_v5
            else self.current_index == len(self.bars) - 1
        )
        if at_end:
            self._finish("natural", increment_revision=False, period=selected_period)
        return record

    def finish(self, expected_revision: int) -> None:
        self._check_revision(expected_revision)
        self._finish("early", increment_revision=True)

    def _finish(
        self,
        reason: Literal["natural", "early"],
        *,
        increment_revision: bool,
        period: TrainingPeriod | None = None,
    ) -> None:
        if increment_revision:
            self.revision += 1
        if self.quantity > 0:
            price = self.last_price
            traded_quantity, fee = self._execute_sell(
                price, self.current_index, forced=True, price_source="close"
            )
            if self.is_v5:
                self.closed_round_trips[-1]["sell_minute_cursor"] = self.minute_cursor
            self.actions.append(
                {
                    "action_seq": len(self.actions) + 1,
                    "decision_index": self.current_index,
                    "execution_index": self.current_index,
                    "revealed_index": self.current_index,
                    "decision_minute_cursor": self.minute_cursor,
                    "execution_minute_cursor": self.minute_cursor,
                    "revealed_minute_cursor": self.minute_cursor,
                    "seq": self.current_index + 1,
                    "period": period or self.period,
                    "action": "sell",
                    "forced": True,
                    "price_source": "close",
                    "price": float(price),
                    "quantity": traded_quantity,
                    "fees": _fee_dict(fee),
                    "cash_after": float(self.cash),
                    "quantity_after": 0,
                    "equity_after": float(self.equity),
                }
            )
            point = self._equity_point()
            if self.equity_curve and self.equity_curve[-1]["index"] == self.current_index:
                self.equity_curve[-1] = point
            else:
                self.equity_curve.append(point)
        self.status = "finished"
        self.finished_at = datetime.now(UTC)
        self.updated_at = self.finished_at
        self.result = self._calculate_result(reason)

    def _benchmark_return(self) -> float:
        entry_index = 1 if int(self.snapshot.get("version", 1)) >= 4 else INITIAL_VISIBLE_BARS
        if self.current_index < entry_index:
            return 0.0
        entry = _decimal(
            self.minute_bars[self._minute_day_bounds(entry_index)[0]]["open"]
            if self.is_v5
            else self.bars[entry_index]["open"]
        )
        quantity = max_affordable_quantity(self.symbol, self.initial_cash, entry)
        if quantity == 0:
            return 0.0
        fee = calculate_fee(self.symbol, "buy", entry, quantity)
        remaining = self.initial_cash - entry * quantity - fee.total
        equity = remaining + self.last_price * quantity
        return float((equity / self.initial_cash - 1) * 100)

    def _calculate_result(self, reason: str) -> dict[str, Any]:
        training_return = float((self.equity / self.initial_cash - 1) * 100)
        benchmark_return = self._benchmark_return()
        peak = self.initial_cash
        max_drawdown = Decimal(0)
        for point in self.equity_curve:
            equity = _decimal(point["equity"])
            peak = max(peak, equity)
            if peak > 0:
                max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
        wins = sum(1 for item in self.closed_round_trips if item["pnl"] > 0)
        count = len(self.closed_round_trips)
        return {
            "end_reason": reason,
            "final_equity": float(self.equity),
            "training_return_pct": training_return,
            "buy_hold_return_pct": benchmark_return,
            "excess_return_pct": training_return - benchmark_return,
            "max_drawdown_pct": float(max_drawdown),
            "closed_round_trips": count,
            "win_rate_pct": float(wins / count * 100) if count else None,
            "round_trips": deepcopy(self.closed_round_trips),
        }

    def account(self) -> dict[str, Any]:
        cost = _decimal(self.open_round_trip["total_cost"]) if self.open_round_trip else Decimal(0)
        return {
            "initial_cash": float(self.initial_cash),
            "cash": float(self.cash),
            "quantity": self.quantity,
            "last_price": float(self.last_price),
            "market_value": float(self.market_value),
            "floating_pnl": float(self.market_value - cost) if self.quantity else 0.0,
            "total_equity": float(self.equity),
            "avg_cost": float(cost / self.quantity) if self.quantity else 0.0,
            "training_return_pct": float((self.equity / self.initial_cash - 1) * 100),
            "position_pct": (
                float(self.market_value / self.equity * 100) if self.equity > 0 else 0.0
            ),
        }

    def to_response(
        self, period: TrainingPeriod | None = None, ma_windows: object = None
    ) -> dict[str, Any]:
        """唯一出口白名单：活跃会话绝不返回身份、真实日期或未来数据。"""
        finished = self.status == "finished"
        selected_period = self._resolve_period(period)
        if self.switchable:
            visible = self._visible_period_bars(selected_period, ma_windows=ma_windows)
        else:
            windows = normalize_ma_windows(ma_windows)
            sources = (
                self.visible_bars if windows == MA_WINDOWS else _with_ma(self.visible_bars, windows)
            )
            visible = [
                self._project_bar(
                    source,
                    cursor=self.training_start + index,
                    training_index=index,
                )
                for index, source in enumerate(sources)
            ]
        return {
            "session_id": self.session_id,
            "status": self.status,
            "period": selected_period,
            "period_mode": "switchable" if self.switchable else "fixed",
            "revision": self.revision,
            "current_index": self.current_index,
            "minute_cursor": self.minute_cursor,
            "snapshot_version": int(self.snapshot.get("version", 1)),
            "visible_count": self.current_index + 1,
            "total_bars": len(self.bars),
            "initial_visible_bars": self.initial_visible_bars,
            "has_context": bool(self.all_bars),
            "next_available": self.next_available(),
            "bars": visible,
            "account": self.account(),
            "actions": deepcopy(self.actions),
            "equity_curve": deepcopy(self.equity_curve),
            "identity": (
                {"symbol": self.symbol, "name": self.snapshot["name"]} if finished else None
            ),
            "result": deepcopy(self.result) if finished else None,
            "config": deepcopy(self.config),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }

    def summary(self) -> dict[str, Any]:
        """历史列表同样经过脱敏，结束记录只显示成绩，不额外下发 K 线。"""
        return {
            "session_id": self.session_id,
            "status": self.status,
            "period": self.period,
            "period_mode": "switchable" if self.switchable else "fixed",
            "revision": self.revision,
            "visible_count": self.current_index + 1,
            "total_bars": len(self.bars),
            "action_count": len(self.actions),
            "identity": (
                {"symbol": self.symbol, "name": self.snapshot["name"]}
                if self.status == "finished"
                else None
            ),
            "result": deepcopy(self.result) if self.status == "finished" else None,
            "start_date": (self.visible_bars[0]["date"] if self.status == "finished" else None),
            "end_date": (self.visible_bars[-1]["date"] if self.status == "finished" else None),
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }
