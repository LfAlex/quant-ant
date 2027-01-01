"""L2 订单簿回放与打板可行性报告。

真实 L2（逐笔委托/逐笔成交/十档快照）需另行采购，本模块只定义本地文件格式、
订单簿重建、按时间范围与速度回放，以及基于样本的打板可行性分析。
无数据或样本不足时报告明确标注“未验证”，不做猜测。

本地快照文件列（parquet/csv）：``datetime, symbol, bid_price_1, bid_volume_1,
ask_price_1, ask_volume_1, ...``；逐笔成交文件列：``datetime, symbol, price,
volume[, side]``。价格单位元，成交量单位股。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

import pandas as pd

from quant.core.numeric import numeric_series

_PRICE_TOL = 0.005  # 半个最小价位，用于价格相等判断
_LEVEL_PATTERN = re.compile(r"^(bid|ask)_price_(\d+)$")
_TIMEZONE = "Asia/Shanghai"

SNAPSHOT_COLUMNS = ["datetime", "symbol"]
TRADE_COLUMNS = ["datetime", "symbol", "price", "volume", "side"]


class L2DataError(ValueError):
    """L2 文件缺失字段、格式错误或订单簿自相矛盾。"""


def _load_frame(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        return pd.read_parquet(path)
    if suffix == ".csv":
        return pd.read_csv(path)
    raise L2DataError(f"不支持的 L2 文件格式 {suffix}，仅支持 .parquet/.csv: {path}")


def _to_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert(_TIMEZONE).tz_localize(None)
    return cast(pd.Timestamp, timestamp)


def _require_columns(frame: pd.DataFrame, required: Sequence[str], path: Path | None) -> None:
    missing = [column for column in required if column not in frame.columns]
    if missing:
        location = f" ({path})" if path else ""
        raise L2DataError(f"L2 数据缺少字段 {missing}{location}")


def _normalize_common(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame["datetime"] = frame["datetime"].map(_to_timestamp)
    frame["symbol"] = frame["symbol"].astype(str).str.upper()
    return frame


def load_snapshots(path: str | Path, *, depth: int | None = None) -> pd.DataFrame:
    """读取本地快照文件，返回按时间排序的规范化 DataFrame。"""
    path = Path(path)
    frame = _load_frame(path)
    _require_columns(frame, SNAPSHOT_COLUMNS, path)
    levels = sorted(
        {
            int(match.group(2))
            for column in frame.columns
            if (match := _LEVEL_PATTERN.match(str(column)))
        }
    )
    if not levels:
        raise L2DataError(
            f"L2 快照缺少 bid_price_1/ask_price_1 等档位字段 ({path})；"
            "期望 bid_price_N/bid_volume_N/ask_price_N/ask_volume_N"
        )
    max_level = max(levels)
    if depth is not None:
        if depth <= 0:
            raise L2DataError(f"depth 必须为正整数，收到 {depth}")
        if depth > max_level:
            raise L2DataError(f"请求档位 {depth} 超过文件中的最大档位 {max_level}: {path}")
    else:
        depth = max_level
    for side in ("bid", "ask"):
        for level in range(1, depth + 1):
            for kind in ("price", "volume"):
                column = f"{side}_{kind}_{level}"
                if column not in frame.columns:
                    raise L2DataError(f"L2 快照缺少字段 {column}: {path}")
    frame = _normalize_common(frame)
    return frame.sort_values(["datetime", "symbol"]).reset_index(drop=True)


def load_trades(path: str | Path) -> pd.DataFrame:
    """读取本地逐笔成交文件。"""
    path = Path(path)
    frame = _load_frame(path)
    _require_columns(frame, ["datetime", "symbol", "price", "volume"], path)
    frame = _normalize_common(frame)
    if "side" not in frame.columns:
        frame["side"] = None
    frame["price"] = numeric_series(frame["price"], errors="raise").astype(float)
    frame["volume"] = numeric_series(frame["volume"], errors="raise").astype(float)
    return frame.sort_values(["datetime", "symbol"]).reset_index(drop=True)


def _empty_snapshots() -> pd.DataFrame:
    return pd.DataFrame(columns=pd.Index(SNAPSHOT_COLUMNS))


def _empty_trades() -> pd.DataFrame:
    return pd.DataFrame(columns=pd.Index(TRADE_COLUMNS))


def empty_l2_day(trade_date: date, symbol: str, *, synthetic: bool = False) -> L2Day:
    """构造无 L2 数据占位日，用于明确输出“未验证”报告。"""
    return L2Day(trade_date, symbol, _empty_snapshots(), _empty_trades(), synthetic=synthetic)


@dataclass(frozen=True)
class BookLevel:
    price: float
    volume: float


@dataclass(frozen=True)
class OrderBook:
    """某一时刻的买卖档位快照。"""

    timestamp: pd.Timestamp
    symbol: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]

    @classmethod
    def from_snapshot(
        cls,
        row: Mapping[str, Any] | pd.Series,
        *,
        depth: int | None = None,
    ) -> OrderBook:
        keys = [str(column) for column in (row.index if isinstance(row, pd.Series) else row)]
        levels = sorted(
            {int(match.group(2)) for key in keys if (match := _LEVEL_PATTERN.match(key))}
        )
        if not levels:
            raise L2DataError("快照缺少买卖档位字段")
        max_level = max(levels)
        if depth is None:
            depth = max_level
        elif depth <= 0 or depth > max_level:
            raise L2DataError(f"depth 超出范围: {depth}（文件最大档位 {max_level}）")

        bids: list[BookLevel] = []
        asks: list[BookLevel] = []
        for level in range(1, depth + 1):
            for side, bucket in (("bid", bids), ("ask", asks)):
                price_key = f"{side}_price_{level}"
                volume_key = f"{side}_volume_{level}"
                if price_key not in row or volume_key not in row:
                    raise L2DataError(f"快照缺少字段 {price_key}/{volume_key}")
                price = row[price_key]
                volume = row[volume_key]
                if price is None or volume is None:
                    continue
                if isinstance(price, float) and pd.isna(price):
                    continue
                if isinstance(volume, float) and pd.isna(volume):
                    continue
                price = float(price)
                volume = float(volume)
                if price <= 0:
                    continue
                if volume < 0:
                    raise L2DataError(f"{side}_volume_{level} 为负: {volume}")
                if volume == 0:
                    continue
                bucket.append(BookLevel(price, volume))

        bids.sort(key=lambda level: level.price, reverse=True)
        asks.sort(key=lambda level: level.price)
        for side, levels_sorted in (("买盘", bids), ("卖盘", asks)):
            prices = [level.price for level in levels_sorted]
            if len(set(prices)) != len(prices):
                raise L2DataError(f"{side}存在重复价位: {prices}")
        if bids and asks and bids[0].price >= asks[0].price - 1e-9:
            raise L2DataError(
                f"订单簿交叉: 买一 {bids[0].price} >= 卖一 {asks[0].price} "
                f"({row.get('symbol')} {row.get('datetime')})"
            )
        return cls(
            _to_timestamp(row["datetime"]),
            str(row.get("symbol") or ""),
            tuple(bids),
            tuple(asks),
        )

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    def bid_volume_at(self, price: float) -> float:
        return sum(level.volume for level in self.bids if abs(level.price - price) <= _PRICE_TOL)

    def ask_volume_at(self, price: float) -> float:
        return sum(level.volume for level in self.asks if abs(level.price - price) <= _PRICE_TOL)

    def is_sealed(self, limit_price: float) -> bool:
        """涨停封板：买一在涨停价且卖盘没有可成交的卖单。"""
        if not self.bids:
            return False
        if self.best_bid is None or self.best_bid < limit_price - _PRICE_TOL:
            return False
        if self.bid_volume_at(limit_price) <= 0:
            return False
        return not any(level.price <= limit_price + _PRICE_TOL for level in self.asks)


@dataclass(frozen=True)
class Trade:
    timestamp: pd.Timestamp
    symbol: str
    price: float
    volume: float
    side: str | None = None


@dataclass(frozen=True)
class L2Day:
    """单标的单日的本地 L2 数据。"""

    trade_date: date
    symbol: str
    snapshots: pd.DataFrame
    trades: pd.DataFrame
    synthetic: bool = False
    source: str = "local"

    @property
    def has_snapshots(self) -> bool:
        return not self.snapshots.empty

    @property
    def has_trades(self) -> bool:
        return not self.trades.empty

    @property
    def data_available(self) -> bool:
        return self.has_snapshots or self.has_trades


def load_l2_day(
    snapshot_path: str | Path | None = None,
    trade_path: str | Path | None = None,
    *,
    symbol: str | None = None,
    trade_date: date | None = None,
    depth: int | None = None,
    synthetic: bool = False,
) -> L2Day:
    """加载单日 L2 数据；文件可只含快照或只含逐笔。"""
    if snapshot_path is None and trade_path is None:
        raise L2DataError("至少提供 snapshot_path 或 trade_path")
    snapshots = load_snapshots(snapshot_path, depth=depth) if snapshot_path else _empty_snapshots()
    trades = load_trades(trade_path) if trade_path else _empty_trades()

    if symbol is not None:
        symbol = symbol.upper()
        snapshots = cast(pd.DataFrame, snapshots.loc[snapshots["symbol"] == symbol, :]).reset_index(
            drop=True
        )
        trades = cast(pd.DataFrame, trades.loc[trades["symbol"] == symbol, :]).reset_index(
            drop=True
        )

    stamp_series = [
        cast(pd.Series, frame["datetime"]) for frame in (snapshots, trades) if not frame.empty
    ]
    if not stamp_series:
        raise L2DataError(f"L2 数据过滤后为空（symbol={symbol}, trade_date={trade_date}）")
    timestamps = pd.concat(stamp_series, ignore_index=True)

    if trade_date is not None:
        target_date = pd.Timestamp(trade_date).date()
        mask = timestamps.map(lambda ts: ts.date()) == target_date
        snapshots = cast(
            pd.DataFrame,
            snapshots.loc[snapshots["datetime"].map(lambda ts: ts.date()) == target_date, :],
        )
        trades = cast(
            pd.DataFrame, trades.loc[trades["datetime"].map(lambda ts: ts.date()) == target_date, :]
        )
        snapshots = snapshots.reset_index(drop=True)
        trades = trades.reset_index(drop=True)
        timestamps = cast(pd.Series, timestamps[mask]).reset_index(drop=True)
        if timestamps.empty:
            raise L2DataError(f"未找到 {trade_date} 的 L2 数据")

    days = set(timestamps.dt.date)
    if len(days) > 1:
        raise L2DataError(f"L2 文件包含多日数据 {sorted(days)}，请使用 trade_date 过滤")
    resolved_date = timestamps.iloc[0].date()
    if trade_date is not None and resolved_date != trade_date:
        raise L2DataError(f"trade_date 不匹配: 期望 {trade_date}，实际 {resolved_date}")

    symbols = set(snapshots["symbol"]).union(trades["symbol"])
    if len(symbols) > 1:
        raise L2DataError(f"L2 数据包含多个标的 {sorted(symbols)}，请使用 symbol 过滤")
    resolved_symbol = symbol or next(iter(symbols))

    return L2Day(
        trade_date=resolved_date,
        symbol=resolved_symbol,
        snapshots=snapshots,
        trades=trades,
        synthetic=synthetic,
    )


@dataclass(frozen=True)
class ReplayEvent:
    kind: str  # "snapshot" | "trade"
    timestamp: pd.Timestamp
    book: OrderBook | None = None
    trade: Trade | None = None


@dataclass(frozen=True)
class ReplayStats:
    snapshots: int
    trades: int
    simulated_seconds: float
    wall_seconds: float
    started_at: pd.Timestamp | None
    ended_at: pd.Timestamp | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshots": self.snapshots,
            "trades": self.trades,
            "simulated_seconds": round(self.simulated_seconds, 6),
            "wall_seconds": round(self.wall_seconds, 6),
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at is not None else None,
        }


class L2Replay:
    """把单日快照与逐笔重建为订单簿事件流，支持时间范围与倍速回放。"""

    def __init__(self, day: L2Day, *, depth: int | None = None):
        self.day = day
        self.depth = depth

    def books(self) -> list[OrderBook]:
        return [
            OrderBook.from_snapshot(row, depth=self.depth)
            for _, row in self.day.snapshots.iterrows()
        ]

    def trades(self) -> list[Trade]:
        trades: list[Trade] = []
        for _, row in self.day.trades.iterrows():
            side = row.get("side")
            trades.append(
                Trade(
                    timestamp=_to_timestamp(row["datetime"]),
                    symbol=str(row["symbol"]),
                    price=float(row["price"]),
                    volume=float(row["volume"]),
                    side=None if side is None or pd.isna(side) else str(side),
                )
            )
        return trades

    def events(
        self,
        start: Any | None = None,
        end: Any | None = None,
    ) -> list[ReplayEvent]:
        start_ts, end_ts = _resolve_range(start, end)
        events: list[ReplayEvent] = []
        for book in self.books():
            if _in_range(book.timestamp, start_ts, end_ts):
                events.append(ReplayEvent("snapshot", book.timestamp, book=book))
        for trade in self.trades():
            if _in_range(trade.timestamp, start_ts, end_ts):
                events.append(ReplayEvent("trade", trade.timestamp, trade=trade))
        events.sort(key=lambda event: (event.timestamp, 0 if event.kind == "snapshot" else 1))
        return events

    def replay(
        self,
        *,
        start: Any | None = None,
        end: Any | None = None,
        speed: float = 1.0,
        emit: Callable[[ReplayEvent], None] | None = None,
        sleeper: Callable[[float], None] | None = time.sleep,
    ) -> ReplayStats:
        if speed <= 0:
            raise ValueError(f"speed 必须为正数，收到 {speed}")
        events = self.events(start, end)
        if not events:
            return ReplayStats(0, 0, 0.0, 0.0, None, None)

        wall = 0.0
        previous: pd.Timestamp | None = None
        snapshot_count = 0
        trade_count = 0
        for event in events:
            if previous is not None:
                delta = (event.timestamp - previous).total_seconds() / speed
                if delta > 0 and sleeper is not None:
                    sleeper(delta)
                    wall += delta
            previous = event.timestamp
            if event.kind == "snapshot":
                snapshot_count += 1
            else:
                trade_count += 1
            if emit is not None:
                emit(event)

        simulated = (events[-1].timestamp - events[0].timestamp).total_seconds()
        return ReplayStats(
            snapshot_count,
            trade_count,
            simulated,
            wall,
            events[0].timestamp,
            events[-1].timestamp,
        )


def _resolve_range(
    start: Any | None, end: Any | None
) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
    def parse(value: Any, *, is_end: bool) -> pd.Timestamp | None:
        if value is None:
            return None
        timestamp = _to_timestamp(value)
        if isinstance(value, date) and not isinstance(value, datetime) and is_end:
            timestamp = timestamp.replace(hour=23, minute=59, second=59, microsecond=999999)
        return cast(pd.Timestamp, timestamp)

    start_ts = parse(start, is_end=False)
    end_ts = parse(end, is_end=True)
    if start_ts is not None and end_ts is not None and start_ts > end_ts:
        raise ValueError(f"start {start_ts} 晚于 end {end_ts}")
    return start_ts, end_ts


def _in_range(
    timestamp: pd.Timestamp,
    start: pd.Timestamp | None,
    end: pd.Timestamp | None,
) -> bool:
    if start is not None and timestamp < start:
        return False
    return not (end is not None and timestamp > end)


@dataclass(frozen=True)
class LimitUpObservation:
    """单日打板过程的一次观测。"""

    symbol: str
    trade_date: date
    limit_price: float
    sealed: bool
    seal_time: pd.Timestamp | None = None
    queue_position: float | None = None
    post_seal_volume: float | None = None
    buyable_volume_before_seal: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "trade_date": self.trade_date.isoformat(),
            "limit_price": self.limit_price,
            "sealed": self.sealed,
            "seal_time": self.seal_time.isoformat() if self.seal_time is not None else None,
            "queue_position": self.queue_position,
            "post_seal_volume": self.post_seal_volume,
            "buyable_volume_before_seal": self.buyable_volume_before_seal,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> LimitUpObservation:
        seal_time = payload.get("seal_time")
        return cls(
            symbol=str(payload["symbol"]),
            trade_date=_to_timestamp(payload["trade_date"]).date(),
            limit_price=float(payload["limit_price"]),
            sealed=bool(payload.get("sealed", False)),
            seal_time=_to_timestamp(seal_time) if seal_time else None,
            queue_position=(
                float(payload["queue_position"])
                if payload.get("queue_position") is not None
                else None
            ),
            post_seal_volume=(
                float(payload["post_seal_volume"])
                if payload.get("post_seal_volume") is not None
                else None
            ),
            buyable_volume_before_seal=(
                float(payload["buyable_volume_before_seal"])
                if payload.get("buyable_volume_before_seal") is not None
                else None
            ),
        )


def observe_limit_up(
    day: L2Day,
    *,
    limit_price: float,
    depth: int | None = None,
) -> LimitUpObservation:
    """从单日 L2 数据提取首次封板时点、排队量、封板后成交与封板前可买量。"""
    replay = L2Replay(day, depth=depth)
    books = replay.books()
    trades = replay.trades()

    seal_book: OrderBook | None = None
    for book in books:
        if book.is_sealed(limit_price):
            seal_book = book
            break
    if seal_book is None:
        return LimitUpObservation(day.symbol, day.trade_date, limit_price, sealed=False)

    queue_position = seal_book.bid_volume_at(limit_price)
    seal_time = seal_book.timestamp
    post_seal = sum(
        trade.volume
        for trade in trades
        if trade.timestamp > seal_time and abs(trade.price - limit_price) <= _PRICE_TOL
    )
    pre_seal = sum(
        trade.volume
        for trade in trades
        if trade.timestamp < seal_time and trade.price <= limit_price + _PRICE_TOL
    )
    return LimitUpObservation(
        day.symbol,
        day.trade_date,
        limit_price,
        sealed=True,
        seal_time=seal_time,
        queue_position=queue_position,
        post_seal_volume=post_seal,
        buyable_volume_before_seal=pre_seal,
    )


@dataclass(frozen=True)
class LimitUpReport:
    symbol: str
    trade_date: date | None
    limit_price: float
    data_available: bool
    verified: bool
    conclusion: str
    sample_n: int = 0
    fill_probability: float | None = None
    queue_position: float | None = None
    buyable_volume_before_seal: float | None = None
    seal_time: pd.Timestamp | None = None
    post_seal_volume: float | None = None
    sealed: bool | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "limit_price": round(self.limit_price, 6),
            "data_available": self.data_available,
            "verified": self.verified,
            "conclusion": self.conclusion,
            "sample_n": self.sample_n,
            "fill_probability": self.fill_probability,
            "queue_position": self.queue_position,
            "buyable_volume_before_seal": self.buyable_volume_before_seal,
            "seal_time": self.seal_time.isoformat() if self.seal_time is not None else None,
            "post_seal_volume": self.post_seal_volume,
            "sealed": self.sealed,
            "notes": list(self.notes),
        }


def analyze_limit_up(
    day: L2Day,
    *,
    limit_price: float,
    history: Sequence[LimitUpObservation] = (),
    min_samples: int = 5,
    queue_bounds: tuple[float, float] = (0.5, 2.0),
) -> LimitUpReport:
    """生成打板可行性报告。

    成交概率 = 历史封板样本中“封板后成交量 >= 当日排队量”的比例，
    即排在队尾的买单在当日是否可能成交。样本不足 ``min_samples`` 时结论为“未验证”。
    """
    if min_samples <= 0:
        raise ValueError(f"min_samples 必须为正整数，收到 {min_samples}")
    low, high = queue_bounds
    if low <= 0 or high < low:
        raise ValueError(f"queue_bounds 非法: {queue_bounds}")

    if not day.has_snapshots:
        return LimitUpReport(
            symbol=day.symbol,
            trade_date=day.trade_date,
            limit_price=limit_price,
            data_available=False,
            verified=False,
            conclusion="未验证：无 L2 快照数据，无法重建封板时排队量",
            notes=("需采购 L2 快照/逐笔数据后按本地格式落盘",),
        )

    observation = observe_limit_up(day, limit_price=limit_price)
    notes: list[str] = []
    if day.synthetic:
        notes.append("当前样本为合成 L2 数据，仅用于验证链路，不代表真实市场")
    if not day.has_trades:
        notes.append("缺少逐笔成交数据，无法计算封板后成交量")

    if not observation.sealed:
        return LimitUpReport(
            symbol=day.symbol,
            trade_date=day.trade_date,
            limit_price=limit_price,
            data_available=True,
            verified=False,
            conclusion="未封板：快照中未出现涨停价封单",
            sealed=False,
            notes=tuple(notes),
        )

    queue_position = observation.queue_position or 0.0
    post_seal = observation.post_seal_volume or 0.0
    if not day.has_trades:
        return LimitUpReport(
            symbol=day.symbol,
            trade_date=day.trade_date,
            limit_price=limit_price,
            data_available=True,
            verified=False,
            conclusion="未验证：缺少逐笔成交数据，无法估计成交概率",
            queue_position=queue_position,
            buyable_volume_before_seal=None,
            seal_time=observation.seal_time,
            post_seal_volume=None,
            sealed=True,
            notes=tuple(notes),
        )

    matched = [
        item
        for item in history
        if item.sealed
        and item.queue_position is not None
        and item.post_seal_volume is not None
        and queue_position * low <= item.queue_position <= queue_position * high
    ]
    sample_n = len(matched)
    notes.append(
        f"历史样本按排队量过滤至 [{queue_position * low:.0f}, {queue_position * high:.0f}] 股，"
        f"共 {sample_n} 条"
    )

    if sample_n < min_samples:
        return LimitUpReport(
            symbol=day.symbol,
            trade_date=day.trade_date,
            limit_price=limit_price,
            data_available=True,
            verified=False,
            conclusion=f"未验证：封板样本不足（n={sample_n} < {min_samples}）",
            sample_n=sample_n,
            queue_position=queue_position,
            buyable_volume_before_seal=observation.buyable_volume_before_seal,
            seal_time=observation.seal_time,
            post_seal_volume=post_seal,
            sealed=True,
            notes=tuple(notes),
        )

    filled = sum(
        1 for item in matched if (item.post_seal_volume or 0.0) >= (item.queue_position or 0.0)
    )
    probability = round(filled / sample_n, 4)
    return LimitUpReport(
        symbol=day.symbol,
        trade_date=day.trade_date,
        limit_price=limit_price,
        data_available=True,
        verified=True,
        conclusion=f"已验证：封板后成交量覆盖排队量的概率 {probability:.2%}（n={sample_n}）",
        sample_n=sample_n,
        fill_probability=probability,
        queue_position=queue_position,
        buyable_volume_before_seal=observation.buyable_volume_before_seal,
        seal_time=observation.seal_time,
        post_seal_volume=post_seal,
        sealed=True,
        notes=tuple(notes),
    )


def limit_ratio_for(symbol: str, *, is_st: bool = False) -> Decimal:
    """按板块返回涨跌停比例（ST 仅主板 5%，创业板/科创板仍 20%）。"""
    symbol = symbol.upper()
    if symbol.endswith(".BJ"):
        return Decimal("0.30")
    if symbol.startswith(("300", "301", "688", "689")):
        return Decimal("0.20")
    if is_st:
        return Decimal("0.05")
    return Decimal("0.10")


def infer_limit_price(pre_close: float | Decimal, ratio: float | Decimal) -> float:
    """涨停价 = 前收 × (1 + 比例)，四舍五入到分。"""
    base = Decimal(str(pre_close))
    result = (base * (Decimal(1) + Decimal(str(ratio)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return float(result)


__all__ = [
    "BookLevel",
    "L2DataError",
    "L2Day",
    "L2Replay",
    "LimitUpObservation",
    "LimitUpReport",
    "OrderBook",
    "ReplayEvent",
    "ReplayStats",
    "Trade",
    "analyze_limit_up",
    "empty_l2_day",
    "infer_limit_price",
    "limit_ratio_for",
    "load_l2_day",
    "load_snapshots",
    "load_trades",
    "observe_limit_up",
]
