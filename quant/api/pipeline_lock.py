"""日终 advisory lock 状态查询与主动释放（管理页面入口）。

锁由 `PipelineRunService` 在后台线程的连接上持有，正常情况下线程结束即释放。
进程被强杀或异常退出时锁会变成"僵尸"：持锁 backend 仍挂在 PG 里、状态 idle，
任何新进程都抢不到锁。这里只允许终止 **早于本进程启动且当前空闲（idle）** 的持锁会话，
避免误杀当前进程里仍在执行的日终线程（属于本进程的会话请走任务中心取消）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from psycopg.connection import Connection

from quant.core.db import require_row
from quant.pipeline.service import LOCK_KEY

# 模块导入即进程启动，用于区分"上一代进程遗留的 backend"与"本进程的 backend"。
PROCESS_STARTED_AT = datetime.now(UTC)

_LOCK_SQL = """
SELECT l.pid,
       a.state,
       a.query_start,
       a.backend_start,
       a.application_name,
       GREATEST(
         0, extract(epoch FROM (now() - COALESCE(a.state_change, a.query_start)))
       )::float AS idle_seconds
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.locktype = 'advisory'
  AND l.classid = %s
  AND l.objid = %s
  AND l.objsubid = 1
  AND l.granted
ORDER BY a.backend_start
"""

_RUNNING_SQL = """
SELECT run_id, trade_date, mode, started_at
FROM pipeline_run
WHERE status = 'running'
ORDER BY started_at DESC
LIMIT 20
"""


class LockReleaseError(Exception):
    """存在本进程的持锁会话，拒绝强制释放。"""


def _split_key(key: int) -> tuple[int, int]:
    return (key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF


def advisory_holders(conn: Connection, key: int = LOCK_KEY) -> list[dict[str, Any]]:
    classid, objid = _split_key(key)
    with conn.cursor() as cur:
        cur.execute(_LOCK_SQL, (classid, objid))
        rows = cur.fetchall()
    return [
        {
            "pid": int(row[0]),
            "state": row[1],
            "query_start": row[2],
            "backend_start": row[3],
            "application_name": row[4],
            "idle_seconds": float(row[5]),
        }
        for row in rows
    ]


def _running_runs(conn: Connection) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(_RUNNING_SQL)
        rows = cur.fetchall()
    return [
        {
            "run_id": int(row[0]),
            "trade_date": row[1].isoformat(),
            "mode": row[2],
            "started_at": row[3].isoformat() if row[3] else None,
        }
        for row in rows
    ]


def _is_stale(holder: dict[str, Any], process_started_at: datetime) -> bool:
    backend_start = holder.get("backend_start")
    return backend_start is not None and backend_start < process_started_at


def lock_status(
    conn: Connection, *, key: int = LOCK_KEY, process_started_at: datetime | None = None
) -> dict[str, Any]:
    started = process_started_at or PROCESS_STARTED_AT
    holders = advisory_holders(conn, key)
    for holder in holders:
        holder["stale"] = _is_stale(holder, started)
        holder["backend_start"] = _iso(holder["backend_start"])
        holder["query_start"] = _iso(holder["query_start"])
    return {
        "key": key,
        "held": bool(holders),
        "holder": holders[0] if holders else None,
        "holders": holders,
        "running_runs": _running_runs(conn),
    }


def release_lock(
    conn: Connection, *, key: int = LOCK_KEY, process_started_at: datetime | None = None
) -> dict[str, Any]:
    started = process_started_at or PROCESS_STARTED_AT
    holders = advisory_holders(conn, key)
    live = [holder for holder in holders if not _is_stale(holder, started)]
    if live:
        pids = ", ".join(str(holder["pid"]) for holder in live)
        raise LockReleaseError(
            f"持锁会话（pid {pids}）属于当前 API 进程，可能仍在执行日终链路；"
            "请先在任务中心取消对应任务，勿强制释放"
        )
    busy = [holder for holder in holders if holder["state"] != "idle"]
    if busy:
        pids = ", ".join(str(holder["pid"]) for holder in busy)
        raise LockReleaseError(
            f"持锁会话（pid {pids}）正在执行查询（state={busy[0]['state']}），不能强制释放"
        )
    terminated: list[int] = []
    with conn.cursor() as cur:
        for holder in holders:
            cur.execute("SELECT pg_terminate_backend(%s)", (holder["pid"],))
            if require_row(cur.fetchone())[0]:
                terminated.append(holder["pid"])
        cur.execute(
            """
            UPDATE pipeline_run
            SET status = 'failed',
                error = COALESCE(NULLIF(error, ''), '') ||
                        CASE WHEN error IS NULL OR error = '' THEN '' ELSE '; ' END ||
                        'abandoned: 手动释放日终锁',
                finished_at = now()
            WHERE status = 'running'
            RETURNING run_id
            """
        )
        abandoned = [int(row[0]) for row in cur.fetchall()]
    conn.commit()
    return {
        "released": bool(terminated or abandoned),
        "terminated": terminated,
        "abandoned_runs": abandoned,
        "remaining": lock_status(conn, key=key, process_started_at=started),
    }


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


__all__ = [
    "LOCK_KEY",
    "LockReleaseError",
    "PROCESS_STARTED_AT",
    "advisory_holders",
    "lock_status",
    "release_lock",
]
