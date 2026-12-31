"""事后胜率追踪（U1）：详细设计 §12。

口径：
- T 日榜单，T+1 开盘买入；若 T+1 开盘即涨停（一字板）或停牌，顺延到后续
  第一个可买日开盘，最多顺延 ``max_defer_days`` 个交易日。
- 持有窗 N ∈ {1,5,10,20}：入场日开盘 → 第 N 个交易日收盘（N=1 即当日开盘到收盘）。
- 个股收益 = 复权收盘 / 复权开盘 - 1；基准收益同窗口 000300 开盘 → 收盘。
- 超额 = 个股累计收益 - 基准累计收益（等价于 Π(1+r_i) - Π(1+r_b)）；hit = 超额 > 0。
- 结果落 ``strategy_signal`` 扩展字段与 ``data/hit_tracking`` parquet。
"""

from __future__ import annotations

import json
import os
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

import pandas as pd
from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.data.adjust import AdjustmentEngine
from quant.data.events import load_events
from quant.data.index_members import CSI300, load_index_daily
from quant.data.store import read_daily

HORIZONS = (1, 5, 10, 20)
DEFAULT_BENCHMARK = CSI300
DEFAULT_MAX_DEFER_DAYS = 10
TRACKED_STATUSES = ("hit", "miss")
STATUS_PENDING = "pending"
STATUS_UNBUYABLE = "unbuyable"

HIT_COLUMNS = [
    "strategy_id",
    "trade_date",
    "symbol",
    "horizon",
    "entry_date",
    "entry_price",
    "entry_price_adj",
    "deferred_days",
    "exit_date",
    "exit_price_adj",
    "stock_return",
    "benchmark_return",
    "excess",
    "hit",
    "status",
]
_KEY_COLUMNS = ("strategy_id", "trade_date", "symbol", "horizon")
_SIGNAL_KEY = ("strategy_id", "trade_date", "symbol")
_DATE_COLUMNS = ("trade_date", "entry_date", "exit_date")
_GROWTH_PREFIXES = ("300", "301", "688", "689")


def _as_key_list(columns: Sequence[str]) -> Any:
    """pandas 需要 list 形式的列键，stub 却只认 Sequence；运行时统一转 list。"""
    return list(columns)


@dataclass(frozen=True)
class HitTrackingSettings:
    """胜率回填参数。"""

    horizons: tuple[int, ...] = HORIZONS
    benchmark: str = DEFAULT_BENCHMARK
    max_defer_days: int = DEFAULT_MAX_DEFER_DAYS

    def __post_init__(self) -> None:
        if not self.horizons:
            raise ValueError("horizons 不能为空")
        if any(int(h) <= 0 for h in self.horizons):
            raise ValueError(f"持有窗必须为正：{self.horizons}")
        if len(set(self.horizons)) != len(self.horizons):
            raise ValueError(f"持有窗重复：{self.horizons}")
        if not 1 <= self.max_defer_days <= 120:
            raise ValueError("max_defer_days 必须在 1~120 内")


@dataclass
class HitBackfillResult:
    """一次回填的结果摘要。"""

    rows: pd.DataFrame
    paths: list[Path]
    updated_signals: int

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def status_counts(self) -> dict[str, int]:
        if self.rows.empty:
            return {}
        counts = cast(pd.Series, self.rows["status"].value_counts())
        return {str(k): int(v) for k, v in counts.items()}

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "n_rows": self.n_rows,
                "updated_signals": self.updated_signals,
                "status_counts": self.status_counts(),
                "paths": [str(p) for p in self.paths],
            }
        )


@dataclass(frozen=True)
class _Entry:
    entry_date: date
    entry_price: float
    entry_price_adj: float
    deferred_days: int


@dataclass(frozen=True)
class _SymbolBars:
    frame: pd.DataFrame
    dates: list[date]


# ---- 纯计算 ----


