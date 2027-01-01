"""Audit a frozen risk forecast against subsequent daily returns without writing to the DB."""

import argparse
import json
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from quant.risk.model import Corrections, RiskEstimate, bias_statistic, estimate
from scripts.estimate_risk import training_inputs


def tracking_error(model: RiskEstimate, held: pd.DataFrame, raw: pd.DataFrame):
    weights = raw.loc[model.design.index, ["portfolio_weight", "benchmark_weight"]].to_numpy(float)
    if (
        not np.isfinite(weights).all()
        or (weights < 0).any()
        or not np.allclose(weights.sum(axis=0), 1, rtol=0, atol=1e-8)
    ):
        raise ValueError("组合和基准权重必须非负且各自合计为 1")
    active = weights[:, 0] - weights[:, 1]
    exposure = active @ model.design.to_numpy()
    variance = (
        exposure @ model.covariance.to_numpy() @ exposure + active**2 @ model.specific.to_numpy()
    )
    realized = float(np.std(held.loc[:, model.design.index].to_numpy() @ active, ddof=1))
    if not np.isfinite([variance, realized]).all() or variance <= 0 or realized <= 0:
        raise ValueError("跟踪误差不可估计")
    ratio = float(np.sqrt(variance) / realized)
    return {
        "predicted_daily": float(np.sqrt(variance)),
        "realized_daily": realized,
        "ratio": ratio,
        "within_range": 0.8 <= ratio <= 1.2,
    }


def validate(inputs, held: pd.DataFrame, seed: int = 42, *, calibration_days: int = 0):
    raw, factors, residuals = inputs
    dates = pd.DatetimeIndex(held.index)
    cutoff = pd.Timestamp(factors.index[-1])
    if calibration_days < 0 or 0 < calibration_days < 60:
        raise ValueError("校准窗口至少 60 个交易日")
    evaluation_start = dates[calibration_days - 1] if 0 < calibration_days < len(held) else cutoff
    if (
        held.empty
        or not held.index.is_monotonic_increasing
        or not held.index.is_unique
        or dates[0] <= cutoff
        or len(held) - calibration_days < 240
        or dates[-1] < evaluation_start + pd.DateOffset(months=12)
        or dates[0] > cutoff + pd.DateOffset(days=14)
        or (np.diff(dates.to_numpy()) > np.timedelta64(14, "D")).any()
    ):
        raise ValueError("样本外需从估计日后连续覆盖至少 12 个月和 240 个交易日")
    model = estimate(raw, factors, residuals)
    if model.degraded:
        raise ValueError("RISK_MODEL_DEGRADED")
    held = held.reindex(columns=model.design.index)
    calibration = held.iloc[:calibration_days]
    held = held.iloc[calibration_days:]
    dates = dates[calibration_days:]
    bias = bias_statistic(model, held, seed)
    comparison = {}
    for key in asdict(model.corrections):
        alternate = estimate(raw, factors, residuals, replace(Corrections(), **{key: False}))
        value = bias_statistic(alternate, held, seed)
        comparison[key] = {"bias_without": value, "worse_without": abs(value - 1) > abs(bias - 1)}
    report = {
        "cutoff": str(cutoff.date()),
        "start": str(dates[0])[:10],
        "end": str(dates[-1])[:10],
        "days": len(held),
        "model": model.digest(),
        "seed": seed,
        "portfolios": 200,
        "bias": bias,
        "within_range": 0.9 <= bias <= 1.1,
        "corrections": comparison,
        "tracking_error": None,
    }
    if {"portfolio_weight", "benchmark_weight"}.intersection(raw.columns):
        if not {"portfolio_weight", "benchmark_weight"}.issubset(raw.columns):
            raise ValueError("组合和基准权重需同时提供")
        report["tracking_error"] = tracking_error(model, held, raw)
    if calibration_days:
        # Freeze a single volatility multiplier before evaluating on later dates.
        scale = bias_statistic(model, calibration, seed)
        if not np.isfinite(scale) or scale <= 0:
            raise ValueError("校准窗口没有有效波动")
        adjusted = replace(
            model, covariance=model.covariance * scale**2, specific=model.specific * scale**2
        )
        adjusted_bias = bias_statistic(adjusted, held, seed)
        report["calibration"] = {
            "days": calibration_days,
            "end": str(evaluation_start)[:10],
            "volatility_multiplier": scale,
            "model": adjusted.digest(),
            "bias": adjusted_bias,
            "within_range": 0.9 <= adjusted_bias <= 1.1,
            "tracking_error": tracking_error(adjusted, held, raw)
            if report["tracking_error"] is not None
            else None,
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--calibration-days", type=int, default=0)
    args = parser.parse_args()
    frame = pd.read_parquet(args.panel)
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    inputs = training_inputs(frame, args.day)
    future = frame.loc[frame["trade_date"] > pd.Timestamp(args.day)]
    held = future.pivot(index="trade_date", columns="symbol", values="return")
    print(
        json.dumps(
            validate(inputs, held, args.seed, calibration_days=args.calibration_days),
            allow_nan=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
