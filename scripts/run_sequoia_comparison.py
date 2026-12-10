"""票 85：Sequoia 新旧配置对照回测（幂等，逐只顺序执行，可多进程并行）。

直接写入 backtest_run 并调用 `PgRepository._execute_backtest`，避开 API 线程池，
便于从命令行批量跑窗口。结果 JSON 行输出到 stdout，供对照报告脚本读取数据库。

用法：
  python -m scripts.run_sequoia_comparison --sids 60,61 --start 2024-01-01 \\
      --end 2024-06-30 --rebalance daily
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.api.repository import PgRepository
from quant.backtest.strategy_runner import StrategyRunSettings
from quant.core.db import get_conn

DATA_DIR = Path("data")


def _existing_done(sid: int, start: date, end: date, rebalance: str) -> int | None:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT run_id FROM backtest_run WHERE strategy_id = %s AND status = 'done' "
            "AND params ->> 'start' = %s AND params ->> 'end' = %s "
            "AND params ->> 'rebalance' = %s ORDER BY run_id DESC LIMIT 1",
            (sid, start.isoformat(), end.isoformat(), rebalance),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def _run(repo: PgRepository, sid: int, start: date, end: date, rebalance: str, label: str) -> None:
    existing = _existing_done(sid, start, end, rebalance)
    if existing is not None:
        print(json.dumps({"sid": sid, "window": label, "run_id": existing, "reused": True}))
        return
    params = {"start": start.isoformat(), "end": end.isoformat(), "rebalance": rebalance}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO backtest_run (strategy_id, params, status) "
            "VALUES (%s, %s::jsonb, 'running') RETURNING run_id",
            (sid, json.dumps(params)),
        )
        run_id = int(cur.fetchone()[0])
    try:
        repo._execute_backtest(run_id, sid, StrategyRunSettings(start=start, end=end), rebalance)
    except Exception as exc:  # noqa: BLE001 - 单只失败不中断批次
        print(
            json.dumps({"sid": sid, "window": label, "run_id": run_id, "error": str(exc)}),
            flush=True,
        )
        return
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, error, metrics FROM backtest_run WHERE run_id = %s", (run_id,))
        status, error, metrics = cur.fetchone()
    m = metrics or {}
    print(
        json.dumps(
            {
                "sid": sid,
                "window": label,
                "run_id": run_id,
                "status": status,
                "error": error,
                "total_return": m.get("total_return"),
                "turnover": m.get("turnover"),
                "win_rate": m.get("win_rate"),
                "n_trades": m.get("n_trades"),
                "benchmark_return": m.get("benchmark_return"),
                "active_return": m.get("active_return"),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sids", required=True, help="逗号分隔的 strategy_id")
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--rebalance", default="weekly")
    parser.add_argument("--label", default=None)
    args = parser.parse_args()

    label = args.label or f"{args.start}~{args.end}/{args.rebalance}"
    repo = PgRepository(DATA_DIR)
    for raw in args.sids.split(","):
        sid = int(raw.strip())
        if not sid:
            continue
        _run(repo, sid, args.start, args.end, args.rebalance, label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
