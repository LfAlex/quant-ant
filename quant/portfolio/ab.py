"""组合优化器 A/B 对比（票 40）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

import pandas as pd

from quant.backtest.strategy_runner import (
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.portfolio.optimizer import METHODS
from quant.strategy.config import StrategyConfig
from quant.strategy.engine import ConfigurableStrategy


def optimizer_ab(
    config: StrategyConfig,
    factor_panels: Mapping[str, pd.DataFrame],
    meta: pd.DataFrame,
    bars: pd.DataFrame,
    benchmark: pd.Series | pd.DataFrame,
    settings: StrategyRunSettings,
    *,
    rebalance: str = "monthly",
    optimizers: Sequence[str] = METHODS,
) -> dict[str, Any]:
    """同一输入下依次回测三种优化器，输出收益/波动/回撤/换手/成本对比。"""
    rows: list[dict[str, Any]] = []
    for optimizer in optimizers:
        variant = config.model_copy(deep=True)
        variant.portfolio = config.portfolio.model_copy(update={"optimizer": optimizer})
        strategy = ConfigurableStrategy(variant, factor_panels, meta)
        result = run_strategy_backtest(strategy, bars, benchmark, settings, rebalance=rebalance)
        metrics = result.metrics.to_dict()
        cost = sum(float(trade.get("fee") or 0.0) for trade in result.trades)
        rows.append(
            {
                "optimizer": optimizer,
                "total_return": metrics["total_return"],
                "annualized_return": metrics["annualized_return"],
                "volatility": metrics["volatility"],
                "max_drawdown": metrics["max_drawdown"],
                "sharpe_ratio": metrics["sharpe_ratio"],
                "turnover": metrics["turnover"],
                "total_cost": cost,
                "cost_ratio": cost / settings.initial_cash,
                "n_trades": len(result.trades),
                "n_signals": result.n_signals,
                "n_rebalances": result.n_rebalances,
            }
        )

    baseline = rows[0] if rows else None
    for row in rows:
        if baseline is None or row is baseline:
            row["delta_total_return"] = 0.0
            row["delta_turnover"] = 0.0
            row["delta_cost"] = 0.0
            continue
        row["delta_total_return"] = row["total_return"] - baseline["total_return"]
        row["delta_turnover"] = row["turnover"] - baseline["turnover"]
        row["delta_cost"] = row["total_cost"] - baseline["total_cost"]

    return {
        "strategy": config.name,
        "config_hash": config.config_hash,
        "period": {"start": settings.start.isoformat(), "end": settings.end.isoformat()},
        "rebalance": rebalance,
        "baseline": baseline["optimizer"] if baseline else None,
        "rows": rows,
        "note": "A/B 仅用于人工确认，不会自动切换策略配置的 optimizer",
    }


def format_ab_table(report: Mapping[str, Any]) -> str:
    header = (
        f"{'优化器':<14}{'总收益':>10}{'年化':>10}{'波动':>10}"
        f"{'回撤':>10}{'换手':>10}{'成本(万)':>12}"
    )
    lines = [header, "-" * len(header)]
    for row in report.get("rows") or []:
        lines.append(
            f"{row['optimizer']:<14}"
            f"{row['total_return']:>9.2%}"
            f"{row['annualized_return']:>10.2%}"
            f"{row['volatility']:>10.2%}"
            f"{row['max_drawdown']:>10.2%}"
            f"{row['turnover']:>10.3f}"
            f"{row['total_cost'] / 1e4:>12.2f}"
        )
    return "\n".join(lines)


def period_label(start: date, end: date) -> str:
    return f"{start.isoformat()} ~ {end.isoformat()}"
