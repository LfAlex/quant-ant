"""Read-only checks for yearly daily-bar partitions. Exit 1 on anomalies."""

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd


def audit_bars(frame: pd.DataFrame, year: int) -> dict[str, int]:
    dates = pd.to_datetime(frame["date"], errors="coerce")
    prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    volume = cast(pd.Series, pd.to_numeric(frame["volume"], errors="coerce"))
    suspended = pd.Series(False, index=frame.index)
    if "tradestatus" in frame:
        status = cast(pd.Series, pd.to_numeric(frame["tradestatus"], errors="coerce"))
        suspended = status.eq(0).fillna(False)
    active = ~suspended
    invalid_range = (prices.high < prices[["open", "close"]].max(axis=1)) | (
        prices.low > prices[["open", "close"]].min(axis=1)
    )
    invalid_price = (~np.isfinite(prices) | prices.le(0)).any(axis=1)
    checks = {
        "empty": int(frame.empty),
        "wrong_year_or_date": int(dates.dt.year.ne(year).sum()),
        "duplicate_date": int(dates.dt.normalize().duplicated().sum()),
        "invalid_ohlc": int((active & (invalid_price | invalid_range)).sum()),
        "invalid_volume": int(((~np.isfinite(volume) & active) | volume.lt(0)).sum()),
    }
    if "amount" in frame:
        amount = cast(pd.Series, pd.to_numeric(frame["amount"], errors="coerce"))
        checks["invalid_amount"] = int(((~np.isfinite(amount) & active) | amount.lt(0)).sum())
        # The store rounds shares to whole lots. Flag implied prices outside a 2% band.
        comparable = active & volume.gt(0) & amount.gt(0)
        vwap = amount / (volume * 100).where(comparable)
        outside = (vwap < prices.low * 0.98) | (vwap > prices.high * 1.02)
        checks["vwap_outside_range"] = int((comparable & outside).sum())
    return {key: count for key, count in checks.items() if count}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("data/daily"))
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--symbol")
    args = parser.parse_args()
    folder = args.root / f"year={args.year}"
    paths = sorted(folder.glob("symbol=*.parquet"))
    if args.symbol:
        paths = [path for path in paths if path.stem == f"symbol={args.symbol}"]
    if not paths:
        parser.error("No matching daily partitions")
    totals = Counter()
    for path in paths:
        try:
            issues = audit_bars(pd.read_parquet(path), args.year)
        except (KeyError, OSError, ValueError, TypeError) as exc:
            print(f"{path}: {exc}")
            issues = {"unreadable": 1}
        if issues:
            totals.update(issues)
            print(json.dumps({"file": str(path), "issues": issues}))
    print(json.dumps({"partitions": len(paths), "totals": totals}))
    return int(bool(totals))


if __name__ == "__main__":
    raise SystemExit(main())
