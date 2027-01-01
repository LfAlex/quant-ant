"""作者观点/持仓后续收益（PIT）：只用首次信号日之后的日线，绝不回看未来。

收益口径为「首次信号后的第一个交易日收盘买入，持有 N 个交易日卖出」，
`None` 表示当日之后尚无足够交易日，不当作亏损也不当作盈利。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.data.social.store import load_author_stocks

DEFAULT_HORIZONS = (5, 20)


def load_close_after(data_dir: Path, symbol: str, since: date) -> pd.Series:
    """读取某只股票 `since` 之后的收盘价序列；无数据返回空序列。"""
    files = sorted((data_dir / "daily").glob(f"year=*/symbol={symbol}.parquet"))
    if not files:
        return pd.Series(dtype="float64")
    try:
        frame = pd.concat(
            [pd.read_parquet(path, columns=["date", "close"]) for path in files],
            ignore_index=True,
        )
    except Exception:  # noqa: BLE001 - 单只股票读取失败按无数据分析
        return pd.Series(dtype="float64")
    dates = pd.to_datetime(frame["date"], errors="coerce")
    mask = dates >= pd.Timestamp(since)
    series = pd.Series(
        frame.loc[mask, "close"].to_numpy(dtype="float64"),
        index=pd.DatetimeIndex(dates[mask]),
        name=symbol,
    )
    return series.sort_index()


def returns_for(series: pd.Series, horizons: tuple[int, ...]) -> dict[int, float | None]:
    """从序列首个交易日起算，返回各持有期的收益率。"""
    if series.empty:
        return {h: None for h in horizons}
    entry = float(series.iloc[0])
    if not entry > 0:
        return {h: None for h in horizons}
    closes = series.to_numpy(dtype="float64")
    return {h: (float(closes[h]) / entry - 1.0) if len(closes) > h else None for h in horizons}


def author_stock_performance(
    conn: Connection,
    data_dir: Path,
    *,
    platform: str,
    author_id: str,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    limit: int = 100,
) -> dict[str, Any]:
    """作者关注/持仓个股 + 后续收益与胜率。"""
    rows = load_author_stocks(conn, platform=platform, author_id=author_id, limit=limit)
    items: list[dict[str, Any]] = []
    summary: dict[str, dict[str, Any]] = {}

    for row in rows:
        since = row["first_seen"]
        if hasattr(since, "date"):
            since = since.date()
        series = load_close_after(data_dir, str(row["symbol"]), since)
        rets = returns_for(series, horizons)
        item = {**row, "returns": {str(h): v for h, v in rets.items()}}
        items.append(item)

    for signal in ("holding", "focus"):
        subset = [item for item in items if item["signal"] == signal]
        stats: dict[str, Any] = {"stocks": len(subset)}
        for horizon in horizons:
            evaluated = [item["returns"][str(horizon)] for item in subset]
            evaluated = [value for value in evaluated if value is not None]
            stats[f"win_rate_{horizon}"] = (
                round(sum(1 for value in evaluated if value > 0) / len(evaluated), 4)
                if evaluated
                else None
            )
            stats[f"evaluated_{horizon}"] = len(evaluated)
            stats[f"avg_return_{horizon}"] = (
                round(sum(evaluated) / len(evaluated), 4) if evaluated else None
            )
        summary[signal] = stats

    return {
        "platform": platform,
        "author_id": author_id,
        "horizons": list(horizons),
        "items": items,
        "summary": summary,
    }


__all__ = ["DEFAULT_HORIZONS", "author_stock_performance", "load_close_after", "returns_for"]
