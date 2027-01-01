"""新浪分钟线解析：`ak.stock_zh_a_minute` 返回 → `MinuteStore` 契约列。

源侧口径（2026-11-02 实测）：
- 返回**固定约 1,970 根**而非日期区间：period=1 约覆盖 8 个交易日，period=5 约 41 个；
  因此分钟线只能逐日采集累积，历史无法回补。
- `day` 为 Asia/Shanghai 本地时间字符串，无时区。
- 数值列是字符串，含空串；`volume` 单位股（与 `MinuteStore` 契约一致，非手）。
"""

from __future__ import annotations

import pandas as pd

from quant.core.numeric import numeric_series
from quant.data.minute_store import MINUTE_COLUMNS, empty_minute_frame

SINA_MINUTE_COLUMNS = ("day", "open", "high", "low", "close", "volume", "amount")
_NUMERIC_COLUMNS = ("open", "high", "low", "close", "volume", "amount")


def to_sina_symbol(symbol: str) -> str:
    """统一 symbol → 新浪代码（600519.SH → sh600519）。"""
    code, _, exchange = symbol.partition(".")
    if not exchange:
        raise ValueError(f"symbol 缺少交易所后缀：{symbol}")
    return f"{exchange.lower()}{code}"


def parse_sina_minutes(frame: pd.DataFrame | None, symbol: str) -> pd.DataFrame:
    """标准化为契约列；时间不可解析或收盘价为空的 bar 丢弃，不猜测填充。"""
    if frame is None or frame.empty:
        return empty_minute_frame()
    missing = [column for column in SINA_MINUTE_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"新浪分钟线缺列：{missing}")

    out = frame.rename(columns={"day": "datetime"}).copy()
    out["symbol"] = symbol
    out["datetime"] = pd.to_datetime(out["datetime"], errors="coerce")
    for column in _NUMERIC_COLUMNS:
        out[column] = numeric_series(out[column]).astype("float64")

    out = out.loc[:, MINUTE_COLUMNS]
    out = out[out["datetime"].notna() & out["close"].notna()]
    return (
        out.sort_values("datetime")
        .drop_duplicates(subset="datetime", keep="last")
        .reset_index(drop=True)
    )
