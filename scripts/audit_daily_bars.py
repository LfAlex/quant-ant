"""Read-only checks for yearly daily-bar partitions. Exit 1 on anomalies."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd


def audit_bars(
    frame: pd.DataFrame, year: int, *, vwap_details: list[dict[str, object]] | None = None
) -> dict[str, int]:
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
        flagged = comparable & outside
        checks["vwap_outside_range"] = int(flagged.sum())
        if vwap_details is not None:
            for position in np.flatnonzero(flagged.fillna(False)):
                vwap_details.append(
                    {
                        "date": str(dates.iloc[position].date()),
                        "low": float(prices.low.iloc[position]),
                        "high": float(prices.high.iloc[position]),
                        "volume_lots": float(volume.iloc[position]),
                        "amount": float(amount.iloc[position]),
                        "implied_price": float(vwap.iloc[position]),
                    }
                )
    return {key: count for key, count in checks.items() if count}


def volume_hypothesis(detail: dict[str, object]) -> str:
    """Test compatibility with the actual high/low, without the 2% detection buffer."""
    low, high, lots, amount = (
        cast(float, detail[key]) for key in ("low", "high", "volume_lots", "amount")
    )
    if not all(math.isfinite(x) for x in (low, high, lots, amount)) or not (
        0 < low <= high and lots > 0 and amount > 0
    ):
        return "invalid_input"
    if low <= amount / lots <= high:
        return "shares_instead_of_lots"
    if lots.is_integer():
        # The ingestion adapters round half to even. An odd lot excludes both ties.
        radius = 49 if int(lots) % 2 else 50
        first = max(int(lots) * 100 - radius, math.ceil(amount / high - 1e-8))
        last = min(int(lots) * 100 + radius, math.floor(amount / low + 1e-8))
        if first <= last:
            return "lot_rounding"
    return "unexplained"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("data/daily"))
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--symbol")
    parser.add_argument("--vwap-details", action="store_true")
    args = parser.parse_args()
    folder = args.root / f"year={args.year}"
    paths = sorted(folder.glob("symbol=*.parquet"))
    if args.symbol:
        paths = [path for path in paths if path.stem == f"symbol={args.symbol}"]
    if not paths:
        parser.error("No matching daily partitions")
    totals = Counter()
    hypotheses = Counter()
    for path in paths:
        try:
            details: list[dict[str, object]] = []
            issues = audit_bars(
                pd.read_parquet(path),
                args.year,
                vwap_details=details if args.vwap_details else None,
            )
        except (KeyError, OSError, ValueError, TypeError) as exc:
            print(f"{path}: {exc}")
            issues = {"unreadable": 1}
        if issues:
            totals.update(issues)
            report: dict[str, object] = {"file": str(path), "issues": issues}
            if details:
                for detail in details:
                    hypothesis = volume_hypothesis(detail)
                    detail["volume_hypothesis"] = hypothesis
                    hypotheses[hypothesis] += 1
                report["vwap_details"] = details
            print(json.dumps(report))
    summary: dict[str, object] = {"partitions": len(paths), "totals": totals}
    if args.vwap_details:
        summary["volume_hypotheses"] = hypotheses
    print(json.dumps(summary))
    return int(bool(totals))


if __name__ == "__main__":
    raise SystemExit(main())
