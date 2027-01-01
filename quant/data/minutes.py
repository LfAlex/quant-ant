"""分钟线抓取与入库。

源为新浪（`ak.stock_zh_a_minute`）：东财 `push2his` 个股分钟线在本机被远端断连，
2026-11-02 实测仅新浪可达。源只给**当前滚动窗口**（约 1,970 根，1min ≈ 8 个交易日），
不提供按日期回补，因此分钟线必须每日采集累积——缺采的那几天永久缺失。

入库一律走 `MinuteStore` 契约（ClickHouse 可用则写 CH，否则 Parquet 分区）。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Any, cast

import pandas as pd

from quant.core.logger import logger
from quant.data.ingestion.base import RateLimiter, call_with_backoff
from quant.data.ingestion.minutes_parse import parse_sina_minutes, to_sina_symbol
from quant.data.minute_store import (
    MINUTE_COLUMNS,
    MinuteStore,
    empty_minute_frame,
    normalize_minute_frame,
    normalize_range,
)

PERIODS = ("1", "5", "15", "30", "60")
AGGREGATE_PERIODS = ("1", "5", "10", "15", "30", "60")


def infer_minute_period(frame: pd.DataFrame) -> str:
    """按相邻 bar 的中位间隔推断存量数据粒度，返回 "1" 或 "5"。

    分钟库不记录周期，1 分钟与 5 分钟混写同一份会把 10/15/30/60 的聚合
    算重，所以在补数前必须先判断已有数据是什么粒度。
    """
    if frame is None or frame.empty or "datetime" not in frame.columns:
        return "1"
    times = pd.to_datetime(frame["datetime"]).sort_values()
    gaps = times.diff().dt.total_seconds().dropna() / 60
    gaps = gaps[gaps > 0]
    if gaps.empty:
        return "1"
    return "1" if float(gaps.median()) <= 1.5 else "5"


def aggregate_minute_bars(frame: pd.DataFrame, period: str) -> pd.DataFrame:
    """将 1m/5m 原始 bar 聚合到指定周期，不跨交易日或午休。

    交易时段分别锚定 09:30 和 13:00，bar 时间使用区间结束时刻；period=10
    因而可直接由两个 5m bar 合成，无需源站额外提供 10m 接口。
    """
    if period not in AGGREGATE_PERIODS:
        raise ValueError(f"period 只支持 {AGGREGATE_PERIODS}，收到 {period}")
    if frame.empty:
        return empty_minute_frame()
    source = normalize_minute_frame(frame)
    if source.empty or period == "1":
        return source

    source = source.copy()
    source["_day"] = source["datetime"].dt.normalize()
    minute_of_day = source["datetime"].dt.hour * 60 + source["datetime"].dt.minute
    morning = minute_of_day.between(9 * 60 + 30, 11 * 60 + 30)
    afternoon = minute_of_day.between(13 * 60, 15 * 60)
    source = source[morning | afternoon].copy()
    if source.empty:
        return normalize_minute_frame(source.loc[:, MINUTE_COLUMNS])

    minute_of_day = (
        source["datetime"].dt.hour * 60 + source["datetime"].dt.minute  # type: ignore[union-attr]
    )
    session_start = afternoon.loc[source.index].map({False: 9 * 60 + 30, True: 13 * 60})
    elapsed = minute_of_day - session_start
    width = int(period)
    source["_session"] = session_start
    source["_bucket"] = ((elapsed - 1) // width + 1).clip(lower=1)
    grouped = source.groupby(
        ["symbol", "_day", "_session", "_bucket"], sort=True, as_index=False
    ).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        amount=("amount", "sum"),
    )
    grouped["datetime"] = (  # type: ignore[index]
        grouped["_day"]
        + pd.to_timedelta(grouped["_session"], unit="m")  # type: ignore[call-overload,arg-type]
        + pd.to_timedelta(grouped["_bucket"] * width, unit="m")
    )
    return grouped.loc[:, MINUTE_COLUMNS].sort_values(["symbol", "datetime"]).reset_index(drop=True)


def fetch_minute_bars(symbol: str, period: str = "1") -> pd.DataFrame:
    """拉一只标的当前窗口内的分钟线，返回 `MinuteStore` 契约列。"""
    import akshare as ak

    if period not in PERIODS:
        raise ValueError(f"period 只支持 {PERIODS}，收到 {period}")
    raw = call_with_backoff(
        ak.stock_zh_a_minute,
        symbol=to_sina_symbol(symbol),
        period=period,
        adjust="",  # 存不复权：复权口径由 AdjustmentEngine 在读取侧统一处理
    )
    return parse_sina_minutes(raw, symbol)


# 历史分钟线只能按日从 baostock 取 5 分钟粒度（新浪源只给滚动窗口，1 分钟不可回补）。
# 适配器保持登录态复用，单条查询 0.3s 限流；结果按 (symbol, day) 做有界缓存，
# 避免悬停历史日期时反复请求。5 分钟结果不入 MinuteStore——库里不记录周期，
# 与 1 分钟混写会让聚合（10/15/30/60）算重。
_HISTORY_LOCK = threading.Lock()
_HISTORY_ADAPTER: Any | None = None
_HISTORY_CACHE: OrderedDict[tuple[str, date], pd.DataFrame] = OrderedDict()
_HISTORY_CACHE_LIMIT = 512
_HISTORY_EXCHANGES = frozenset({"SH", "SZ"})


def fetch_history_minutes(symbol: str, day: date, *, frequency: str = "5") -> pd.DataFrame:
    """按日补历史分钟线（baostock 5m）；非沪深标的返回空表。"""
    if frequency != "5":
        raise ValueError(f"历史分钟线仅支持 5 分钟周期，收到 {frequency!r}")
    code, _, exchange = symbol.upper().partition(".")
    if not code or exchange not in _HISTORY_EXCHANGES:
        return empty_minute_frame()
    symbol = f"{code}.{exchange}"
    key = (symbol, day)
    global _HISTORY_ADAPTER
    with _HISTORY_LOCK:
        cached = _HISTORY_CACHE.get(key)
        if cached is not None:
            _HISTORY_CACHE.move_to_end(key)
            return cached.copy()
        adapter = _HISTORY_ADAPTER
        if adapter is None:
            from quant.data.ingestion.baostock_adapter import BaostockAdapter

            adapter = BaostockAdapter(min_interval=0.3)
            _HISTORY_ADAPTER = adapter
        try:
            frame = adapter.fetch_minutes(symbol, day, day, frequency="5")
        except Exception:
            # 登录态/会话可能已坏：丢给下次调用重建，别让坏连接拖死后续查询
            _HISTORY_ADAPTER = None
            raise
        _HISTORY_CACHE[key] = frame
        while len(_HISTORY_CACHE) > _HISTORY_CACHE_LIMIT:
            _HISTORY_CACHE.popitem(last=False)
        return frame.copy()


@dataclass
class MinuteIngestResult:
    rows: int = 0
    ok: int = 0
    empty: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)
    dates: list[date] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "ok": self.ok,
            "empty": len(self.empty),
            "empty_symbols": self.empty[:20],
            "failed": len(self.failures),
            "failures": dict(list(self.failures.items())[:20]),
            "dates": [d.isoformat() for d in self.dates],
        }


def ingest_minute_bars(
    store: MinuteStore,
    symbols: Sequence[str],
    *,
    period: str = "1",
    start: date | None = None,
    end: date | None = None,
    workers: int = 4,
    min_interval: float = 0.2,
    fetch: Callable[[str, str], pd.DataFrame] = fetch_minute_bars,
) -> MinuteIngestResult:
    """按标的并发抓取分钟线并写库；单票失败只计入 failures。"""
    result = MinuteIngestResult()
    limiter = RateLimiter(min_interval)
    wait_lock = threading.Lock()  # 跨线程串行化「等待」，限流才是全作业口径
    lower, upper = normalize_range(start, end)
    seen: set[date] = set()

    def _one(symbol: str) -> tuple[str, int, str, list[date]]:
        with wait_lock:
            limiter.wait()
        try:
            bars = fetch(symbol, period)
            if bars.empty:
                return symbol, 0, "empty", []
            if lower is not None:
                bars = cast(pd.DataFrame, bars[bars["datetime"] >= lower])
            if upper is not None:
                bars = cast(pd.DataFrame, bars[bars["datetime"] <= upper])
            if bars.empty:
                return symbol, 0, "out-of-window", []
            store.write(bars)
            days = sorted({stamp.date() for stamp in pd.DatetimeIndex(bars["datetime"])})
            return symbol, len(bars), "ok", days
        except Exception as exc:  # noqa: BLE001 - 单票失败不能带走整批
            return symbol, 0, f"error: {type(exc).__name__}: {exc}", []

    tasks = list(symbols)
    if workers <= 1 or len(tasks) <= 1:
        outcomes = [_one(symbol) for symbol in tasks]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_one, tasks))

    for symbol, rows, status, days in outcomes:
        if status == "ok":
            result.ok += 1
            result.rows += rows
            seen.update(days)
        elif status in ("empty", "out-of-window"):
            result.empty.append(symbol)
        else:
            result.failures[symbol] = status

    result.dates = sorted(seen)
    logger.info(
        "分钟线入库：成功 {} / 空 {} / 失败 {}，共 {} 行，覆盖 {} 个交易日",
        result.ok,
        len(result.empty),
        len(result.failures),
        result.rows,
        len(result.dates),
    )
    return result