def compute_hit_tracking(
    signals: pd.DataFrame | Sequence[Any],
    bars: pd.DataFrame,
    benchmark: pd.DataFrame,
    *,
    settings: HitTrackingSettings | None = None,
) -> pd.DataFrame:
    """计算榜单事后表现（纯函数，不读写库）。

    signals: 至少含 trade_date/symbol，strategy_id 缺省为 0；也接受 Signal 序列。
    bars: 长表，含 symbol/date/open/close；可选 hfq_open/hfq_close 用于复权收益，
          volume/tradestatus/isST 用于停牌与 ST 涨停判断。
    benchmark: 含 date/open/close 的指数日线。
    """
    cfg = settings or HitTrackingSettings()
    signal_frame = _normalize_signals(signals)
    if signal_frame.empty:
        return _empty_frame()

    bar_frame = _normalize_bars(bars)
    bench = _normalize_benchmark(benchmark)
    if bench.empty:
        raise ValueError("基准指数日线为空，无法计算事后胜率")

    calendar = cast(list[date], bench["date"].tolist())
    bench_open = {
        cast(date, row.date): float(row.open)
        for row in cast(Any, bench.itertuples(index=False))
        if pd.notna(row.open)
    }
    bench_close = {
        cast(date, row.date): float(row.close)
        for row in cast(Any, bench.itertuples(index=False))
        if pd.notna(row.close)
    }

    symbol_bars: dict[str, _SymbolBars] = {}
    if not bar_frame.empty:
        for symbol, group in bar_frame.groupby("symbol", sort=False):
            ordered = group.sort_values("date").reset_index(drop=True)
            symbol_bars[str(symbol)] = _SymbolBars(
                frame=ordered,
                dates=cast(list[date], ordered["date"].tolist()),
            )

    rows: list[dict[str, Any]] = []
    for signal in cast(Any, signal_frame.itertuples(index=False)):
        trade_date = cast(date, signal.trade_date)
        symbol = str(signal.symbol)
        strategy_id = int(signal.strategy_id)
        bars_for_symbol = symbol_bars.get(symbol)
        t1_pos = bisect_right(calendar, trade_date)
        entry = _find_entry(
            bars_for_symbol,
            calendar,
            t1_pos,
            cfg.max_defer_days,
            symbol,
        )
        for horizon in cfg.horizons:
            rows.append(
                _evaluate(
                    strategy_id=strategy_id,
                    trade_date=trade_date,
                    symbol=symbol,
                    horizon=int(horizon),
                    entry=entry,
                    bars=bars_for_symbol,
                    calendar=calendar,
                    bench_open=bench_open,
                    bench_close=bench_close,
                )
            )

    return pd.DataFrame(rows, columns=pd.Index(HIT_COLUMNS))


def _evaluate(
    *,
    strategy_id: int,
    trade_date: date,
    symbol: str,
    horizon: int,
    entry: _Entry | None,
    bars: _SymbolBars | None,
    calendar: list[date],
    bench_open: Mapping[date, float],
    bench_close: Mapping[date, float],
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "strategy_id": strategy_id,
        "trade_date": trade_date,
        "symbol": symbol,
        "horizon": horizon,
        "entry_date": None,
        "entry_price": None,
        "entry_price_adj": None,
        "deferred_days": None,
        "exit_date": None,
        "exit_price_adj": None,
        "stock_return": None,
        "benchmark_return": None,
        "excess": None,
        "hit": None,
        "status": STATUS_UNBUYABLE,
    }
    if entry is None:
        return base

    base.update(
        {
            "entry_date": entry.entry_date,
            "entry_price": entry.entry_price,
            "entry_price_adj": entry.entry_price_adj,
            "deferred_days": entry.deferred_days,
        }
    )

    entry_pos = bisect_left(calendar, entry.entry_date)
    exit_pos = entry_pos + horizon - 1
    if exit_pos >= len(calendar):
        base["status"] = STATUS_PENDING
        return base

    exit_date = calendar[exit_pos]
    base["exit_date"] = exit_date
    exit_close = _last_adj_close(bars, exit_date, lower=entry.entry_date)
    bench_entry = bench_open.get(entry.entry_date)
    bench_exit = bench_close.get(exit_date)
    if exit_close is None or bench_entry is None or bench_exit is None or bench_entry <= 0:
        base["status"] = STATUS_PENDING
        return base

    stock_return = exit_close / entry.entry_price_adj - 1.0
    benchmark_return = bench_exit / bench_entry - 1.0
    excess = stock_return - benchmark_return
    hit = excess > 0

    base.update(
        {
            "exit_price_adj": exit_close,
            "stock_return": stock_return,
            "benchmark_return": benchmark_return,
            "excess": excess,
            "hit": bool(hit),
            "status": "hit" if hit else "miss",
        }
    )
    return base


