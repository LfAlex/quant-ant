"""落库：stock 表 upsert 与原始日线 Parquet 年分区读写。

日线布局：data/daily/year=YYYY/symbol=xxxxxx.XX.parquet（只存不复权价，ADR-0002）。
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.bazi import compute_bazi

DAILY_COLUMNS = [
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",  # 单位：手
    "amount",
    "turnover_rate",  # 口径：小数（0.0096 = 0.96%）；circ_mv = amount/turnover_rate 依赖它
    "amplitude",
    "pct_change",
    "change",
    "tradestatus",  # 1=正常交易, 0=停牌
    "isST",  # 1=ST, 0=非ST
]


def store_stock_list(conn: Connection, stocks: pd.DataFrame) -> int:
    records = list(
        zip(
            stocks["symbol"],
            stocks["name"],
            stocks["exchange"],
            stocks["board"],
            stocks["list_date"],
            strict=True,
        )
    )
    symbols = [record[0] for record in records]
    existing: dict[str, tuple[date | None, bool]] = {}
    if symbols:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT symbol, list_date, (bazi IS NOT NULL) FROM stock WHERE symbol = ANY(%s)",
                (symbols,),
            )
            existing = {str(row[0]): (row[1], bool(row[2])) for row in cur.fetchall()}
    rows = []
    for symbol, name, exchange, board, list_date in records:
        # 八字只在首次入库或上市日变更时计算，日终同步不重复换算全市场。
        bazi: dict[str, object] | None = None
        prev = existing.get(str(symbol))
        if list_date is not None and (prev is None or prev[0] != list_date or not prev[1]):
            try:
                bazi = compute_bazi(list_date)
            except Exception as exc:  # noqa: BLE001 - 单只失败不阻断列表入库
                logger.warning("八字计算失败 {}（上市 {}）：{}", symbol, list_date, exc)
        rows.append(
            (
                symbol,
                name,
                exchange,
                board,
                list_date,
                bazi["lunar_date"] if bazi else None,
                json.dumps(bazi, ensure_ascii=False) if bazi else None,
            )
        )
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO stock
              (symbol, name, exchange, board, list_date, list_lunar, bazi)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (symbol) DO UPDATE SET
              name = EXCLUDED.name, exchange = EXCLUDED.exchange,
              board = EXCLUDED.board, list_date = EXCLUDED.list_date,
              list_lunar = COALESCE(EXCLUDED.list_lunar, stock.list_lunar),
              bazi = COALESCE(EXCLUDED.bazi, stock.bazi)
            """,
            rows,
        )
    return len(rows)


def _daily_path(data_dir: Path, year: int, symbol: str) -> Path:
    return data_dir / "daily" / f"year={year}" / f"symbol={symbol}.parquet"


def read_daily(data_dir: Path, symbol: str) -> pd.DataFrame | None:
    root = data_dir / "daily"
    if not root.exists():
        return None
    frames = []
    for year_dir in sorted(root.glob("year=*")):
        path = year_dir / f"symbol={symbol}.parquet"
        if path.exists():
            frames.append(pd.read_parquet(path))
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True).sort_values("date").reset_index(drop=True)


def read_daily_range(
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame | None:
    """只读取与窗口相交的年分区，并返回窗口内的日线。"""
    if start > end:
        raise ValueError("start 不能晚于 end")
    frames = []
    for year in range(start.year, end.year + 1):
        path = _daily_path(data_dir, year, symbol)
        if path.exists():
            frames.append(pd.read_parquet(path))
    if not frames:
        return None
    daily = pd.concat(frames, ignore_index=True)
    days = pd.to_datetime(daily["date"], errors="coerce").dt.date
    return daily.loc[(days >= start) & (days <= end)].sort_values("date").reset_index(drop=True)


def last_close_before(
    data_dir: Path | str,
    symbol: str,
    day: date,
    cache: dict[str, pd.DataFrame | None] | None = None,
) -> float | None:
    """`day` 之前最后一个有效收盘价（除权除息影响分级的分母）。

    返回 None 表示「不知道」：没有日线、没有更早的 bar、或价格非正。调用方不得把 None 当 0——
    影响算不出来不等于影响小。`cache` 传入同一个 dict 可让批量调用只读一次年分区。
    """
    if cache is None or symbol not in cache:
        try:
            bars = read_daily(Path(data_dir), symbol)
        except Exception as exc:  # noqa: BLE001 - 读不到价就是判不出影响，不能因此放行
            logger.warning("日线 {} 读取失败：{}", symbol, exc)
            bars = None
        if cache is not None:
            cache[symbol] = bars
    else:
        bars = cache[symbol]
    if bars is None or bars.empty or not {"date", "close"} <= set(bars.columns):
        return None
    earlier = bars[pd.to_datetime(bars["date"], errors="coerce").dt.date < day]
    if earlier.empty:
        return None
    value = numeric_series(earlier["close"]).iloc[-1]
    return None if pd.isna(value) or value <= 0 else float(value)


def store_daily(data_dir: Path, symbol: str, df: pd.DataFrame) -> int:
    """按年分区写入；与既有文件按 date 去重（后写覆盖先写，吸收数据修订）。"""
    if df.empty:
        return 0
    years = df["date"].map(lambda d: d.year)
    total = 0
    for year, part in df.groupby(years, sort=True):
        path = _daily_path(data_dir, int(year), symbol)  # type: ignore[arg-type]
        path.parent.mkdir(parents=True, exist_ok=True)
        merged = part
        if path.exists():
            old = pd.read_parquet(path)
            merged = pd.concat([old, part], ignore_index=True)
        merged = (
            merged.drop_duplicates(subset="date", keep="last")
            .sort_values("date")
            .reset_index(drop=True)
        )
        # 先写临时名再原子替换：批量修复中途被打断时，既有分区不会留下半截文件。
        # 临时名以 .tmp 结尾，不匹配分区通配 symbol=*.parquet。
        tmp = path.with_name(path.name + ".tmp")
        merged.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        total += len(merged)
    return total
