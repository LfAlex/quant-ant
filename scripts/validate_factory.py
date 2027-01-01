"""Evaluate S-series strategy parameter stability and benchmark regimes."""

import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant.backtest.multiple_testing import pbo
from quant.backtest.validation import (
    ValidationData,
    ValidationSettings,
    _check_parameter_plateau,
    _run,
)
from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.jsonutil import jsonable
from quant.pipeline.backend import DefaultBackend
from quant.strategy.factory import FACTORY_CONFIGS, get_factory_config


def regimes(returns: pd.Series, benchmark: pd.Series) -> dict[str, Any]:
    trend = (1 + benchmark).rolling(60).apply(np.prod, raw=True) - 1
    trend = trend.shift(1).reindex(returns.index)
    groups = {"牛": trend > 0.1, "熊": trend < -0.1, "震荡": trend.between(-0.1, 0.1)}
    result = {}
    for label, mask in groups.items():
        sample = returns.where(mask).dropna()
        result[label] = {
            "days": len(sample),
            "return": float((1 + sample).prod() - 1) if len(sample) else None,
        }
    return result


def grade(probability: float | None, plateau: str, complete: bool) -> str:
    if not complete or probability is None:
        return "存疑"
    if probability >= 0.5:
        return "过拟合"
    return "可信" if probability < 0.2 and plateau == "pass" else "存疑"


def validate(backend: DefaultBackend, name: str, start: date, end: date) -> dict[str, Any]:
    config = get_factory_config(name)
    data = ValidationData(*backend.backtest_inputs(config, start, end))
    settings = ValidationSettings.from_config(config, start=start, end=end, rebalance="daily")
    base = _run(config, data, settings)
    plateau, runs = _check_parameter_plateau(config, data, settings, base)
    matrix = pd.concat([run.result.daily_returns for run in runs], axis=1).dropna()
    matrix = matrix.T.drop_duplicates().T
    probability = pbo(matrix, n_blocks=settings.cscv_blocks, seed=settings.seed)
    segments = regimes(base.daily_returns, base.benchmark_returns)
    complete = all(segment["days"] > 0 for segment in segments.values()) and all(
        not run.result.degraded and not run.result.data_missing_flags and run.result.trades
        for run in runs
    )
    return {
        "hash": config.config_hash,
        "pbo": asdict(probability),
        "plateau": plateau.to_dict(),
        "regimes": segments,
        "complete": complete,
        "grade": grade(probability.value, plateau.status, complete),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    names = [name for name in FACTORY_CONFIGS if name.startswith("S") and name[1:2].isdigit()]
    parser.add_argument("--name", choices=names)
    parser.add_argument("--skip-external", action="store_true", help="跳过缺少外部筹码数据的配置")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2024, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, default=Path("data/reports/validation.sqlite"))
    args = parser.parse_args()
    if args.end <= args.start:
        parser.error("end must follow start")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    failed = False
    with closing(sqlite3.connect(args.output)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, name, start, end, report)"
        )
        for name in [args.name] if args.name else names:
            if (
                args.skip_external
                and FACTORY_CONFIGS[name].get("degraded_reason") == "chip_data_missing"
            ):
                print(name, "跳过：缺少外部 CYQ90 数据", flush=True)
                continue
            try:
                with get_conn() as conn:
                    report = validate(
                        DefaultBackend(conn, get_settings().data_dir), name, args.start, args.end
                    )
            except (ValueError, FileNotFoundError) as exc:
                report = {"grade": "存疑", "error": str(exc)}
                failed = True
            with db:
                db.execute(
                    "INSERT INTO reports(name,start,end,report) VALUES(?,?,?,?)",
                    (
                        name,
                        args.start.isoformat(),
                        args.end.isoformat(),
                        json.dumps(jsonable(report), ensure_ascii=False, allow_nan=False),
                    ),
                )
            print(name, report["grade"], flush=True)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
