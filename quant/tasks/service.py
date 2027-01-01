"""统一任务状态、定时认领、执行单元与日志。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any, LiteralString, cast

from psycopg import sql
from psycopg.connection import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from quant.core.db import connect
from quant.core.jsonutil import jsonable

TASK_KINDS = (
    "daily_ingest",
    "daily_pipeline",
    "strategy_backtest",
    "replay_ingest",
    "board_refresh",
    "index_refresh",
    "anchor_check",
    "social_ingest",
    "social_watch",
    "walk_forward",
    "factor_backfill",
    "ai_research_trial",
)
ACTIVE_STATUSES = ("queued", "running", "cancelling", "paused")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled", "abandoned")


def _validate_alias(alias: LiteralString) -> None:
    if alias not in {"t", "task_run", "dependency"}:
        raise ValueError("非法任务表别名")


def _target_range(alias: LiteralString) -> tuple[LiteralString, LiteralString]:
    """按 start/end、trade_date/end、上海时区执行日依次推导覆盖范围。"""
    _validate_alias(alias)
    fallback = f"COALESCE({alias}.params->>'trade_date', {alias}.params->>'end')"
    start = f"""CASE
      WHEN {alias}.params->>'start' IS NOT NULL AND {alias}.params->>'end' IS NOT NULL
        THEN {alias}.params->>'start'
      WHEN {fallback} IS NOT NULL THEN {fallback}
      ELSE (({alias}.run_at AT TIME ZONE 'Asia/Shanghai')::date)::text
    END"""
    end = f"""CASE
      WHEN {alias}.params->>'start' IS NOT NULL AND {alias}.params->>'end' IS NOT NULL
        THEN {alias}.params->>'end'
      WHEN {fallback} IS NOT NULL THEN {fallback}
      ELSE (({alias}.run_at AT TIME ZONE 'Asia/Shanghai')::date)::text
    END"""
    return start, end


def _dependency_execution_exists(alias: LiteralString) -> LiteralString:
    _validate_alias(alias)
    target_start, target_end = _target_range(alias)
    dependency_start, dependency_end = _target_range("dependency")
    return f"""EXISTS (
      SELECT 1 FROM task_run dependency
      WHERE dependency.definition_id = rd.dependency_definition_id
        AND dependency.status = 'succeeded'
        AND {dependency_start} <= {target_start}
        AND {dependency_end} >= {target_end}
    )"""


def _dependency_satisfied(alias: LiteralString) -> LiteralString:
    """每一个快照前置都存在覆盖本任务目标范围的成功执行。"""
    _validate_alias(alias)
    return f"""NOT EXISTS (
      SELECT 1 FROM task_run_dependency rd
      WHERE rd.task_id = {alias}.task_id
        AND NOT {_dependency_execution_exists(alias)}
    )"""


def _dependency_ids(alias: LiteralString) -> LiteralString:
    _validate_alias(alias)
    return f"""COALESCE((
      SELECT array_agg(rd.dependency_definition_id ORDER BY rd.dependency_definition_id)
      FROM task_run_dependency rd WHERE rd.task_id = {alias}.task_id
    ), ARRAY[]::bigint[])"""


def _task_select(where: LiteralString = "") -> LiteralString:
    satisfied = _dependency_satisfied("t")
    waiting = f"(t.status = 'queued' AND NOT {satisfied})"
    target_start, target_end = _target_range("t")
    target = (
        f"CASE WHEN {target_start} = {target_end} THEN {target_start} "
        f"ELSE {target_start} || ' 至 ' || {target_end} END"
    )
    reason = f"""(SELECT string_agg(
        format('等待前置配置 #%%s「%%s」成功覆盖 %%s',
          rd.dependency_definition_id, COALESCE(d.name, '已删除配置'), {target}),
        '；' ORDER BY rd.dependency_definition_id)
      FROM task_run_dependency rd
      LEFT JOIN task_definition d ON d.definition_id = rd.dependency_definition_id
      WHERE rd.task_id = t.task_id AND NOT {_dependency_execution_exists("t")}
    )"""
    return f"""
      SELECT t.*, {_dependency_ids("t")} AS depends_on_definition_ids,
        {waiting} AS dependency_waiting,
        CASE WHEN {waiting} THEN {reason} END AS dependency_wait_reason
      FROM task_run t
      {where}
    """


class TaskNotFound(Exception):
    pass


class TaskConflict(Exception):
    pass


class TaskService:
    def __init__(self, *, connect_fn: Callable[[], Connection] = connect) -> None:
        self._connect = connect_fn

    @contextmanager
    def _session(self, conn: Connection | None = None) -> Iterator[Connection]:
        if conn is not None:
            yield conn
            return
        owned = self._connect()
        try:
            yield owned
            owned.commit()
        except Exception:
            owned.rollback()
            raise
        finally:
            owned.close()

    def available(self, conn: Connection) -> bool:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('task_run') IS NOT NULL")
            row = cur.fetchone()
        return bool(row and row[0])

    def create(
        self,
        *,
        name: str,
        kind: str,
        params: Mapping[str, Any] | None = None,
        status: str = "queued",
        progress_total: int | None = None,
        source_type: str | None = None,
        source_id: int | str | None = None,
        parent_task_id: int | None = None,
        run_at: datetime | None = None,
        idempotency_key: str | None = None,
        definition_id: int | None = None,
        depends_on_definition_ids: Sequence[int] | None = None,
        occurrence_key: str | None = None,
        auto_retry_limit: int = 0,
        auto_retry_interval_seconds: int = 300,
        retry_root_task_id: int | None = None,
        retry_attempt: int = 0,
        next_retry_at: datetime | None = None,
        conn: Connection | None = None,
    ) -> dict[str, Any]:
        if kind not in TASK_KINDS:
            raise ValueError(f"未知任务模板 {kind!r}")
        if status not in ("queued", "running"):
            raise ValueError(f"任务初始状态不能为 {status!r}")
        if auto_retry_limit < 0 or retry_attempt < 0:
            raise ValueError("重试次数不能为负数")
        if auto_retry_interval_seconds < 0:
            raise ValueError("重试间隔不能为负数")
        dependency_ids = sorted({int(value) for value in (depends_on_definition_ids or ())})
        scheduled_at = run_at or datetime.now(UTC)
        with self._session(conn) as session, session.cursor(row_factory=dict_row) as cur:
            if parent_task_id is not None:
                cur.execute(
                    "SELECT COALESCE(retry_root_task_id, task_id) AS root_task_id "
                    "FROM task_run WHERE task_id = %s",
                    (parent_task_id,),
                )
                parent = cur.fetchone()
                if parent is not None:
                    if retry_root_task_id is None:
                        retry_root_task_id = int(parent["root_task_id"])
                    cur.execute(
                        "SELECT dependency_definition_id FROM task_run_dependency "
                        "WHERE task_id = %s ORDER BY dependency_definition_id",
                        (parent_task_id,),
                    )
                    dependency_ids = [
                        int(parent_dependency["dependency_definition_id"])
                        for parent_dependency in cur.fetchall()
                    ]
            cur.execute(
                """
                INSERT INTO task_run
                  (name, kind, template, status, params, progress_total,
                   source_type, source_id, parent_task_id, run_at, idempotency_key,
                   definition_id, occurrence_key, auto_retry_limit,
                   auto_retry_interval_seconds, retry_root_task_id, retry_attempt,
                   next_retry_at, started_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        CASE WHEN %s = 'running' THEN now() ELSE NULL END)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                (
                    name,
                    kind,
                    kind,
                    status,
                    Jsonb(jsonable(dict(params or {}))),
                    progress_total,
                    source_type,
                    str(source_id) if source_id is not None else None,
                    parent_task_id,
                    scheduled_at,
                    idempotency_key,
                    definition_id,
                    occurrence_key,
                    int(auto_retry_limit),
                    int(auto_retry_interval_seconds),
                    retry_root_task_id,
                    int(retry_attempt),
                    next_retry_at,
                    status,
                ),
            )
            row = cur.fetchone()
            if row is not None:
                cur.executemany(
                    "INSERT INTO task_run_dependency (task_id, dependency_definition_id) "
                    "VALUES (%s, %s)",
                    [(int(row["task_id"]), dependency_id) for dependency_id in dependency_ids],
                )
            if row is None and idempotency_key is not None:
                cur.execute("SELECT * FROM task_run WHERE idempotency_key = %s", (idempotency_key,))
                row = cur.fetchone()
            if row is None and source_type is not None and source_id is not None:
                cur.execute(
                    "SELECT * FROM task_run WHERE source_type = %s AND source_id = %s",
                    (source_type, str(source_id)),
                )
                row = cur.fetchone()
            if row is None and definition_id is not None and occurrence_key is not None:
                cur.execute(
                    "SELECT * FROM task_run WHERE definition_id = %s AND occurrence_key = %s",
                    (definition_id, occurrence_key),
                )
                row = cur.fetchone()
            if row is not None:
                cur.execute(_task_select("WHERE t.task_id = %s"), (int(row["task_id"]),))
                row = cur.fetchone()
        if row is None:
            raise RuntimeError("任务创建冲突但未找到既有记录")
        return cast(dict[str, Any], row)

    def list(
        self,
        *,
        limit: int = 100,
        status: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[sql.SQL] = []
        values: list[Any] = []
        if status is not None:
            clauses.append(sql.SQL("t.status = %s"))
            values.append(status)
        if kind is not None:
            clauses.append(sql.SQL("t.kind = %s"))
            values.append(kind)
        where = sql.SQL("")
        if clauses:
            where = sql.SQL("WHERE ") + sql.SQL(" AND ").join(clauses)
        values.append(max(1, min(int(limit), 500)))
        query = sql.SQL(_task_select("{} ORDER BY t.task_id DESC LIMIT %s")).format(where)
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query, tuple(values))
            return [dict(row) for row in cur.fetchall()]

    def get(self, task_id: int) -> dict[str, Any]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_task_select("WHERE t.task_id = %s"), (task_id,))
            row = cur.fetchone()
        if row is None:
            raise TaskNotFound(f"任务 {task_id} 不存在")
        return dict(row)

    def find_reusable_daily_ingest(self, task_id: int, trade_date: date) -> dict[str, Any] | None:
        """只复用当前主链路显式依赖中，同日全市场且无失败的日线结果。"""
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT candidate.task_id, candidate.params, candidate.result
                FROM task_run current
                JOIN task_run_dependency rd ON rd.task_id = current.task_id
                JOIN task_run candidate
                  ON candidate.definition_id = rd.dependency_definition_id
                WHERE current.task_id = %s AND current.kind = 'daily_pipeline'
                  AND candidate.kind = 'daily_ingest' AND candidate.status = 'succeeded'
                ORDER BY candidate.finished_at DESC NULLS LAST, candidate.task_id DESC
                """,
                (task_id,),
            )
            candidates = cur.fetchall()
        target = trade_date.isoformat()
        required = ("written", "ok", "up_to_date", "empty", "failures")
        for candidate in candidates:
            params = candidate["params"] or {}
            result = candidate["result"] or {}
            if params.get("all_market") is not True or params.get("end") != target:
                continue
            if any(key not in result for key in required):
                continue
            if not isinstance(result["failures"], dict) or result["failures"]:
                continue
            return {"task_id": int(candidate["task_id"]), "result": dict(result)}
        return None

    def find_partial_daily_ingest(self, task_id: int, trade_date: date) -> dict[str, Any] | None:
        """复用显式前置失败任务中的成功工作单元，只补拉剩余标的。"""
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT candidate.task_id, candidate.retry_root_task_id, candidate.params,
                       candidate.result
                FROM task_run current
                JOIN task_run_dependency rd ON rd.task_id = current.task_id
                JOIN task_run candidate
                  ON candidate.definition_id = rd.dependency_definition_id
                WHERE current.task_id = %s AND current.kind = 'daily_pipeline'
                  AND candidate.kind = 'daily_ingest' AND candidate.status = 'failed'
                  AND EXISTS (
                    SELECT 1 FROM task_work_item w
                    WHERE w.task_id = candidate.task_id AND w.status = 'succeeded'
                  )
                ORDER BY candidate.finished_at DESC NULLS LAST, candidate.task_id DESC
                """,
                (task_id,),
            )
            candidates = cur.fetchall()
        target = trade_date.isoformat()
        for candidate in candidates:
            params = candidate["params"] or {}
            result = candidate["result"] or {}
            if params.get("all_market") is not True or params.get("end") != target:
                continue
            if not isinstance(result.get("failures"), dict) or not result["failures"]:
                continue
            return {
                "task_id": int(candidate["task_id"]),
                "root_task_id": int(candidate["retry_root_task_id"] or candidate["task_id"]),
                "result": dict(result),
            }
        return None

    def find_idempotent(self, key: str | None) -> dict[str, Any] | None:
        if key is None:
            return None
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_task_select("WHERE t.idempotency_key = %s"), (key,))
            row = cur.fetchone()
        return dict(row) if row is not None else None

    def recover_interrupted(self) -> dict[str, int]:
        """服务重启后恢复原任务；成功工作项保留，取消意图优先。"""
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_run
                SET status = 'cancelled', finished_at = COALESCE(finished_at, now()),
                    next_retry_at = NULL, updated_at = now()
                WHERE status = 'cancelling'
                   OR (status = 'running' AND cancel_requested_at IS NOT NULL)
                RETURNING task_id
                """
            )
            cancelled_ids = [int(row[0]) for row in cur.fetchall()]
            cur.execute(
                """
                UPDATE task_run
                SET status = 'queued', finished_at = NULL, updated_at = now()
                WHERE status = 'running' AND cancel_requested_at IS NULL
                RETURNING task_id
                """
            )
            requeued_ids = [int(row[0]) for row in cur.fetchall()]
            for task_id in cancelled_ids:
                self._log(conn, task_id, "info", "服务重启前已请求取消，任务保持取消", None)
            for task_id in requeued_ids:
                self._log(
                    conn,
                    task_id,
                    "warning",
                    "服务重启，原任务重新排队；成功工作单元将跳过",
                    None,
                )
        return {"requeued": len(requeued_ids), "cancelled": len(cancelled_ids)}

    def claim_due(self, kind: str, *, limit: int = 1) -> list[dict[str, Any]]:
        """原子认领到点任务；SKIP LOCKED 防止多个派发线程重复执行。"""
        if limit < 1:
            return []
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                WITH due AS (
                  SELECT task_id FROM task_run
                  WHERE status = 'queued' AND kind = %s AND run_at <= now()
                    AND """
                + _dependency_satisfied("task_run")
                + """
                  ORDER BY run_at, task_id
                  FOR UPDATE SKIP LOCKED
                  LIMIT %s
                )
                UPDATE task_run t
                SET status = 'running', started_at = COALESCE(started_at, now()),
                    finished_at = NULL, updated_at = now()
                FROM due WHERE t.task_id = due.task_id
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (kind, limit),
            )
            return [dict(row) for row in cur.fetchall()]

    def running_count(self, kind: str) -> int:
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM task_run WHERE kind = %s "
                "AND status IN ('running', 'cancelling')",
                (kind,),
            )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    def logs(self, task_id: int, *, limit: int = 500) -> list[dict[str, Any]]:
        self.get(task_id)
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT * FROM (
                  SELECT * FROM task_log WHERE task_id = %s ORDER BY log_id DESC LIMIT %s
                ) recent ORDER BY log_id
                """,
                (task_id, max(1, min(int(limit), 2000))),
            )
            return [dict(row) for row in cur.fetchall()]

    def start(self, task_id: int, *, conn: Connection | None = None) -> dict[str, Any]:
        with self._session(conn) as session, session.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                UPDATE task_run t
                SET status = 'running', started_at = COALESCE(started_at, now()),
                    finished_at = NULL, updated_at = now()
                WHERE t.task_id = %s AND t.status = 'queued'
                  AND """
                + _dependency_satisfied("t")
                + """
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (task_id,),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "SELECT status, NOT "
                    + _dependency_satisfied("t")
                    + " AS dependency_unsatisfied FROM task_run t WHERE t.task_id = %s",
                    (task_id,),
                )
                existing = cur.fetchone()
        if row is None:
            if existing and existing["status"] == "queued" and existing["dependency_unsatisfied"]:
                raise TaskConflict(f"任务 {task_id} 的前置依赖尚未成功")
            raise TaskConflict(f"任务 {task_id} 不是待运行状态")
        return dict(row)

    def bind_source(self, task_id: int, source_type: str, source_id: int | str) -> None:
        """绑定唯一来源；重试复用运行记录时把来源从旧任务移交给新任务。"""
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE task_run SET source_type = NULL, source_id = NULL, updated_at = now() "
                "WHERE source_type = %s AND source_id = %s AND task_id <> %s",
                (source_type, str(source_id), task_id),
            )
            cur.execute(
                "UPDATE task_run SET source_type = %s, source_id = %s, updated_at = now() "
                "WHERE task_id = %s",
                (source_type, str(source_id), task_id),
            )

    def pause(self, task_id: int) -> dict[str, Any]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                UPDATE task_run t
                SET status = 'paused', updated_at = now()
                WHERE task_id = %s AND status = 'queued'
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (task_id,),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute("SELECT task_id FROM task_run WHERE task_id = %s", (task_id,))
                existing = cur.fetchone()
        if row is not None:
            return dict(row)
        if existing is None:
            raise TaskNotFound(f"任务 {task_id} 不存在")
        raise TaskConflict(f"任务 {task_id} 不是待运行状态，不能暂停")

    def resume(self, task_id: int) -> dict[str, Any]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                UPDATE task_run t
                SET status = 'queued', updated_at = now()
                WHERE task_id = %s AND status = 'paused'
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (task_id,),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute("SELECT task_id FROM task_run WHERE task_id = %s", (task_id,))
                existing = cur.fetchone()
        if row is not None:
            return dict(row)
        if existing is None:
            raise TaskNotFound(f"任务 {task_id} 不存在")
        raise TaskConflict(f"任务 {task_id} 不是暂停状态，不能恢复")

    def delete(self, task_id: int) -> None:
        """删除未运行任务及其级联明细，保留活跃重试链所需的来源记录。"""
        with (
            self._session() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute(
                "SELECT status FROM task_run WHERE task_id = %s FOR UPDATE",
                (task_id,),
            )
            existing = cur.fetchone()
            if existing is None:
                raise TaskNotFound(f"任务 {task_id} 不存在")
            if existing["status"] not in (
                "queued",
                "paused",
                "succeeded",
                "failed",
                "cancelled",
                "abandoned",
            ):
                raise TaskConflict(f"任务 {task_id} 正在运行或取消中，不能删除")
            cur.execute(
                """
                SELECT
                  EXISTS (
                    SELECT 1 FROM task_run child
                    WHERE child.parent_task_id = %s
                      AND child.status IN ('queued', 'running', 'cancelling', 'paused')
                  ) AS active_retry,
                  EXISTS (
                    SELECT 1 FROM task_work_item item
                    JOIN task_run owner ON owner.task_id = item.task_id
                    WHERE item.source_task_id = %s
                      AND owner.status IN ('queued', 'running', 'cancelling', 'paused')
                  ) AS active_source
                """,
                (task_id, task_id),
            )
            references = cur.fetchone()
            if references and references["active_retry"]:
                raise TaskConflict(f"任务 {task_id} 仍被活跃重试任务引用，不能删除")
            if references and references["active_source"]:
                raise TaskConflict(f"任务 {task_id} 仍被活跃工作项引用，不能删除")
            cur.execute("DELETE FROM task_run WHERE task_id = %s", (task_id,))

    def cancel(self, task_id: int) -> dict[str, Any]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                UPDATE task_run t
                SET status = CASE
                      WHEN status IN ('queued', 'paused') THEN 'cancelled' ELSE 'cancelling' END,
                    cancel_requested_at = COALESCE(cancel_requested_at, now()),
                    finished_at = CASE
                      WHEN status IN ('queued', 'paused') THEN now() ELSE finished_at END,
                    next_retry_at = NULL, updated_at = now()
                WHERE task_id = %s AND status IN ('queued', 'paused', 'running', 'cancelling')
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (task_id,),
            )
            row = cur.fetchone()
            if row is None:
                cur.execute("SELECT * FROM task_run WHERE task_id = %s", (task_id,))
                existing = cur.fetchone()
        if row is not None:
            return dict(row)
        if existing is None:
            raise TaskNotFound(f"任务 {task_id} 不存在")
        raise TaskConflict(f"任务 {task_id} 已结束，不能取消")

    def abandon(self, task_id: int) -> dict[str, Any]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                UPDATE task_run t
                SET status = 'abandoned', error = COALESCE(error, '人工标记为僵尸任务'),
                    finished_at = now(), next_retry_at = NULL, updated_at = now()
                WHERE task_id = %s AND status IN ('queued', 'running', 'cancelling')
                RETURNING t.*, """
                + _dependency_ids("t")
                + """ AS depends_on_definition_ids
                """,
                (task_id,),
            )
            row = cur.fetchone()
        if row is None:
            self.get(task_id)
            raise TaskConflict(f"任务 {task_id} 已结束，不能标记为僵尸")
        self.log(task_id, "warning", "人工标记为僵尸任务；未终止后台线程")
        return dict(row)

    def should_cancel(self, task_id: int) -> bool:
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT cancel_requested_at IS NOT NULL OR status = 'cancelled' "
                "FROM task_run WHERE task_id = %s",
                (task_id,),
            )
            row = cur.fetchone()
        return bool(row and row[0])

    def progress(
        self,
        task_id: int,
        current: int,
        *,
        total: int | None = None,
        message: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_run
                SET progress_current = %s,
                    progress_total = COALESCE(%s, progress_total), updated_at = now()
                WHERE task_id = %s AND status IN ('queued', 'running', 'cancelling')
                """,
                (max(0, int(current)), total, task_id),
            )
            if message:
                self._log(conn, task_id, "info", message, detail)

    def log(
        self,
        task_id: int,
        level: str,
        message: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        with self._session() as conn:
            self._log(conn, task_id, level, message, detail)

    @staticmethod
    def _log(
        conn: Connection,
        task_id: int,
        level: str,
        message: str,
        detail: Mapping[str, Any] | None,
    ) -> None:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO task_log (task_id, level, message, detail) VALUES (%s, %s, %s, %s)",
                (task_id, level, message, Jsonb(jsonable(dict(detail or {})))),
            )

    def work_items(self, task_id: int) -> list[dict[str, Any]]:
        self.get(task_id)
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM task_work_item WHERE task_id = %s ORDER BY work_item_id",
                (task_id,),
            )
            return [dict(row) for row in cur.fetchall()]

    def record_work_item(
        self,
        task_id: int,
        unit_key: str,
        channel: str,
        status: str,
        *,
        row_count: int | None = None,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO task_work_item
                  (task_id, unit_key, channel, status, row_count, result, error,
                   started_at, finished_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s,
                        CASE WHEN %s = 'running' THEN now() ELSE NULL END,
                        CASE WHEN %s IN ('succeeded', 'failed', 'skipped', 'cancelled')
                             THEN now() ELSE NULL END)
                ON CONFLICT (task_id, unit_key) DO UPDATE SET
                  channel = EXCLUDED.channel, status = EXCLUDED.status,
                  row_count = EXCLUDED.row_count, result = EXCLUDED.result,
                  error = EXCLUDED.error,
                  started_at = CASE WHEN EXCLUDED.status = 'running'
                                    THEN now() ELSE task_work_item.started_at END,
                  finished_at = EXCLUDED.finished_at, updated_at = now()
                """,
                (
                    task_id,
                    unit_key,
                    channel,
                    status,
                    row_count,
                    Jsonb(jsonable(dict(result or {}))),
                    error,
                    status,
                    status,
                ),
            )

    def copy_successful_work_items(self, task_id: int, parent_task_id: int) -> int:
        """仅继承同一重试链的成功单元，新任务仍标记为 skipped 以便审计。"""
        with self._session() as conn:
            return self._copy_successful_work_items(conn, task_id, parent_task_id)

    def _copy_successful_work_items(
        self, conn: Connection, task_id: int, parent_task_id: int
    ) -> int:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH RECURSIVE chain AS (
                  SELECT task_id, parent_task_id FROM task_run WHERE task_id = %s
                  UNION ALL
                  SELECT t.task_id, t.parent_task_id FROM task_run t
                  JOIN chain c ON t.task_id = c.parent_task_id
                ), successful AS (
                  SELECT DISTINCT ON (w.unit_key) w.*
                  FROM task_work_item w JOIN chain c ON c.task_id = w.task_id
                  WHERE w.status = 'succeeded'
                  ORDER BY w.unit_key, w.work_item_id DESC
                )
                INSERT INTO task_work_item
                  (task_id, unit_key, channel, status, row_count, result,
                   source_task_id, finished_at)
                SELECT %s, unit_key, channel, 'skipped', row_count, result, task_id, now()
                FROM successful
                ON CONFLICT (task_id, unit_key) DO NOTHING
                """,
                (parent_task_id, task_id),
            )
            copied = int(cur.rowcount)
        if copied:
            self._log(
                conn, task_id, "info", f"重试链已复制 {copied} 个成功工作单元，将幂等跳过", None
            )
        return copied

    def materialize_due_retries(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """为到期失败任务原子创建下一次自动重试，并继承链上成功工作单元。"""
        with self._session() as conn, conn.transaction():
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT * FROM task_run
                    WHERE status = 'failed' AND kind IN ('daily_ingest', 'replay_ingest')
                      AND next_retry_at IS NOT NULL AND next_retry_at <= now()
                      AND retry_attempt < auto_retry_limit
                    ORDER BY next_retry_at, task_id
                    FOR UPDATE SKIP LOCKED LIMIT %s
                    """,
                    (max(1, min(int(limit), 100)),),
                )
                parents = [dict(row) for row in cur.fetchall()]
            tasks: list[dict[str, Any]] = []
            for parent in parents:
                parent_task_id = int(parent["task_id"])
                attempt = int(parent["retry_attempt"]) + 1
                root_task_id = int(parent["retry_root_task_id"] or parent_task_id)
                occurrence_key = parent["occurrence_key"]
                if occurrence_key is not None:
                    root_occurrence = str(occurrence_key).split(":auto:", 1)[0]
                    occurrence_key = f"{root_occurrence}:auto:{attempt}"
                task = self.create(
                    name=str(parent["name"]),
                    kind=str(parent["kind"]),
                    params=parent["params"],
                    progress_total=parent["progress_total"],
                    parent_task_id=parent_task_id,
                    run_at=datetime.now(UTC),
                    idempotency_key=f"auto-retry:{root_task_id}:{attempt}",
                    definition_id=parent["definition_id"],
                    occurrence_key=occurrence_key,
                    auto_retry_limit=int(parent["auto_retry_limit"]),
                    auto_retry_interval_seconds=int(parent["auto_retry_interval_seconds"]),
                    retry_root_task_id=root_task_id,
                    retry_attempt=attempt,
                    conn=conn,
                )
                task_id = int(task["task_id"])
                self._copy_successful_work_items(conn, task_id, parent_task_id)
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE task_run SET next_retry_at = NULL, updated_at = now() "
                        "WHERE task_id = %s",
                        (parent_task_id,),
                    )
                tasks.append(task)
            return tasks

    def succeed(self, task_id: int, result: Mapping[str, Any] | None = None) -> None:
        self._finish(task_id, "succeeded", result=result)

    def fail(
        self,
        task_id: int,
        error: str,
        result: Mapping[str, Any] | None = None,
        *,
        conn: Connection | None = None,
    ) -> None:
        self._finish(task_id, "failed", result=result, error=error, conn=conn)

    def cancelled(self, task_id: int, result: Mapping[str, Any] | None = None) -> None:
        self._finish(task_id, "cancelled", result=result)

    def requeue_later(
        self,
        task_id: int,
        *,
        delay_seconds: int = 120,
        message: str | None = None,
    ) -> bool:
        """把任务放回队列并延后认领，用于让位给已在执行的前一次运行。"""
        delay = max(1, int(delay_seconds))
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_run
                SET status = 'queued', finished_at = NULL, error = NULL,
                    started_at = NULL, next_retry_at = NULL,
                    run_at = now() + %s * interval '1 second', updated_at = now()
                WHERE task_id = %s AND status = 'running'
                RETURNING task_id
                """,
                (delay, task_id),
            )
            changed = cur.fetchone() is not None
            if changed and message:
                self._log(conn, task_id, "warning", message, None)
        return changed

    def _finish(
        self,
        task_id: int,
        status: str,
        *,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
        conn: Connection | None = None,
    ) -> None:
        with self._session(conn) as session, session.cursor() as cur:
            cur.execute(
                """
                UPDATE task_run
                SET status = %s,
                    result = COALESCE(%s, result),
                    error = COALESCE(%s, error),
                    progress_current = CASE
                      WHEN %s = 'succeeded' AND progress_total IS NOT NULL
                      THEN progress_total ELSE progress_current END,
                    next_retry_at = CASE
                      WHEN %s = 'failed' AND kind IN ('daily_ingest', 'replay_ingest')
                           AND cancel_requested_at IS NULL AND retry_attempt < auto_retry_limit
                      THEN now() + auto_retry_interval_seconds * interval '1 second'
                      ELSE NULL END,
                    finished_at = now(), updated_at = now()
                WHERE task_id = %s AND status IN ('queued', 'running', 'cancelling')
                """,
                (
                    status,
                    Jsonb(jsonable(dict(result))) if result is not None else None,
                    error,
                    status,
                    status,
                    task_id,
                ),
            )