def _find_entry(
    bars: _SymbolBars | None,
    calendar: list[date],
    t1_pos: int,
    max_defer_days: int,
    symbol: str,
) -> _Entry | None:
    """从 T+1 起寻找第一个可买日（开盘未涨停、非停牌）。"""
    if bars is None or not bars.dates or t1_pos >= len(calendar):
        return None

    last_pos = min(t1_pos + max_defer_days - 1, len(calendar) - 1)
    for pos in range(t1_pos, last_pos + 1):
        day = calendar[pos]
        row = _bar_at(bars, day)
        if row is None or _is_suspended(row):
            continue

        prev_close = _float_or_none(row.get("prev_close"))
        open_raw = _float_or_none(row.get("open"))
        entry_adj = _float_or_none(row.get("adj_open"))
        if (
            prev_close is None
            or open_raw is None
            or entry_adj is None
            or prev_close <= 0
            or open_raw <= 0
            or entry_adj <= 0
        ):
            continue

        ratio = _limit_ratio(symbol, bool(row.get("is_st", False)))
        if Decimal(str(open_raw)) >= _limit_up(prev_close, ratio):
            continue

        return _Entry(
            entry_date=day,
            entry_price=open_raw,
            entry_price_adj=entry_adj,
            deferred_days=pos - t1_pos,
        )
    return None


def _bar_at(bars: _SymbolBars, day: date) -> pd.Series | None:
    pos = bisect_left(bars.dates, day)
    if pos < len(bars.dates) and bars.dates[pos] == day:
        return cast(pd.Series, bars.frame.iloc[pos])
    return None


def _last_adj_close(bars: _SymbolBars | None, exit_date: date, *, lower: date) -> float | None:
    """退出日（或之前最近一个交易日）的复权收盘；停牌/退市按最后可得价。"""
    if bars is None or not bars.dates:
        return None
    pos = bisect_right(bars.dates, exit_date) - 1
    while pos >= 0 and bars.dates[pos] >= lower:
        row = bars.frame.iloc[pos]
        value = _float_or_none(row.get("adj_close"))
        if value is not None and value > 0:
            return value
        pos -= 1
    return None


def _limit_ratio(symbol: str, is_st: bool) -> Decimal:
    code, _, suffix = symbol.partition(".")
    if suffix.upper() == "BJ":
        return Decimal("0.30")
    if code.startswith(_GROWTH_PREFIXES):
        return Decimal("0.20")
    return Decimal("0.05") if is_st else Decimal("0.10")


