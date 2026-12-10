"""修复日线派生字段（pct_change / amplitude / change）被增量同步置 0 的历史数据。

增量同步只抓单个缺失日时，适配器的 close.shift(1) 没有前收，首行派生字段被写成 0，
store_daily 按 date 后写覆盖，污染正式分区。本脚本用本地已有收盘价重算指定日期范围的
派生字段，不联网、不改动 OHLCV 与其它列。

用法：
  .venv/bin/python -m scripts.repair_daily_derived --start 2026-11-23 --end 2026-11-27
  .venv/bin/python -m scripts.repair_daily_derived --start 2026-11-23 --end 2026-11-27 --dry-run
"""

from __future__ import annotations

import argparse
import os
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from quant.core.config import get_settings
from quant.core.logger import logger, setup_logger


def repair_file(path: Path, start: date, end: date, dry_run: bool) -> int:
    df = pd.read_parquet(path)
    if df.empty or "date" not in df.columns:
        return 0
    dates = pd.to_datetime(df["date"], errors="coerce").dt.date
    in_range = dates.ge(start) & dates.le(end)
    if not in_range.any():
        return 0

    close = pd.to_numeric(df["close"], errors="coerce")
    prev = close.shift(1)
    volume = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    valid = in_range & prev.notna() & prev.gt(0) & volume.gt(0)
    if not valid.any():
        return 0

    pct = ((close - prev) / prev * 100).round(2)
    amplitude = ((high - low) / prev * 100).round(2)
    change = (close - prev).round(2)
    old_pct = pd.to_numeric(df.loc[valid, "pct_change"], errors="coerce").fillna(-9999)
    new_pct = pct.loc[valid].fillna(-9999)
    changed = int((~np.isclose(old_pct, new_pct)).sum())
    if not changed:
        return 0

    if not dry_run:
        df.loc[valid, "pct_change"] = pct.loc[valid].to_numpy()
        df.loc[valid, "amplitude"] = amplitude.loc[valid].to_numpy()
        df.loc[valid, "change"] = change.loc[valid].to_numpy()
        tmp = path.with_name(path.name + ".tmp")
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    setup_logger()

    data_dir = args.data_dir or Path(get_settings().data_dir)
    root = data_dir / "daily"
    total = 0
    files = 0
    for year in range(args.start.year, args.end.year + 1):
        for path in sorted((root / f"year={year}").glob("symbol=*.parquet")):
            changed = repair_file(path, args.start, args.end, args.dry_run)
            if changed:
                files += 1
                total += changed
    logger.info(
        "派生字段修复{}：{} ~ {}，{} 个文件 / {} 行{}",
        "预演" if args.dry_run else "完成",
        args.start,
        args.end,
        files,
        total,
        "（未写盘）" if args.dry_run else "",
    )


if __name__ == "__main__":
    main()
