"""Measure the daily event loop on a single partition or a full yearly directory."""

import argparse
import sys
from datetime import date
from pathlib import Path
from statistics import median
from time import perf_counter

import pandas as pd

from quant.account import Account
from quant.backtest.engine import BacktestEngine
from quant.matcher import Order


class Observe:
    def generate_signals(
        self, trade_date: date, bars: pd.DataFrame, account: Account
    ) -> list[Order]:
        return []


def load_bars(partition: Path) -> pd.DataFrame:
    paths = sorted(partition.glob("symbol=*.parquet")) if partition.is_dir() else [partition]
    if not paths:
        raise ValueError("目录中没有日线分区")
    frames: list[pd.DataFrame] = []
    for path in paths:
        frame = pd.read_parquet(path).rename(columns={"date": "trade_date"})
        frame["symbol"] = path.stem.removeprefix("symbol=")
        frames.append(frame)
    bars = pd.concat(frames, ignore_index=True)
    dates = pd.DatetimeIndex(bars["trade_date"])
    if dates.empty or dates.hasnans:
        raise ValueError("日线为空或交易日期缺失")
    bars["trade_date"] = dates.to_series(index=bars.index).dt.date
    return bars


def peak_memory() -> str:
    if sys.platform not in ("darwin", "linux"):
        return "unavailable"
    import resource

    divisor = 1024**2 if sys.platform == "darwin" else 1024
    return f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor:.1f} MiB"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("partition", type=Path)
    args = parser.parse_args()
    started = perf_counter()
    bars = load_bars(args.partition)
    dates = bars["trade_date"]
    first, last = dates.min(), dates.max()
    if not isinstance(first, date) or not isinstance(last, date):
        raise ValueError("交易日期范围无效")
    elapsed = perf_counter() - started
    print(f"{bars['symbol'].nunique()} symbols, {len(bars)} rows, load: {elapsed:.4f}s", flush=True)
    engine = BacktestEngine(Observe())
    times = []
    for _ in range(5):
        start = perf_counter()
        result = engine.run(bars, first, last)
        times.append(perf_counter() - start)
    print(f"{len(result.nav_curve)} sessions, median of 5 runs: {median(times):.4f}s")
    print(f"process peak RSS including load: {peak_memory()}")


if __name__ == "__main__":
    main()
