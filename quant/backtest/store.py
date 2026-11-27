"""backtest_run 落库：回测报告挂 strategy_config 版本。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from psycopg.connection import Connection

from quant.core.jsonutil import jsonable


def record_backtest_run(
    conn: Connection,
    *,
    strategy_id: int,
    params: Mapping[str, Any],
    metrics: Mapping[str, Any],
    status: str = "done",
    result_path: str | None = None,
) -> int:
    """写入一条回测运行记录，返回 run_id。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO backtest_run (strategy_id, params, status, result_path, metrics)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING run_id
            """,
            (
                strategy_id,
                json.dumps(jsonable(dict(params)), ensure_ascii=False),
                status,
                result_path,
                json.dumps(jsonable(dict(metrics)), ensure_ascii=False),
            ),
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("backtest_run 插入未返回 run_id")
    return int(row[0])
