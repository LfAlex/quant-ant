"""Paired factor-version backtests for rollout previews."""

import hashlib
import json
from datetime import date
from math import isfinite
from typing import Any

import pandas as pd
from psycopg import Connection

from quant.backtest.market_rules import load_rule_book
from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.core.config import get_settings
from quant.factor.values import read_panel
from quant.pipeline.backend import DefaultBackend
from quant.research_ai.evidence import compare
from quant.strategy.config import StrategyConfig
from quant.strategy.engine import ConfigurableStrategy


def manifest_stamp(
    conn: Connection, versions: dict, factor: str, target: int, start: date, end: date
) -> str:
    selected = {(name, version) for name, version in versions.items() if version > 1}
    selected.add((factor, target))
    digest = hashlib.sha256()
    for name, version in sorted(selected):
        records = conn.execute(
            """SELECT trade_date,uri,output_hash,status FROM factor_value_manifest
               WHERE factor_name=%s AND version=%s AND trade_date BETWEEN %s AND %s
               ORDER BY trade_date FOR SHARE""",
            (name, version, start, end),
        ).fetchall()
        digest.update(json.dumps([name, version, records], default=str).encode())
    return digest.hexdigest()


def verdict(base: dict, test: dict, correlations: dict[str, float]) -> str | None:
    for metrics in (base, test):
        if metrics.get("degraded") or not metrics.get("n_trades"):
            return "ROLLOUT_DEGRADED"
        if not all(
            isinstance(metrics.get(k), (int, float)) and isfinite(metrics[k])
            for k in ("fees", "total_return", "max_drawdown", "sharpe_ratio")
        ):
            return "ROLLOUT_INCOMPLETE"
    if any(not isfinite(v) or abs(v) > 0.9 for v in correlations.values()):
        return "DUPLICATE_FACTOR"
    if test["fees"] > base["fees"]:
        return "ROLLOUT_COST_INCREASED"
    if abs(test["max_drawdown"]) > abs(base["max_drawdown"]):
        return "ROLLOUT_RISK_INCREASED"
    return None if compare(test, base)["improved"] else "ROLLOUT_NO_IMPROVEMENT"


def review(conn: Connection, config: dict, versions: dict, factor: str, target: int) -> dict:
    root = get_settings().data_dir
    strategy = StrategyConfig.from_dict(
        config,
        known_factors=set(versions)
        | {item["name"] for item in config["factors"]}
        | set(config.get("filters", {}).get("factor_min", {}))
        | set(config.get("filters", {}).get("factor_max", {})),
    )
    settings = StrategyRunSettings.from_config(strategy)
    start, end = settings.start, settings.end
    backend = DefaultBackend(conn, root)
    panels, meta, bars, benchmark = backend.backtest_inputs(
        strategy, start, end, factor_versions=versions
    )

    def panel(name: str, version: int) -> pd.DataFrame:
        values = read_panel(
            conn, factor_name=name, version=version, date_from=start, date_to=end, data_dir=root
        )
        if values.empty:
            raise ValueError(f"{name} v{version} 缺少因子值")
        return values

    proposed = panel(factor, target)
    if proposed.nunique(axis=1).max() < 2:
        return {"reason": "ROLLOUT_DEGRADED"}
    ranks = proposed.rank(axis=1)
    correlations = {}
    for name, values in panels.items():
        if name == factor:
            continue
        other = values.copy(deep=False)
        other.index = pd.to_datetime(other.index)
        series = ranks.corrwith(other.reindex_like(ranks).rank(axis=1), axis=1).dropna()
        if series.empty:
            return {"reason": "ROLLOUT_INCOMPLETE"}
        correlations[name] = float(series.mean())
    rules = load_rule_book(conn)

    def run(inputs: dict[str, pd.DataFrame]) -> dict[str, Any]:
        result = run_strategy_backtest(
            ConfigurableStrategy(strategy, inputs, meta),
            bars,
            benchmark,
            settings,
            rebalance="daily",
            rule_book=rules,
        )
        metrics = result.metrics_dict()
        return {
            **{
                k: metrics.get(k)
                for k in ("total_return", "max_drawdown", "sharpe_ratio", "n_trades")
            },
            "degraded": bool(result.degraded or result.data_missing_flags),
            "fees": round(sum(float(t["fee"]) for t in result.trades), 2),
        }

    base = run(panels)
    candidate = run({**panels, factor: proposed})
    return {
        "baseline": base,
        "candidate": candidate,
        "correlations": correlations,
        "reason": verdict(base, candidate, correlations),
    }
