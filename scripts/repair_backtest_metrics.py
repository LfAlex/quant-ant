"""按已保存的成交流水重算历史回测的胜率与盈亏比（票 84）。

旧占位实现让有卖出的报告恒为 0.5 / 1.0；本脚本从 result_path 的 trades
用当前 FIFO 口径重算，并同时写回 JSON 结果文件与 backtest_run.metrics。
仅更新这两个字段，成交与净值逐笔不变。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from quant.backtest.performance import PerformanceCalculator
from quant.core.db import get_conn


def _load_payload(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _fifo_metrics(trades: list[dict[str, Any]]) -> tuple[float, float]:
    calculator = PerformanceCalculator()
    return (
        calculator.calculate_win_rate(trades),
        calculator.calculate_profit_loss_ratio(trades),
    )


def repair(run_ids: list[int] | None, *, dry_run: bool) -> list[dict[str, Any]]:
    with get_conn() as conn, conn.cursor() as cur:
        sql = (
            "SELECT run_id, result_path, metrics FROM backtest_run "
            "WHERE status = 'done' AND result_path IS NOT NULL"
        )
        params: tuple[Any, ...] = ()
        if run_ids:
            sql += " AND run_id = ANY(%s)"
            params = (run_ids,)
        cur.execute(sql + " ORDER BY run_id", params)
        rows = cur.fetchall()
        changed: list[dict[str, Any]] = []
        for run_id, result_path, metrics in rows:
            path = Path(result_path)
            payload = _load_payload(path)
            if payload is None:
                continue
            trades = payload.get("trades") or []
            if not trades:
                continue
            win_rate, profit_loss_ratio = _fifo_metrics(trades)
            stored = metrics or {}
            if isinstance(stored, str):
                stored = json.loads(stored)
            old_win = stored.get("win_rate")
            old_ratio = stored.get("profit_loss_ratio")
            if old_win == win_rate and old_ratio == profit_loss_ratio:
                continue
            changed.append(
                {
                    "run_id": int(run_id),
                    "old_win_rate": old_win,
                    "win_rate": win_rate,
                    "old_profit_loss_ratio": old_ratio,
                    "profit_loss_ratio": profit_loss_ratio,
                }
            )
            if dry_run:
                continue
            payload_metrics = payload.get("metrics")
            if isinstance(payload_metrics, dict):
                payload_metrics["win_rate"] = win_rate
                payload_metrics["profit_loss_ratio"] = profit_loss_ratio
                path.write_text(
                    json.dumps(payload, ensure_ascii=False, default=str),
                    encoding="utf-8",
                )
            cur.execute(
                "UPDATE backtest_run SET metrics = COALESCE(metrics, '{}'::jsonb) || %s "
                "WHERE run_id = %s",
                (
                    json.dumps(
                        {"win_rate": win_rate, "profit_loss_ratio": profit_loss_ratio},
                        ensure_ascii=False,
                    ),
                    int(run_id),
                ),
            )
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, action="append", dest="run_ids")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    changed = repair(args.run_ids, dry_run=args.dry_run)
    print(json.dumps({"dry_run": args.dry_run, "changed": changed}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
