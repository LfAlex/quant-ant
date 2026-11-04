"""真实数据锚点回测（票 19 的门，票 51 验收 5 用它复验厚度，票 55 用它做权重口径对照）。

沪深300 成分按月度快照再平衡、零费用，净值日收益与 000300 指数日收益
相关性 >0.95 才算通过；未通过时报告携带分项诊断（数据/复权/撮合）。

`--weighting equal` 等权组合（票 19 原口径）；`--weighting snapshot` 用成分权重
——快照自带的 `weight` 优先，全空时退回「当日流通市值占比」（`amount / turnover_rate`，
与复权口径无关）代理，代理由 `quant/data/index_weights.py` 派生并附覆盖率体检；两源换手率
量纲混用（票 56）时拒绝出加权成绩。同区间两种各跑一次即得票 55 的同口径对照组。

用法：
  .venv/bin/python -m scripts.run_anchor_backtest --start 2025-02-03 --end 2026-10-30
  .venv/bin/python -m scripts.run_anchor_backtest --start 2025-02-03 --end 2026-10-30 \
      --weighting snapshot
  .venv/bin/python -m scripts.run_anchor_backtest --threshold 0.95 --output data/reports

退出码：0 = 相关性达标；1 = 跑通但未达标；2 = 数据不足（拒绝出成绩）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from quant.backtest.anchor import run_anchor
from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.index_members import CSI300, load_index_daily, load_members
from quant.data.index_weights import derive_float_cap_weights, mixed_unit_snapshots
from quant.pipeline.backend import DefaultBackend, to_qfq_bars


def _benchmark_series(root: Path, code: str, start: date, end: date) -> pd.Series:
    frame = load_index_daily(root, code)
    if frame is None or frame.empty:
        raise RuntimeError(f"基准指数 {code} 日线缺失，先运行 scripts/ingest_index_daily.py")
    window = frame[(frame["trade_date"] >= start) & (frame["trade_date"] <= end)]
    if window.empty:
        raise RuntimeError(f"基准指数 {code} 在 {start}~{end} 无数据")
    return pd.Series(
        pd.to_numeric(window["close"], errors="coerce").to_numpy(),
        index=pd.to_datetime(window["trade_date"]),
        name="benchmark",
        dtype=float,
    ).sort_index()


def _report_weight_audit(audit: pd.DataFrame, *, coverage_floor: float) -> None:
    """市值代理权重的体检：成分覆盖率（票 55 判据修订建议 3 的对照有效性检查）。"""
    if audit.empty:
        return
    low = audit[audit["coverage"] < coverage_floor]
    logger.info(
        "市值代理权重体检：{} 个快照，覆盖率 min {:.1%} / median {:.1%}，低于 {:.0%} 的 {} 个",
        len(audit),
        float(audit["coverage"].min()),
        float(audit["coverage"].median()),
        coverage_floor,
        len(low),
    )
    for _, row in low.iterrows():
        logger.warning(
            "  {} 覆盖率 {:.1%}（{}/{} 只有市值代理）",
            row["snap_date"],
            float(row["coverage"]),
            int(row["n_covered"]),
            int(row["n_members"]),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--output", default="data/reports")
    parser.add_argument("--benchmark", default=CSI300)
    parser.add_argument("--threshold", type=float, default=0.95)
    parser.add_argument("--weighting", choices=("equal", "snapshot"), default="equal")
    parser.add_argument("--min-weight-coverage", type=float, default=0.90)
    parser.add_argument("--json", action="store_true", help="打印完整报告")
    args = parser.parse_args(argv)

    setup_logger()
    root = Path(args.data_dir or get_settings().data_dir)

    with get_conn() as conn:
        backend = DefaultBackend(conn, root)
        symbols = backend._backtest_symbols(args.start, args.end)
        long = backend._load_long_prices(symbols, args.start, args.end)
    if long.empty:
        logger.error("{}~{} 读不到任何日线，拒绝出成绩", args.start, args.end)
        return 2
    bars = to_qfq_bars(long)

    members = load_members(root, args.benchmark)
    if members.empty:
        logger.error("指数成分快照为空，先运行 scripts/ingest_index_members.py")
        return 2
    try:
        benchmark = _benchmark_series(root, args.benchmark, args.start, args.end)
    except RuntimeError as exc:
        logger.error("{}", exc)
        return 2

    weights = None
    if args.weighting == "snapshot":
        if members["weight"].notna().any():
            logger.info("权重来源：成分快照自带 weight")
        else:
            try:
                weights, audit = derive_float_cap_weights(long, members)
            except ValueError as exc:  # 多年份 Parquet 的列漂移在边界处显式失败
                logger.error("流通市值权重无法构建：{}", exc)
                return 2
            n_mixed = mixed_unit_snapshots(audit)
            if n_mixed:
                logger.error(
                    "换手率跨源量纲不一致的快照 {} 个（票 56），市值代理不可比，拒绝出加权成绩",
                    n_mixed,
                )
                return 2
            _report_weight_audit(audit, coverage_floor=args.min_weight_coverage)
            if weights.empty:
                logger.error("快照 weight 全空且流通市值权重无法构建，拒绝出加权成绩")
                return 2
            logger.info(
                "权重来源：流通市值占比（amount/turnover_rate），覆盖 {} 个快照日",
                int(weights["snap_date"].nunique()),
            )

    try:
        result = run_anchor(
            bars,
            members,
            benchmark,
            start=args.start,
            end=args.end,
            benchmark_code=args.benchmark,
            correlation_threshold=args.threshold,
            weighting=args.weighting,
            weights=weights,
            min_weight_coverage=args.min_weight_coverage,
        )
    except ValueError as exc:
        logger.error("锚点回测无法执行：{}", exc)
        return 2

    payload = result.to_dict()
    payload["code_version"] = code_version()
    payload["symbols_with_bars"] = int(long["symbol"].nunique())
    payload["benchmark_days"] = int(len(benchmark))
    payload["weighting"] = args.weighting
    payload["n_unweighted_total"] = int(sum(record.n_unweighted for record in result.rebalances))

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = "" if args.weighting == "equal" else f"_{args.weighting}"
    path = out_dir / f"anchor_real_{args.end.isoformat()}{suffix}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info("{}", result.diagnostics.summary())
    logger.info(
        "调仓 {} 次 / 成交 {} 笔（阻塞 {}）/ 覆盖 {} 只 / 基准 {} 个交易日",
        len(result.rebalances),
        sum(record.n_traded for record in result.rebalances),
        sum(record.n_blocked for record in result.rebalances),
        payload["symbols_with_bars"],
        payload["benchmark_days"],
    )
    logger.info("报告：{}", path)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
