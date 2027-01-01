"""Estimate one night from point-in-time Parquet rows. Exposures must predate each return."""

import argparse
from datetime import date
from pathlib import Path

import pandas as pd

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.risk.model import cross_section, estimate, exposures
from quant.risk.store import save


def training_inputs(frame: pd.DataFrame, day: date):
    frame = frame.copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    frame = frame.loc[frame["trade_date"] <= pd.Timestamp(day)]
    if frame.empty or frame["trade_date"].max() != pd.Timestamp(day):
        raise ValueError("缺少估计日数据")
    if not (pd.to_datetime(frame["visible_date"]) < frame["trade_date"]).all():
        raise ValueError("暴露必须早于实现收益日")
    industry = pd.Categorical(frame["industry"]).remove_unused_categories()
    frame["industry"] = industry
    factors = {}
    residuals = {}
    latest = frame
    for timestamp, group in frame.groupby("trade_date", sort=True, observed=True):
        latest = group.set_index("symbol").sort_index()
        design, _ = exposures(latest)
        factors[timestamp], residuals[timestamp] = cross_section(
            design, pd.Series(latest["return"]), pd.Series(latest["float_cap"])
        )
    return latest, pd.DataFrame(factors).T, pd.DataFrame(residuals).T


def fit(frame: pd.DataFrame, day: date):
    return estimate(*training_inputs(frame, day))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", type=Path)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    parser.add_argument("--style", required=True)
    parser.add_argument("--industry", required=True)
    args = parser.parse_args()
    model = fit(pd.read_parquet(args.panel), args.day)
    with get_conn() as conn:
        version = save(
            conn, get_settings().data_dir, model, args.day, args.style, args.industry, "nightly"
        )
    print(version, model.digest(), "degraded" if model.degraded else "active")


if __name__ == "__main__":
    main()
