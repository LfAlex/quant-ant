"""Close-only marks and drawdown tracking for held instruments."""

from decimal import Decimal
from math import isfinite

import pandas as pd

from quant.account import Account


def mark_close(
    account: Account,
    closes: pd.Series,
    last_close: dict[str, float],
    peaks: dict[str, float],
    drawdowns: dict[str, float],
) -> float:
    prices: dict[str, Decimal] = {}
    for symbol, position in account.positions.items():
        if position.quantity <= 0:
            continue
        value = closes.get(symbol)
        if value is not None and value is not pd.NA:
            close = float(value)
            if isfinite(close) and close > 0:
                last_close[symbol] = close
        price = last_close.get(symbol)
        if price is None or price <= 0:
            continue
        prices[symbol] = Decimal(str(price))
        cost = float(position.avg_cost)
        peak = max(peaks.get(symbol, cost), cost, price)
        peaks[symbol] = peak
        drawdowns[symbol] = min(drawdowns.get(symbol, 0.0), price / peak - 1)
    return float(account.get_total_value(prices))
