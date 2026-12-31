"""Measure the daily event loop on a local single-symbol partition."""

import argparse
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("partition", type=Path)
    args = parser.parse_args()
    bars = pd.read_parquet(args.partition).rename(columns={"date": "trade_date"})
    bars["symbol"] = args.partition.stem.removeprefix("symbol=")
    dates = pd.to_datetime(bars["trade_date"]).dt.date
    bars["trade_date"] = dates
    engine = BacktestEngine(Observe())
    times = []
    for _ in range(5):
        start = perf_counter()
        result = engine.run(bars, dates.min(), dates.max())
        times.append(perf_counter() - start)
    print(f"{len(result.nav_curve)} sessions, median of 5 runs: {median(times):.4f}s")


if __name__ == "__main__":
    main()