def _limit_up(pre_close: float, ratio: Decimal) -> Decimal:
    return (Decimal(str(pre_close)) * (Decimal("1") + ratio)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _is_suspended(row: pd.Series) -> bool:
    status = _float_or_none(row.get("tradestatus"))
    if status is not None and status == 0:
        return True
    volume = _float_or_none(row.get("volume"))
    return volume is not None and volume <= 0


# ---- 标准化 ----


def _normalize_signals(signals: pd.DataFrame | Sequence[Any]) -> pd.DataFrame:
    if isinstance(signals, pd.DataFrame):
        frame = signals.copy()
    else:
        records = []
        for item in signals:
            if isinstance(item, Mapping):
                records.append(
                    {
                        "strategy_id": item.get("strategy_id", 0),
                        "trade_date": item.get("trade_date"),
                        "symbol": item.get("symbol"),
                    }
                )
            else:
                records.append(
                    {
                        "strategy_id": getattr(item, "strategy_id", 0),
                        "trade_date": getattr(item, "trade_date", None),
                        "symbol": getattr(item, "symbol", None),
                    }
                )
        frame = pd.DataFrame(records)

    if frame.empty:
        return pd.DataFrame(columns=pd.Index(["strategy_id", "trade_date", "symbol"]))

    missing = [col for col in ("trade_date", "symbol") if col not in frame.columns]
    if missing:
        raise ValueError(f"signals 缺少列 {missing}")
    if "strategy_id" not in frame.columns:
        frame["strategy_id"] = 0

    frame = cast(pd.DataFrame, frame[["strategy_id", "trade_date", "symbol"]].copy())
    numeric = cast(pd.Series, pd.to_numeric(frame["strategy_id"], errors="coerce"))
    frame["strategy_id"] = numeric.fillna(0).astype(int)
    frame["trade_date"] = cast(pd.Series, frame["trade_date"]).map(_as_date)
    frame["symbol"] = cast(pd.Series, frame["symbol"]).astype(str)
    cleaned = cast(pd.DataFrame, frame.dropna(subset=_as_key_list(_SIGNAL_KEY)))
    unique = cast(
        pd.DataFrame,
        cleaned.drop_duplicates(subset=_as_key_list(_SIGNAL_KEY), keep="last"),
    )
    return cast(
        pd.DataFrame,
        unique.sort_values(_as_key_list(_SIGNAL_KEY)).reset_index(drop=True),
    )


def _normalize_bars(bars: pd.DataFrame | None) -> pd.DataFrame:
    columns = [
        "symbol",
        "date",
        "open",
        "close",
        "adj_open",
        "adj_close",
        "prev_close",
        "is_st",
        "tradestatus",
        "volume",
    ]
    if bars is None or len(bars) == 0:
        return pd.DataFrame(columns=pd.Index(columns))

    frame = bars.copy()
    if "date" not in frame.columns and "trade_date" in frame.columns:
        frame = frame.rename(columns={"trade_date": "date"})
    missing = [col for col in ("symbol", "date", "open", "close") if col not in frame.columns]
    if missing:
        raise ValueError(f"bars 缺少列 {missing}")

    frame["symbol"] = frame["symbol"].astype(str)
    frame["date"] = frame["date"].map(_as_date)
    for col in ("open", "close", "volume", "tradestatus", "pre_close"):
        if col in frame.columns:
            frame[col] = pd.to_numeric(frame[col], errors="coerce")

    frame = frame.sort_values(["symbol", "date"]).drop_duplicates(
        subset=["symbol", "date"], keep="last"
    )

    if "pre_close" in frame.columns:
        frame["prev_close"] = frame["pre_close"]
        fallback = frame.groupby("symbol", sort=False)["close"].shift(1)
        frame["prev_close"] = frame["prev_close"].where(frame["prev_close"].notna(), fallback)
    else:
        frame["prev_close"] = frame.groupby("symbol", sort=False)["close"].shift(1)

    if "isST" in frame.columns:
        frame["is_st"] = frame["isST"].fillna(0).astype(bool)
    elif "is_st" in frame.columns:
        frame["is_st"] = frame["is_st"].fillna(0).astype(bool)
    else:
        frame["is_st"] = False

    frame["adj_open"] = _adjusted_column(frame, "hfq_open", "open")
    frame["adj_close"] = _adjusted_column(frame, "hfq_close", "close")

    return cast(pd.DataFrame, frame.reset_index(drop=True)[columns])


def _adjusted_column(frame: pd.DataFrame, adjusted: str, raw: str) -> pd.Series:
    if adjusted in frame.columns:
        values = cast(pd.Series, pd.to_numeric(frame[adjusted], errors="coerce"))
        return cast(pd.Series, values.where(values > 0, frame[raw]))
    return cast(pd.Series, frame[raw])


def _normalize_benchmark(benchmark: pd.DataFrame) -> pd.DataFrame:
    if benchmark is None or len(benchmark) == 0:
        return pd.DataFrame(columns=pd.Index(["date", "open", "close"]))
    frame = benchmark.copy()
    if "date" not in frame.columns and "trade_date" in frame.columns:
        frame = frame.rename(columns={"trade_date": "date"})
    missing = [col for col in ("date", "open", "close") if col not in frame.columns]
    if missing:
        raise ValueError(f"benchmark 缺少列 {missing}")
    frame["date"] = frame["date"].map(_as_date)
    frame["open"] = pd.to_numeric(frame["open"], errors="coerce")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    return cast(
        pd.DataFrame,
        frame.dropna(subset=["date", "close"])
        .drop_duplicates(subset="date", keep="last")
        .sort_values("date")
        .reset_index(drop=True)[["date", "open", "close"]],
    )


# ---- Parquet 存储与查询 ----


def hit_tracking_path(data_dir: Path, strategy_id: int, trade_date: date) -> Path:
    day = _as_date(trade_date)
    return (
        Path(data_dir)
        / "hit_tracking"
        / f"strategy_id={int(strategy_id)}"
        / f"year={day.year}"
        / "part.parquet"
    )


def store_hit_tracking(data_dir: Path, rows: pd.DataFrame) -> list[Path]:
    """按策略×年写入 parquet；同 (策略, 日期, 代码, 持有窗) 覆盖，幂等。"""
    if rows is None or len(rows) == 0:
        return []

    frame = rows.copy()
    for col in HIT_COLUMNS:
        if col not in frame.columns:
            frame[col] = None
    frame["_year"] = cast(pd.Series, frame["trade_date"]).map(lambda value: _as_date(value).year)

    written: list[Path] = []
    grouped = cast(Any, frame.groupby(["strategy_id", "_year"], sort=True))
    for (strategy_id, year), group in grouped:
        part = cast(pd.DataFrame, group.drop(columns="_year"))
        path = hit_tracking_path(Path(data_dir), int(strategy_id), date(int(year), 1, 1))
        merged = _merge_partition(path, part)
        if merged.empty:
            if path.exists():
                path.unlink()
            continue
        _write_parquet_atomic(path, merged)
        written.append(path)
    return written


def _merge_partition(path: Path, part: pd.DataFrame) -> pd.DataFrame:
    new = _prepare_for_parquet(part)
    if not path.exists():
        return new

    old = cast(pd.DataFrame, pd.read_parquet(path))
    old = cast(pd.DataFrame, old[pd.Index(HIT_COLUMNS)].copy())
    for col in _DATE_COLUMNS:
        old[col] = pd.to_datetime(old[col])
    old["hit"] = old["hit"].astype("boolean")

    new_keys = pd.MultiIndex.from_frame(cast(pd.DataFrame, new[pd.Index(_KEY_COLUMNS)]))
    old_keys = pd.MultiIndex.from_frame(cast(pd.DataFrame, old[pd.Index(_KEY_COLUMNS)]))
    kept = cast(pd.DataFrame, old.loc[~old_keys.isin(new_keys)])
    merged = pd.concat([kept, new], ignore_index=True)
    return cast(
        pd.DataFrame,
        merged.sort_values(_as_key_list(_KEY_COLUMNS)).reset_index(drop=True)[
            pd.Index(HIT_COLUMNS)
        ],
    )


def _prepare_for_parquet(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out["strategy_id"] = out["strategy_id"].astype(int)
    out["horizon"] = out["horizon"].astype(int)
    for col in _DATE_COLUMNS:
        out[col] = pd.to_datetime(out[col])
    out["hit"] = out["hit"].astype("boolean")
    selected = cast(pd.DataFrame, out[pd.Index(HIT_COLUMNS)])
    return cast(
        pd.DataFrame, selected.sort_values(_as_key_list(_KEY_COLUMNS)).reset_index(drop=True)
    )


def _write_parquet_atomic(path: Path, frame: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    frame.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def load_hit_tracking(
    data_dir: Path,
    *,
    strategy_id: int | None = None,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """读取 parquet 记录；日期区间按榜单日 trade_date 过滤。"""
    root = Path(data_dir) / "hit_tracking"
    if strategy_id is None:
        files = sorted(root.glob("strategy_id=*/year=*/part.parquet"))
    else:
        files = sorted((root / f"strategy_id={int(strategy_id)}").glob("year=*/part.parquet"))
    if not files:
        return _empty_frame()

    frames = [pd.read_parquet(path) for path in files]
    frame = cast(pd.DataFrame, pd.concat(frames, ignore_index=True))
    for col in _DATE_COLUMNS:
        frame[col] = _date_series(cast(pd.Series, frame[col]))

    if start is not None:
        frame = cast(pd.DataFrame, frame[frame["trade_date"] >= start])
    if end is not None:
        frame = cast(pd.DataFrame, frame[frame["trade_date"] <= end])

    return cast(
        pd.DataFrame,
        frame.sort_values(_as_key_list(_KEY_COLUMNS)).reset_index(drop=True)[pd.Index(HIT_COLUMNS)],
    )


def hit_rate_timeseries(
    data_dir: Path,
    strategy_id: int,
    *,
    horizon: int | None = None,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """按 榜单日 × 持有窗 的命中率与平均超额时序（只统计已到期 hit/miss）。"""
    columns = [
        "strategy_id",
        "trade_date",
        "horizon",
        "n",
        "hits",
        "hit_rate",
        "avg_excess",
    ]
    rows = load_hit_tracking(data_dir, strategy_id=strategy_id, start=start, end=end)
    if rows.empty:
        return pd.DataFrame(columns=pd.Index(columns))

    tracked = cast(pd.DataFrame, rows[rows["status"].isin(TRACKED_STATUSES)].copy())
    if horizon is not None:
        tracked = cast(pd.DataFrame, tracked[tracked["horizon"] == int(horizon)])
    if tracked.empty:
        return pd.DataFrame(columns=pd.Index(columns))

    hit_series = cast(pd.Series, tracked["hit"])
    tracked["_hit"] = hit_series.fillna(False).astype(bool).astype(int)
    grouped = cast(
        pd.DataFrame,
        tracked.groupby(["strategy_id", "trade_date", "horizon"], as_index=False).agg(
            n=("symbol", "size"),
            hits=("_hit", "sum"),
            avg_excess=("excess", "mean"),
        ),
    )
    grouped["hit_rate"] = cast(pd.Series, grouped["hits"]) / cast(pd.Series, grouped["n"])
    selected = cast(pd.DataFrame, grouped[pd.Index(columns)])
    return cast(
        pd.DataFrame,
        selected.sort_values(_as_key_list(("trade_date", "horizon"))).reset_index(drop=True),
    )


def hit_rate_summary(
    data_dir: Path,
    *,
    strategy_id: int | None = None,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """按 策略 × 持有窗 汇总命中率、平均超额与到期状态分布。"""
    columns = [
        "strategy_id",
        "horizon",
        "n_rows",
        "n_tracked",
        "hits",
        "hit_rate",
        "avg_excess",
        "avg_stock_return",
        "avg_benchmark_return",
    ]
    rows = load_hit_tracking(data_dir, strategy_id=strategy_id, start=start, end=end)
    if rows.empty:
        return pd.DataFrame(columns=pd.Index(columns))

    rows = cast(pd.DataFrame, rows.copy())
    rows["_tracked"] = cast(pd.Series, rows["status"]).isin(TRACKED_STATUSES).astype(int)
    rows["_hit"] = cast(pd.Series, rows["hit"]).fillna(False).astype(bool).astype(int)
    grouped = cast(
        pd.DataFrame,
        rows.groupby(["strategy_id", "horizon"], as_index=False).agg(
            n_rows=("symbol", "size"),
            n_tracked=("_tracked", "sum"),
            hits=("_hit", "sum"),
            avg_excess=("excess", "mean"),
            avg_stock_return=("stock_return", "mean"),
            avg_benchmark_return=("benchmark_return", "mean"),
        ),
    )
    denominator = cast(pd.Series, grouped["n_tracked"]).where(
        cast(pd.Series, grouped["n_tracked"]) > 0
    )
    grouped["hit_rate"] = cast(pd.Series, grouped["hits"]) / denominator
    selected = cast(pd.DataFrame, grouped[pd.Index(columns)])
    return cast(
        pd.DataFrame,
        selected.sort_values(_as_key_list(("strategy_id", "horizon"))).reset_index(drop=True),
    )


# ---- 历史回填 ----


def backfill_hit_tracking(
    conn: Connection,
    data_dir: Path,
    *,
    strategy_id: int | None = None,
    start: date | None = None,
    end: date | None = None,
    settings: HitTrackingSettings | None = None,
    adjust: bool = True,
) -> HitBackfillResult:
    """回填历史榜单胜率：读信号 → 本地行情 → 计算 → parquet → 回写 strategy_signal。

    adjust=True 时使用后复权（hfq），不再使用前复权；调用方负责 commit；
    同区间重复执行结果一致（parquet 覆盖、DB 覆盖）。
    """
    cfg = settings or HitTrackingSettings()
    signals = _load_signals(conn, strategy_id=strategy_id, start=start, end=end)
    if signals.empty:
        return HitBackfillResult(rows=_empty_frame(), paths=[], updated_signals=0)

    benchmark_code = _benchmark_code(cfg.benchmark)
    benchmark = load_index_daily(Path(data_dir), benchmark_code)
    if benchmark is None or benchmark.empty:
        raise ValueError(
            f"缺少基准指数日线 {benchmark_code}；先调用 "
            "quant.data.index_members.ingest_index_daily 入库"
        )
    benchmark = _normalize_benchmark(benchmark)

    first_day = cast(date, cast(pd.Series, signals["trade_date"]).min())
    last_day = cast(date, cast(pd.Series, signals["trade_date"]).max())
    window_start = first_day - timedelta(days=15)
    window_end = last_day + timedelta(days=45)
    bench_window = cast(
        pd.DataFrame,
        benchmark[(benchmark["date"] >= window_start) & (benchmark["date"] <= window_end)],
    )

    engine = AdjustmentEngine(load_events(conn)) if adjust else None
    frames: list[pd.DataFrame] = []
    for symbol in sorted(signals["symbol"].unique()):
        raw = read_daily(Path(data_dir), str(symbol))
        if raw is None or raw.empty:
            continue
        raw = cast(pd.DataFrame, raw.copy())
        raw["date"] = cast(pd.Series, raw["date"]).map(_as_date)
        adjusted = (
            cast(pd.DataFrame, engine.calculate_hfq(str(symbol), raw))
            if engine is not None
            else raw
        )
        adjusted = cast(
            pd.DataFrame,
            adjusted[(adjusted["date"] >= window_start) & (adjusted["date"] <= window_end)].copy(),
        )
        if adjusted.empty:
            continue
        adjusted["symbol"] = str(symbol)
        frames.append(adjusted)

    bars = pd.concat(frames, ignore_index=True) if frames else _empty_bars()
    rows = compute_hit_tracking(signals, bars, bench_window, settings=cfg)
    paths = store_hit_tracking(Path(data_dir), rows)
    updated = update_signal_hits(conn, rows)
    return HitBackfillResult(rows=rows, paths=paths, updated_signals=updated)


def update_signal_hits(conn: Connection, rows: pd.DataFrame) -> int:
    """把逐持有窗结果聚合成 hit_summary 回写 strategy_signal。"""
    if rows is None or len(rows) == 0:
        return 0
    frame = cast(pd.DataFrame, rows.copy())
    params: list[tuple[Any, ...]] = []
    grouped = cast(
        Any,
        frame.groupby(["strategy_id", "trade_date", "symbol"], sort=False),
    )
    for (strategy_id, trade_date, symbol), group in grouped:
        ordered = cast(pd.DataFrame, group.sort_values("horizon"))
        first = ordered.iloc[0]
        horizons: dict[str, Any] = {}
        for row in cast(Any, ordered.itertuples(index=False)):
            horizons[str(int(row.horizon))] = {
                "status": str(row.status),
                "exit_date": _iso_or_none(row.exit_date),
                "stock_return": _float_or_none(row.stock_return),
                "benchmark_return": _float_or_none(row.benchmark_return),
                "excess": _float_or_none(row.excess),
                "hit": _bool_or_none(row.hit),
            }
        summary = {
            "entry_date": _iso_or_none(first["entry_date"]),
            "entry_price": _float_or_none(first["entry_price"]),
            "deferred_days": _int_or_none(first["deferred_days"]),
            "horizons": horizons,
        }
        params.append(
            (
                _date_or_none(first["entry_date"]),
                _float_or_none(first["entry_price"]),
                _int_or_none(first["deferred_days"]),
                json.dumps(jsonable(summary), ensure_ascii=False),
                int(strategy_id),
                _as_date(trade_date),
                str(symbol),
            )
        )

    if not params:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            UPDATE strategy_signal
            SET entry_date = %s,
                entry_price = %s,
                entry_deferred_days = %s,
                hit_summary = %s,
                hit_updated_at = now()
            WHERE strategy_id = %s AND trade_date = %s AND symbol = %s
            """,
            params,
        )
        count = cur.rowcount
    return int(count) if count is not None and count > 0 else len(params)


def _load_signals(
    conn: Connection,
    *,
    strategy_id: int | None,
    start: date | None,
    end: date | None,
) -> pd.DataFrame:
    clauses: list[str] = []
    params: list[Any] = []
    if strategy_id is not None:
        clauses.append("strategy_id = %s")
        params.append(int(strategy_id))
    if start is not None:
        clauses.append("trade_date >= %s")
        params.append(start)
    if end is not None:
        clauses.append("trade_date <= %s")
        params.append(end)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT strategy_id, trade_date, symbol FROM strategy_signal"
        f"{where} ORDER BY strategy_id, trade_date, symbol"
    )
    with conn.cursor() as cur:
        cur.execute(cast(Any, sql), params)
        records = cur.fetchall()
    if not records:
        return pd.DataFrame(columns=pd.Index(["strategy_id", "trade_date", "symbol"]))
    frame = pd.DataFrame(records, columns=pd.Index(["strategy_id", "trade_date", "symbol"]))
    frame["trade_date"] = cast(pd.Series, frame["trade_date"]).map(_as_date)
    frame["symbol"] = cast(pd.Series, frame["symbol"]).astype(str)
    return cast(
        pd.DataFrame,
        frame.drop_duplicates(subset=["strategy_id", "trade_date", "symbol"])
        .sort_values(["strategy_id", "trade_date", "symbol"])
        .reset_index(drop=True),
    )


# ---- 小工具 ----


def _benchmark_code(value: str) -> str:
    code = value.strip().upper()
    if code.isdigit() and len(code) == 6:
        return f"{code}.SH"
    return code


def _as_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, pd.Timestamp):
        return value
    return cast(date, pd.Timestamp(value).date())


def _date_or_none(value: Any) -> date | None:
    if value is None or bool(pd.isna(value)):
        return None
    return _as_date(value)


def _iso_or_none(value: Any) -> str | None:
    day = _date_or_none(value)
    return day.isoformat() if day is not None else None


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        if bool(pd.isna(value)):
            return None
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if pd.notna(number) else None


def _int_or_none(value: Any) -> int | None:
    number = _float_or_none(value)
    return int(number) if number is not None else None


def _bool_or_none(value: Any) -> bool | None:
    if value is None or bool(pd.isna(value)):
        return None
    return bool(value)


def _date_series(series: pd.Series) -> pd.Series:
    values = pd.to_datetime(series, errors="coerce")
    return pd.Series(
        [value.date() if pd.notna(value) else None for value in values],
        index=series.index,
        dtype=object,
    )


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=pd.Index(HIT_COLUMNS))


def _empty_bars() -> pd.DataFrame:
    return pd.DataFrame(
        columns=pd.Index(
            [
                "symbol",
                "date",
                "open",
                "close",
                "adj_open",
                "adj_close",
                "prev_close",
                "is_st",
                "tradestatus",
                "volume",
            ]
        )
    )
