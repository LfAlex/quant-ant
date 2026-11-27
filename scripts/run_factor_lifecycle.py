"""因子生命周期月度任务（票 37）。

用法：
  # 计算月度 RankIC/IR 并执行判定（默认落库，--dry-run 只出报告）
  .venv/bin/python -m scripts.run_factor_lifecycle run --as-of 2026-10-30
  .venv/bin/python -m scripts.run_factor_lifecycle run --as-of 2026-10-30 --dry-run

  # 失效因子演练：3 个月 → review×0.5，6 个月 → retired
  .venv/bin/python -m scripts.run_factor_lifecycle drill

  # 人工 pin / unpin（必须写理由）
  .venv/bin/python -m scripts.run_factor_lifecycle pin --factor momentum_20 --reason "熊市保护"
  .venv/bin/python -m scripts.run_factor_lifecycle unpin --factor momentum_20 --reason "恢复自动"
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.factor.lifecycle import (
    LifecycleDecision,
    LifecycleRules,
    MonthlyMetric,
    adjust_strategy_weights,
    evaluate_lifecycle,
    forward_returns_from_close,
    load_factor_statuses,
    monthly_ic_metrics,
    pin_factor,
    run_lifecycle,
)
from quant.factor.storage import load_factor_values
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.strategy.config import FactorWeight, StrategyConfig


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="因子生命周期与自动降权")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="按月计算 IC/IR 并执行判定")
    run.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    run.add_argument("--data-dir", default="data")
    run.add_argument("--months", type=int, default=12)
    run.add_argument("--factors", nargs="+", default=None)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--report", default="data/reports/ticket37/lifecycle.json")

    drill = sub.add_parser("drill", help="失效因子演练（3 月 review / 6 月 retired）")
    drill.add_argument("--report", default="data/reports/ticket37/drill.json")

    for name in ("pin", "unpin"):
        pin = sub.add_parser(name, help=f"人工 {name} 因子")
        pin.add_argument("--factor", required=True)
        pin.add_argument("--reason", required=True)
        pin.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    setup_logger()
    if args.command == "drill":
        report = run_drill()
        _write_report(Path(args.report), report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command in ("pin", "unpin"):
        with get_conn() as conn:
            result = pin_factor(
                conn,
                args.factor,
                args.reason,
                as_of=args.as_of,
                pinned=args.command == "pin",
            )
        logger.info("人工操作完成：{}", result)
        return 0
    return _run_monthly(args)


def _run_monthly(args: argparse.Namespace) -> int:
    if args.months < 3:
        raise SystemExit("--months 至少为 3")
    as_of: date = args.as_of
    start = as_of - timedelta(days=args.months * 31 + 15)
    price_end = as_of + timedelta(days=15)

    with get_conn() as conn:
        backend = DefaultBackend(conn, Path(args.data_dir), PipelineSettings())
        symbols = backend._backtest_symbols(start, as_of)  # noqa: SLF001
        if not symbols:
            raise SystemExit("股票池为空")
        long = backend._load_long_prices(symbols, start, price_end)  # noqa: SLF001
        if long.empty:
            raise SystemExit("行情为空")
        close = long.pivot_table(
            index="date", columns="symbol", values="close", aggfunc="last"
        ).sort_index()
        forward = forward_returns_from_close(close)

        statuses = load_factor_statuses(conn)
        names = sorted(statuses)
        if args.factors:
            unknown = set(args.factors) - set(names)
            if unknown:
                raise SystemExit(f"未知因子：{sorted(unknown)}")
            names = [name for name in names if name in set(args.factors)]

        series: dict[str, list[MonthlyMetric]] = {}
        skipped: dict[str, str] = {}
        for name in names:
            panel = load_factor_values(Path(args.data_dir), name, start=start, end=as_of)
            if panel.empty:
                skipped[name] = "无因子值落盘"
                continue
            panel.index = pd.to_datetime(panel.index)
            metrics = _cut_months(monthly_ic_metrics(panel, forward), as_of)
            if not any(metric.rank_ic is not None for metric in metrics):
                skipped[name] = "窗口内无有效 IC"
                continue
            series[name] = metrics

        result = run_lifecycle(conn, as_of=as_of, series=series, dry_run=args.dry_run)
        result["factors_evaluated"] = len(series)
        result["skipped_no_values"] = skipped
        result["data_window"] = {"start": start.isoformat(), "end": as_of.isoformat()}

    _write_report(Path(args.report), result)
    _log_decisions(result)
    return 0 if not result["failures"] else 1


def run_drill(rules: LifecycleRules | None = None) -> dict[str, object]:
    """确定性演练：先健康 2 月，再连续不达标 6 月。"""
    cfg = rules or LifecycleRules()
    months = [
        ("2026-01", 0.08, 1.2),
        ("2026-02", 0.06, 0.9),
        ("2026-03", 0.01, 0.4),
        ("2026-04", 0.0, 0.3),
        ("2026-05", -0.01, 0.2),
        ("2026-06", 0.005, 0.45),
        ("2026-07", 0.0, 0.1),
        ("2026-08", -0.02, -0.2),
    ]
    metrics = [MonthlyMetric(*row) for row in months]
    config = StrategyConfig(
        name="自动降权演练",
        factors=[
            FactorWeight(name="rsi_14", weight=0.5),
            FactorWeight(name="momentum_20", weight=0.5),
        ],
    )

    sequence: list[dict[str, object]] = []
    status = "active"
    current = config
    for cut in (5, 8):
        decision = evaluate_lifecycle(
            "rsi_14",
            metrics[:cut],
            current_status=status,
            rules=cfg,
        )
        updated = None
        adjustments: list[dict[str, object]] = []
        if decision.transitioned:
            assert current is not None
            updated, adjustments = adjust_strategy_weights(
                current, {decision.factor_name: decision}, rules=cfg
            )
            status = decision.to_status
            if updated is not None:
                current = updated
            elif status == "retired":
                current = None
        sequence.append(
            {
                "as_of": f"{metrics[cut - 1].month}-28",
                "decision": _decision_brief(decision),
                "status_after": status,
                "adjustments": adjustments,
                "factors_after": (
                    [factor.model_dump(mode="json") for factor in current.factors]
                    if current is not None
                    else []
                ),
            }
        )

    return {
        "rules": {
            "review_months": cfg.review_months,
            "retire_months": cfg.retire_months,
            "rank_ic_floor": cfg.rank_ic_floor,
            "ir_floor": cfg.ir_floor,
            "weight_penalty": cfg.weight_penalty,
        },
        "metrics": [metric.to_dict() for metric in metrics],
        "sequence": sequence,
    }


def _cut_months(metrics: Sequence[MonthlyMetric], as_of: date) -> list[MonthlyMetric]:
    limit = as_of.strftime("%Y-%m")
    return [metric for metric in metrics if metric.month <= limit]


def _decision_brief(decision: LifecycleDecision) -> dict[str, object]:
    return {
        "factor_name": decision.factor_name,
        "action": decision.action,
        "from_status": decision.from_status,
        "to_status": decision.to_status,
        "consecutive_fail_months": decision.consecutive_fail_months,
        "reason": decision.reason,
    }


def _log_decisions(result: dict[str, object]) -> None:
    for item in result.get("decisions", []):  # type: ignore[union-attr]
        logger.info(
            "{}：{}（连续 {} 月不达标）",
            item["factor_name"],
            item["action"],
            item["consecutive_fail_months"],
        )
    for item in result.get("strategy_changes", []):  # type: ignore[union-attr]
        logger.info("权重调整：{} {}", item["strategy_name"], item.get("adjustments"))


def _write_report(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    logger.info("报告：{}", path)


if __name__ == "__main__":
    sys.exit(main())
