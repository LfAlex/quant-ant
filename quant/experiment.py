"""experiment_log 试验登记：流水线运行与回测完成各写一条（票 33）。

按 run_key 幂等：同一交易日/快照的流水线重跑、同一回测的重复收尾都只保留一行，
payload 覆盖为最近一次运行摘要。payload 固定包含参数、数据快照日、代码版本与结果摘要。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Protocol

from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.core.version import code_version

PIPELINE_EXP_TYPE = "pipeline_run"
BACKTEST_EXP_TYPE = "backtest_run"


def pipeline_run_key(trade_date: date, data_snapshot_date: date) -> str:
    """流水线去重键：同一快照日的重跑（含 manual/scheduled 切换）视为同一次运行。"""
    return f"pipeline:{trade_date.isoformat()}:{data_snapshot_date.isoformat()}"


def backtest_run_key(run_id: int) -> str:
    """回测去重键：一个 backtest_run 只登记一次。"""
    return f"backtest:{int(run_id)}"


def record_experiment(
    conn: Connection,
    *,
    exp_type: str,
    run_key: str,
    payload: Mapping[str, Any],
    metrics: Mapping[str, Any] | None = None,
) -> int:
    """按 run_key upsert 一条试验登记，返回 experiment_log.id。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO experiment_log (exp_type, run_key, payload, metrics)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (run_key) DO UPDATE SET
              exp_type = EXCLUDED.exp_type,
              payload = EXCLUDED.payload,
              metrics = EXCLUDED.metrics
            RETURNING id
            """,
            (
                exp_type,
                run_key,
                json.dumps(jsonable(dict(payload)), ensure_ascii=False),
                json.dumps(jsonable(dict(metrics)), ensure_ascii=False)
                if metrics is not None
                else None,
            ),
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("experiment_log 写入未返回 id")
    return int(row[0])


def record_pipeline_experiment(conn: Connection, result: Any) -> int:
    """登记一次日终流水线运行（结果摘要 + 数据快照日 + 代码版本）。"""
    steps = {step.name: step.status for step in result.steps}
    signal_counts = {str(k): int(v) for k, v in result.signal_counts.items()}
    payload = {
        "trade_date": result.trade_date.isoformat(),
        "data_snapshot_date": result.data_snapshot_date.isoformat(),
        "mode": result.mode,
        "status": result.status,
        "run_id": result.run_id,
        "code_version": code_version(),
        "steps": steps,
        "signal_counts": signal_counts,
        "strategy_names": {str(k): v for k, v in result.strategy_names.items()},
        "error": result.error,
    }
    metrics = {
        "signals": sum(signal_counts.values()),
        "strategies": len(signal_counts),
        "steps_ok": sum(1 for status in steps.values() if status == "ok"),
        "steps_failed": sum(1 for status in steps.values() if status == "failed"),
        "steps_skipped": sum(1 for status in steps.values() if status == "skipped"),
    }
    return record_experiment(
        conn,
        exp_type=PIPELINE_EXP_TYPE,
        run_key=pipeline_run_key(result.trade_date, result.data_snapshot_date),
        payload=payload,
        metrics=metrics,
    )


def record_backtest_experiment(
    conn: Connection,
    *,
    run_id: int,
    strategy_id: int,
    strategy_name: str | None,
    params: Mapping[str, Any],
    status: str,
    metrics: Mapping[str, Any] | None = None,
    result_path: str | None = None,
) -> int:
    """登记一次回测运行（参数 + 数据截止日 + 代码版本 + 结果摘要）。"""
    snapshot = params.get("end") or params.get("start")
    payload = {
        "run_id": int(run_id),
        "strategy_id": int(strategy_id),
        "strategy_name": strategy_name,
        "data_snapshot_date": str(snapshot) if snapshot else None,
        "code_version": code_version(),
        "status": status,
        "params": dict(params),
        "result_path": result_path,
    }
    return record_experiment(
        conn,
        exp_type=BACKTEST_EXP_TYPE,
        run_key=backtest_run_key(run_id),
        payload=payload,
        metrics=metrics or {},
    )


def list_experiments(
    conn: Connection,
    *,
    exp_type: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """按时间倒序读取试验登记。"""
    capped = max(1, min(int(limit), 500))
    sql = "SELECT id, exp_type, run_key, payload, metrics, created_at FROM experiment_log"
    params: list[Any] = []
    if exp_type is not None:
        sql += " WHERE exp_type = %s"
        params.append(exp_type)
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(capped)
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        rows: Sequence[Sequence[Any]] = cur.fetchall()
    return [
        {
            "id": row[0],
            "exp_type": row[1],
            "run_key": row[2],
            "payload": _json_or_value(row[3]),
            "metrics": _json_or_value(row[4]),
            "created_at": row[5].isoformat() if hasattr(row[5], "isoformat") else row[5],
        }
        for row in rows
    ]


class ExperimentStore(Protocol):
    """流水线侧试验登记接口。"""

    def record_pipeline(self, result: Any) -> int: ...


class PgExperimentStore:
    """基于 PG 的试验登记器。"""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def record_pipeline(self, result: Any) -> int:
        return record_pipeline_experiment(self.conn, result)


def _json_or_value(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value
