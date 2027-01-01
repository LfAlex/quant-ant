"""Summarize fixed-arm forward windows without refitting or resetting portfolios."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pandas as pd

from quant.backtest.walk_forward import WalkForwardSettings, build_folds


def windows(rows: list[dict], end: date) -> list[dict]:
    quarter = pd.Period(end, freq="Q")
    if quarter.end_time.date() != end:
        raise ValueError("需要完整季度的期末日期")
    folds = build_folds(end, WalkForwardSettings(folds=10, rebalance="daily"))
    results = []
    for row in rows:
        quarters = row["quarters"]
        for fold in folds:
            test = pd.Period(fold.test_end, freq="Q")
            keys = [str(test - offset) for offset in (2, 1, 0)]
            if not all(key in quarters for key in keys):
                continue
            first, second, last = [quarters[key] for key in keys]
            results.append(
                {
                    "name": row["name"],
                    "tier": row["tier"],
                    "arm": row["arm"],
                    "test": str(test),
                    "prior_return": (1 + first) * (1 + second) - 1,
                    "test_return": last,
                }
            )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("data/reports/exit_lab.sqlite"))
    args = parser.parse_args()
    if not args.input.is_file():
        parser.error("缺少退出实验报告")
    with closing(sqlite3.connect(args.input)) as db, db:
        run_id, end, payload = db.execute(
            "SELECT id,end,report FROM runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        rows = json.loads(payload)
        folds = windows(rows, date.fromisoformat(end))
        db.execute(
            "CREATE TABLE IF NOT EXISTS forward_windows(run_id INTEGER PRIMARY KEY,report TEXT)"
        )
        db.execute(
            "INSERT OR REPLACE INTO forward_windows VALUES(?,?)", (run_id, json.dumps(folds))
        )
    print("|策略|滑点|实验臂|净收益|最大回撤|胜率|换手|费用/本金|后续季度跑赢出厂|")
    print("|---|---|---|---:|---:|---:|---:|---:|---:|")
    baseline = {
        (item["name"], item["tier"], item["test"]): item["test_return"]
        for item in folds
        if item["arm"] == "factory"
    }
    for row in rows:
        held = [
            item for item in folds if all(item[key] == row[key] for key in ("name", "tier", "arm"))
        ]
        wins = sum(
            item["test_return"] > baseline[item["name"], item["tier"], item["test"]]
            for item in held
        )
        comparison = f"{wins}/{len(held)}" if row["arm"] != "factory" else "—"
        arm = {"factory": "出厂", "committee": "委员会", "scale_out": "分批"}[row["arm"]]
        tier = {"low": "低", "mid": "中", "high": "高"}[row["tier"]]
        print(
            f"|{row['name']}|{tier}|{arm}|{row['total_return']:.2%}|{row['max_drawdown']:.2%}|"
            f"{row['win_rate']:.2%}|{row['turnover']:.2f}|{row['cost_ratio']:.2%}|{comparison}|"
        )


if __name__ == "__main__":
    main()
