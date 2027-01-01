"""Run paired factory exit experiments without modifying strategy presets."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.pipeline.backend import DefaultBackend
from quant.strategy.config import ExitRules, StrategyConfig
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.factory import get_factory_config
from quant.strategy.slippage import DEFAULT_SLIPPAGE_TIERS

STYLES = {
    "S19均线趋势低吸": "趋势",
    "S21回踩确认": "回踩",
    "S24年线突破": "突破",
    "S34箱体低吸": "箱体",
    "S26超跌反弹": "反转",
    "S33背离反转": "反转",
}


def variant(base: StrategyConfig, arm: str) -> StrategyConfig:
    config = base.model_copy(deep=True)
    if arm == "factory":
        return config
    if arm not in {"committee", "scale_out"} or config.exit_rules is None:
        raise ValueError(arm)
    rules = config.exit_rules.model_dump()
    rules.update(
        exit_stack=["ma_break", "box_break", "climax_exit", "trailing"],
        climax_exit=True,
        trailing_take_profit="ratchet",
        take_profit_r=2.0 if arm == "scale_out" else None,
    )
    config.exit_rules = ExitRules.model_validate(rules)
    return config


def decision(rows: list[dict[str, Any]]) -> list[str]:
    pairs = {(row["name"], row["tier"], row["arm"]): row for row in rows}
    eligible = []
    for style in sorted(set(STYLES.values())):
        wins = []
        for name, group in STYLES.items():
            if group != style:
                continue
            for tier, _ in DEFAULT_SLIPPAGE_TIERS:
                base = pairs[name, tier, "factory"]
                test = pairs[name, tier, "committee"]
                wins.append(
                    all(row["valid"] and row["n_trades"] > 0 for row in (base, test))
                    and test["total_return"] > base["total_return"]
                    and abs(test["max_drawdown"]) < abs(base["max_drawdown"])
                )
        if all(wins):
            eligible.append(style)
    return eligible if len(eligible) >= 2 else []


def experiment(backend: DefaultBackend, start: date, end: date) -> list[dict[str, Any]]:
    rows = []
    for name, style in STYLES.items():
        base = get_factory_config(name)
        panels, meta, bars, benchmark = backend.backtest_inputs(base, start, end)
        for arm in ("factory", "committee", "scale_out"):
            config = variant(base, arm)
            for tier, slippage in DEFAULT_SLIPPAGE_TIERS:
                settings = StrategyRunSettings.from_config(
                    config,
                    start=start,
                    end=end,
                    slippage=slippage,
                    experimental_scale_out=arm == "scale_out",
                )
                result = run_strategy_backtest(
                    ConfigurableStrategy(config, panels, meta),
                    bars,
                    benchmark,
                    settings,
                    rebalance="daily",
                )
                metrics = result.metrics_dict()
                returns = result.daily_returns
                periods = pd.DatetimeIndex(returns.index).to_period("Q")
                windows = (1 + returns).groupby(periods).prod() - 1
                rows.append(
                    {
                        "name": name,
                        "style": style,
                        "arm": arm,
                        "tier": tier,
                        "config": config.model_dump(mode="json"),
                        "settings": result.to_dict()["settings"],
                        "config_hash": result.config_hash,
                        **metrics,
                        "cost_ratio": sum(float(trade.get("fee") or 0) for trade in result.trades)
                        / settings.initial_cash,
                        "exit_reasons": result.exit_reasons,
                        "quarters": {
                            str(period): float(value) for period, value in windows.items()
                        },
                        "valid": not result.degraded
                        and not result.data_missing_flags
                        and all(
                            metrics[key] is not None for key in ("total_return", "max_drawdown")
                        ),
                        "warnings": result.degraded_reasons + result.data_missing_flags,
                    }
                )
        print(name, len(rows), flush=True)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2024, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, default=Path("data/reports/exit_lab.sqlite"))
    args = parser.parse_args()
    if args.end <= args.start:
        parser.error("end must follow start")
    with get_conn() as conn:
        rows = experiment(DefaultBackend(conn, get_settings().data_dir), args.start, args.end)
    eligible = decision(rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.output)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, start, end, eligible, report)"
        )
        db.execute(
            "INSERT INTO runs(start,end,eligible,report) VALUES (?,?,?,?)",
            (
                args.start.isoformat(),
                args.end.isoformat(),
                json.dumps(eligible, ensure_ascii=False),
                json.dumps(rows, ensure_ascii=False, allow_nan=False),
            ),
        )
    print("符合切换条件的风格", eligible)


if __name__ == "__main__":
    main()
