"""Sequoia 重构对照报告（票 85）：旧 daily 版 vs 重构 weekly 版。

从 backtest_run 取两个区间的已完成回测，读取结果 JSON 的净值点数与费率，
计算年化换手与年化成本拖累，落盘 `data/reports/ticket85/sequoia_comparison.json`。

用法：
  python -m scripts.sequoia_rework_report
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from quant.core.db import get_conn

DEFAULT_JSON = Path("data/reports/ticket85/sequoia_comparison.json")
WINDOWS: dict[str, tuple[str, str]] = {
    "2024H1": ("2024-01-01", "2024-06-30"),
    "2019-2025": ("2019-01-01", "2025-12-31"),
}
OLD_IDS = {
    60: "Sequoia-Turtle",
    61: "Sequoia-MaVolume",
    62: "Sequoia-HighTightFlag",
    63: "Sequoia-LimitUpShakeout",
    64: "Sequoia-UptrendLimitDown",
    65: "Sequoia-RpsBreakout",
}
NEW_IDS = {
    524: "Sequoia-Turtle",
    525: "Sequoia-MaVolume",
    526: "Sequoia-HighTightFlag",
    527: "Sequoia-LimitUpShakeout",
    528: "Sequoia-UptrendLimitDown",
    529: "Sequoia-RpsBreakout",
}
NEW_BY_NAME = {name: sid for sid, name in NEW_IDS.items()}
COST_RATE = 0.0003 + 0.0005 + 0.001
SLIPPAGE_RATE = 0.001


def _payload(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    file = Path(path)
    if not file.exists():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _rows() -> list[dict[str, Any]]:
    ids = list(OLD_IDS) + list(NEW_IDS)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id, strategy_id, params, metrics, result_path, status "
            "FROM backtest_run WHERE strategy_id = ANY(%s) ORDER BY run_id DESC",
            (ids,),
        )
        rows = cur.fetchall()
    chosen: dict[tuple[int, str, str, str], dict[str, Any]] = {}
    for run_id, strategy_id, params, metrics, result_path, status in rows:
        if status != "done":
            continue
        payload = _payload(result_path)
        start = str((params or {}).get("start") or payload.get("start") or "")
        end = str((params or {}).get("end") or payload.get("end") or "")
        rebalance = str((params or {}).get("rebalance") or payload.get("rebalance") or "")
        key = (int(strategy_id), start, end, rebalance)
        if key in chosen:
            continue
        nav_points = len(payload.get("nav") or []) or int(payload.get("nav_points") or 0)
        nav_values = [float(point.get("value") or 0.0) for point in payload.get("nav") or []]
        avg_nav = sum(nav_values) / len(nav_values) if nav_values else 0.0
        trades = payload.get("trades") or []
        fees = sum(float(trade.get("fee") or 0.0) for trade in trades)
        traded_notional = sum(
            abs(float(trade.get("price") or 0.0) * float(trade.get("quantity") or 0.0))
            for trade in trades
        )
        m = metrics or {}
        turnover = float(m.get("turnover") or 0.0)
        annual_turnover = turnover * 252 / nav_points if nav_points else None
        period_fee_drag = fees / avg_nav if avg_nav else None
        period_slippage_drag = traded_notional * SLIPPAGE_RATE / avg_nav if avg_nav else None
        chosen[key] = {
            "run_id": int(run_id),
            "strategy_id": int(strategy_id),
            "start": start,
            "end": end,
            "rebalance": rebalance,
            "nav_points": nav_points,
            "total_return": m.get("total_return"),
            "benchmark_return": m.get("benchmark_return"),
            "active_return": m.get("active_return"),
            "win_rate": m.get("win_rate"),
            "n_trades": m.get("n_trades"),
            "turnover": turnover,
            "annual_turnover": annual_turnover,
            "fees": fees,
            "period_fee_drag": period_fee_drag,
            "annual_fee_drag": (
                period_fee_drag * 252 / nav_points
                if period_fee_drag is not None and nav_points
                else None
            ),
            "annual_slippage_drag": (
                period_slippage_drag * 252 / nav_points
                if period_slippage_drag is not None and nav_points
                else None
            ),
            "modeled_annual_cost_drag": (
                annual_turnover * COST_RATE if annual_turnover is not None else None
            ),
        }
    result: list[dict[str, Any]] = []
    for window, (start, end) in WINDOWS.items():
        for old_id, name in OLD_IDS.items():
            new_id = NEW_BY_NAME[name]
            for sid, variant in ((old_id, "old_daily"), (new_id, "reworked_weekly")):
                rebalance = "weekly" if variant == "reworked_weekly" else "daily"
                row = chosen.get((sid, start, end, rebalance))
                if row is None:
                    continue
                result.append({"name": name, "window": window, "variant": variant, **row})
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    args = parser.parse_args()
    rows = _rows()
    new_ok = [
        row
        for row in rows
        if row["variant"] == "reworked_weekly"
        and row["annual_turnover"] is not None
        and row["annual_turnover"] < 50
        and (row["annual_fee_drag"] or 0) < 0.05
    ]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "cost_rate_per_turnover": COST_RATE,
        "note": "annual_fee_drag 来自成交台账 fee 汇总；滑点是建模假设，单列不计入成本门禁",
        "windows": {key: list(value) for key, value in WINDOWS.items()},
        "rows": rows,
        "summary": {
            "rows": len(rows),
            "reworked_pass_turnover_and_cost": len(new_ok),
            "reworked_total": sum(1 for row in rows if row["variant"] == "reworked_weekly"),
        },
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"json": str(args.json), **payload["summary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
