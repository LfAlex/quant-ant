"""实测「单只成分股日收益 vs 基准指数日收益」相关性分布（票 55 验收 4）。

锚点诊断曾把「成分与基准日收益中位相关性」读到的 0.40 报成复权口径嫌疑并打满 1.00。本脚本量出这个
统计量在**当前真实数据**上的分布（中位数与分位），用来判断它到底有没有判别力：
若正确数据本身的中位数就低于任何合理阈值，该启发式只会把风格差异误报成数据错误。

用法：
  .venv/bin/python -m scripts.measure_symbol_index_corr \\
      --start 2025-02-03 --end 2026-10-30 \\
      --json data/reports/ticket55/symbol_index_corr_2026-10-30.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.index_members import CSI300, load_index_daily, load_members
from quant.pipeline.backend import DefaultBackend, to_qfq_bars

MIN_COMMON_DAYS = 20  # 与锚点诊断的取样口径一致，否则分布不可比
DEFAULT_QUANTILES = (0.01, 0.05, 0.25, 0.50, 0.75, 0.95, 0.99)
CANDIDATE_THRESHOLDS = (0.30, 0.40, 0.50, 0.60, 0.70, 0.80)


def _benchmark_returns(root: Path, code: str, start: date, end: date) -> pd.Series:
    frame = load_index_daily(root, code)
    if frame is None or frame.empty:
        raise RuntimeError(f"基准指数 {code} 日线缺失，先运行 scripts/ingest_index_daily.py")
    window = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
    if window.empty:
        raise RuntimeError(f"基准指数 {code} 在 {start}~{end} 无数据")
    series = pd.Series(
        pd.to_numeric(window["close"], errors="coerce").to_numpy(),
        index=pd.to_datetime(window["trade_date"]),
        dtype="float64",
    ).sort_index()
    return series.pct_change(fill_method=None).dropna()


def measure(
    root: Path,
    *,
    benchmark_code: str,
    start: date,
    end: date,
    min_days: int = MIN_COMMON_DAYS,
) -> dict[str, Any]:
    """逐只成分股算与基准的日收益相关性，返回分布与阈值命中率。"""
    members = load_members(root, benchmark_code)
    if members.empty:
        raise RuntimeError(f"{benchmark_code} 成分快照为空，先运行 scripts/ingest_index_members.py")
    universe = sorted({str(s) for s in members["symbol"].unique()})
    bench_ret = _benchmark_returns(root, benchmark_code, start, end)

    with get_conn() as conn:
        backend = DefaultBackend(conn, root)
        long = backend._load_long_prices(universe, start, end)  # noqa: SLF001
    if long.empty:
        raise RuntimeError(f"{start}~{end} 读不到成分股日线")
    bars = to_qfq_bars(long)
    closes = bars.pivot_table(index="date", columns="symbol", values="close", aggfunc="last")
    closes.index = pd.to_datetime(closes.index)
    returns = closes.sort_index().pct_change(fill_method=None)

    rows: list[dict[str, Any]] = []
    for symbol in returns.columns:
        series = returns[symbol].dropna()
        if len(series) < min_days:
            continue
        common = series.index.intersection(bench_ret.index)
        if len(common) < min_days:
            continue
        value = series.loc[common].corr(bench_ret.loc[common])
        if pd.isna(value):
            continue
        rows.append(
            {
                "symbol": str(symbol),
                "corr": float(value),
                "n_days": int(len(common)),
                "vol_pct": float(series.loc[common].std() * np.sqrt(252) * 100),
            }
        )
    if not rows:
        raise RuntimeError("没有任何成分股凑够可比交易日，分布不可测")

    corr = np.array([row["corr"] for row in rows], dtype="float64")
    quantiles = {
        f"p{int(q * 100):02d}": round(float(np.quantile(corr, q)), 4) for q in DEFAULT_QUANTILES
    }
    below = {
        f"share_below_{threshold:.2f}": round(float((corr < threshold).mean()), 4)
        for threshold in CANDIDATE_THRESHOLDS
    }
    order = sorted(rows, key=lambda row: row["corr"])
    return {
        "benchmark": benchmark_code,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "n_members_in_universe": len(universe),
        "n_measured": len(rows),
        "min_common_days": min_days,
        "median_corr": round(float(np.median(corr)), 4),
        "mean_corr": round(float(corr.mean()), 4),
        "quantiles": quantiles,
        "share_below": below,
        "lowest_10": [
            {"symbol": row["symbol"], "corr": round(row["corr"], 4)} for row in order[:10]
        ],
        "highest_10": [
            {"symbol": row["symbol"], "corr": round(row["corr"], 4)} for row in order[-10:]
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--benchmark", default=CSI300)
    parser.add_argument("--min-days", type=int, default=MIN_COMMON_DAYS)
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    setup_logger()
    root = Path(args.data_dir or get_settings().data_dir)
    result = measure(
        root,
        benchmark_code=args.benchmark,
        start=args.start,
        end=args.end,
        min_days=args.min_days,
    )
    result["code_version"] = code_version()
    logger.info(
        "实测 {} 只成分股：中位相关 {}，分位 {}",
        result["n_measured"],
        result["median_corr"],
        result["quantiles"],
    )
    logger.info("低于候选阈值的占比：{}", result["share_below"])
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        logger.info("明细已写入 {}", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
