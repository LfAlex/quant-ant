"""Quarantine suspect daily liquidity after the close without rewriting stored bars."""

import pandas as pd

from quant.core.numeric import numeric_series


def isolate_liquidity(frame: pd.DataFrame) -> pd.DataFrame:
    """Input uses raw prices, yuan and lots. Preserve valuation and opening availability."""
    if not {"amount", "volume", "low", "high"}.issubset(frame.columns):
        return frame
    lots = numeric_series(frame["volume"])
    amount = numeric_series(frame["amount"])
    low = numeric_series(frame["low"])
    high = numeric_series(frame["high"])
    price = amount / (lots * 100).where(lots.gt(0))
    bad = (lots.gt(0) & amount.gt(0) & (price.lt(low * 0.98) | price.gt(high * 1.02))).fillna(False)
    if "tradestatus" in frame:
        bad &= numeric_series(frame["tradestatus"]).fillna(1).ne(0)
    if "is_suspended" in frame:
        bad &= ~frame["is_suspended"].fillna(False).astype(bool)
    if not bad.any():
        return frame
    clean = frame.copy()
    clean["invalid_liquidity"] = bad
    for field in ("amount", "volume", "turnover_rate"):
        if field in clean:
            clean[field] = clean[field].mask(bad)
    return clean
