"""行情图与因子共用的技术指标公式。"""

from __future__ import annotations

from typing import cast

import numpy as np
import pandas as pd

ALGORITHM_VERSION = "ma-macd-kdj-rsi-boll-v1"


def wilder_rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Wilder RSI，保留首个有效值前的 warmup 空值。"""
    values = close.astype(float)
    delta = values.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = gain.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = cast(pd.Series, 100 - 100 / (1 + rs))
    return rsi.mask((avg_loss == 0) & (avg_gain > 0), 100.0)


def add_technical_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    """在原行情列上追加 MA/MACD/KDJ/RSI/BOLL，不修改输入。"""
    result = frame.copy()
    close = cast(pd.Series, result["close"]).astype(float)
    high = result["high"].astype(float)
    low = result["low"].astype(float)

    for window in (5, 10, 20, 60):
        result[f"ma{window}"] = close.rolling(window, min_periods=window).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    result["dif"] = ema12 - ema26
    result["dea"] = result["dif"].ewm(span=9, adjust=False).mean()
    result["macd"] = 2 * (result["dif"] - result["dea"])

    lowest = low.rolling(9, min_periods=9).min()
    highest = high.rolling(9, min_periods=9).max()
    spread = highest - lowest
    rsv = (close - lowest) / spread.replace(0, np.nan) * 100
    rsv = rsv.where(spread != 0, 50.0)
    k_values: list[float | None] = []
    d_values: list[float | None] = []
    k = 50.0
    d = 50.0
    for value in rsv:
        if pd.isna(value):
            k_values.append(None)
            d_values.append(None)
            continue
        k = 2 / 3 * k + 1 / 3 * float(value)
        d = 2 / 3 * d + 1 / 3 * k
        k_values.append(k)
        d_values.append(d)
    result["k"] = k_values
    result["d"] = d_values
    result["j"] = [
        None if k is None or d is None else 3 * k - 2 * d
        for k, d in zip(k_values, d_values, strict=True)
    ]

    result["rsi"] = wilder_rsi(close)
    result["boll_mid"] = close.rolling(20, min_periods=20).mean()
    deviation = close.rolling(20, min_periods=20).std(ddof=0)
    result["boll_upper"] = result["boll_mid"] + 2 * deviation
    result["boll_lower"] = result["boll_mid"] - 2 * deviation
    result["change"] = close.diff()
    result["pct_change"] = close.pct_change(fill_method=None) * 100
    return result


__all__ = ["ALGORITHM_VERSION", "add_technical_indicators", "wilder_rsi"]
