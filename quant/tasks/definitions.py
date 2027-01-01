"""持久任务配置、目标日期解析与周期执行记录物化。"""

from __future__ import annotations

import calendar as month_calendar
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.connection import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from quant.core.db import connect, require_row
from quant.core.jsonutil import jsonable
from quant.data.calendar import resolve_trade_date
from quant.pipeline.daily import normalize_fund_flow_backfill_days
from quant.tasks.ingest import normalize_ingest_params
from quant.tasks.replay import normalize_replay_params
from quant.tasks.service import TASK_KINDS, TaskConflict, TaskService

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEDULE_TYPES = ("now", "once", "daily", "weekly", "monthly")
PERIODIC_SCHEDULES = ("daily", "weekly", "monthly")
DATE_RULES = ("trading_day", "calendar_day", "workday", "fixed")
UNSET = object()


class TaskDefinitionService:
    def __init__(
        self,
        task_service: TaskService,
        *,
        connect_fn: Callable[[], Connection] = connect,
    ) -> None:
        self.tasks = task_service
        self._connect = connect_fn

    @contextmanager
    def _session(self, conn: Connection | None = None) -> Iterator[Connection]:
        if conn is not None:
            yield conn
            return
        owned = self._connect()
        try:
            with owned.transaction():
                yield owned
        finally:
            owned.close()

    def create(
        self,
        *,
        name: str,
        kind: str,
        params: Mapping[str, Any],
        schedule_type: str,
        run_at: datetime | None = None,
        schedule_time: time | None = None,
        date_offset: int | None = None,
        date_rule: str = "trading_day",
        fixed_date: date | None = None,
        weekdays: Sequence[int] | None = None,
        month_day: int | None = None,
        auto_retry_limit: int | None = None,
        auto_retry_interval_seconds: int = 300,
        depends_on_definition_ids: Sequence[int] | None = None,
        daily_time: time | None = None,
        trade_date_offset: int | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        clean_name = _validate_name(name)
        if kind not in TASK_KINDS:
            raise ValueError(f"未知任务模板 {kind!r}")
        schedule_time = schedule_time or daily_time
        offset = date_offset if date_offset is not None else (trade_date_offset or 0)
        retry_limit = auto_retry_limit
        if retry_limit is None:
            retry_limit = 3 if kind == "daily_ingest" else 0
        rule = _validate_schedule(
            kind=kind,
            schedule_type=schedule_type,
            run_at=run_at,
            schedule_time=schedule_time,
            date_offset=offset,
            date_rule=date_rule,
            fixed_date=fixed_date,
            weekdays=weekdays,
            month_day=month_day,
            auto_retry_limit=retry_limit,
            auto_retry_interval_seconds=auto_retry_interval_seconds,
        )
        clean_params = dict(params)
        if kind in ("daily_ingest", "replay_ingest") and schedule_type in PERIODIC_SCHEDULES:
            clean_params.setdefault("backfill_days", 30)

        now = datetime.now(UTC)
        next_run_at = _initial_next_run(
            schedule_type=schedule_type,
            run_at=run_at,
            schedule_time=schedule_time,
            weekdays=rule["weekdays"],
            month_day=rule["month_day"],
            now=now,
        )
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            dependency_ids = _validate_dependencies(
                conn,
                depends_on_definition_ids or (),
            )
            cur.execute(
                """
                INSERT INTO task_definition
                  (name, kind, params, schedule_type, run_at, schedule_time,
                   date_offset, date_rule, fixed_date, weekdays, month_day,
                   auto_retry_limit, auto_retry_interval_seconds, next_run_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    clean_name,
                    kind,
                    Jsonb(jsonable(clean_params)),
                    schedule_type,
                    run_at if schedule_type == "once" else None,
                    schedule_time if schedule_type in PERIODIC_SCHEDULES else None,
                    offset,
                    date_rule,
                    fixed_date if date_rule == "fixed" else None,
                    Jsonb(rule["weekdays"]),
                    rule["month_day"],
                    retry_limit,
                    int(auto_retry_interval_seconds),
                    next_run_at,
                ),
            )
            definition = dict(require_row(cur.fetchone()))
            definition_id = int(definition["definition_id"])
            _replace_dependencies(conn, definition_id, dependency_ids)
            tasks: list[dict[str, Any]] = []
            if schedule_type == "now":
                task = self._materialize(conn, definition, occurrence_key="initial")
                if task is not None:
                    tasks.append(task)
            return self._get(conn, definition_id), tasks

    def list(self, *, limit: int = 200) -> list[dict[str, Any]]:
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT d.*,
                       COALESCE((
                         SELECT array_agg(
                           dep.dependency_definition_id ORDER BY dep.dependency_definition_id
                         )
                         FROM task_definition_dependency dep
                         WHERE dep.definition_id = d.definition_id
                       ), '{}'::bigint[]) AS depends_on_definition_ids,
                       latest.task_id AS latest_task_id,
                       latest.status AS latest_task_status,
                       latest.run_at AS latest_task_run_at,
                       latest.finished_at AS latest_task_finished_at
                FROM task_definition d
                LEFT JOIN LATERAL (
                  SELECT task_id, status, run_at, finished_at FROM task_run
                  WHERE definition_id = d.definition_id ORDER BY task_id DESC LIMIT 1
                ) latest ON true
                ORDER BY d.definition_id DESC LIMIT %s
                """,
                (max(1, min(int(limit), 500)),),
            )
            return [dict(row) for row in cur.fetchall()]

    def get(self, definition_id: int) -> dict[str, Any]:
        with self._session() as conn:
            return self._get(conn, definition_id)

    @staticmethod
    def _get(conn: Connection, definition_id: int) -> dict[str, Any]:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT d.*,
                       COALESCE((
                         SELECT array_agg(
                           dep.dependency_definition_id ORDER BY dep.dependency_definition_id
                         )
                         FROM task_definition_dependency dep
                         WHERE dep.definition_id = d.definition_id
                       ), '{}'::bigint[]) AS depends_on_definition_ids
                FROM task_definition d WHERE d.definition_id = %s
                """,
                (definition_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise ValueError(f"任务配置 {definition_id} 不存在")
        return dict(row)

    def update(
        self,
        definition_id: int,
        *,
        name: str | None = None,
        params: Mapping[str, Any] | None = None,
        schedule_type: str | None = None,
        run_at: datetime | None = None,
        schedule_time: time | None = None,
        date_offset: int | None = None,
        date_rule: str | None = None,
        fixed_date: date | None = None,
        weekdays: Sequence[int] | None = None,
        month_day: int | None = None,
        enabled: bool | None = None,
        auto_retry_limit: int | None = None,
        auto_retry_interval_seconds: int | None = None,
        depends_on_definition_ids: Any = UNSET,
        daily_time: time | None = None,
        trade_date_offset: int | None = None,
    ) -> dict[str, Any]:
        """更新未来执行配置；既有 task_run 的参数和重试快照保持不变。"""
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM task_definition WHERE definition_id = %s FOR UPDATE",
                (definition_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"任务配置 {definition_id} 不存在")
            current = dict(row)
            kind = str(current["kind"])
            new_schedule = schedule_type or str(current["schedule_type"])
            new_run_at = run_at or cast(datetime | None, current["run_at"])
            new_time = schedule_time or daily_time or cast(time | None, current["schedule_time"])
            new_offset = date_offset
            if new_offset is None:
                new_offset = trade_date_offset
            if new_offset is None:
                new_offset = int(current["date_offset"])
            new_rule = date_rule or str(current["date_rule"])
            new_fixed = fixed_date or cast(date | None, current["fixed_date"])
            new_weekdays = (
                list(weekdays) if weekdays is not None else list(current["weekdays"] or [])
            )
            new_month_day = month_day if month_day is not None else current["month_day"]
            new_enabled = bool(current["enabled"] if enabled is None else enabled)
            retry_limit = (
                int(current["auto_retry_limit"])
                if auto_retry_limit is None
                else int(auto_retry_limit)
            )
            retry_interval = (
                int(current["auto_retry_interval_seconds"])
                if auto_retry_interval_seconds is None
                else int(auto_retry_interval_seconds)
            )
            validated = _validate_schedule(
                kind=kind,
                schedule_type=new_schedule,
                run_at=new_run_at,
                schedule_time=new_time,
                date_offset=new_offset,
                date_rule=new_rule,
                fixed_date=new_fixed,
                weekdays=new_weekdays,
                month_day=new_month_day,
                auto_retry_limit=retry_limit,
                auto_retry_interval_seconds=retry_interval,
                require_future_once=bool(run_at is not None or enabled is True),
            )
            clean_params = dict(current["params"] or {}) if params is None else dict(params)
            if kind in ("daily_ingest", "replay_ingest") and new_schedule in PERIODIC_SCHEDULES:
                clean_params.setdefault("backfill_days", 30)
            dependency_ids = None
            if depends_on_definition_ids is not UNSET:
                dependency_ids = _validate_dependencies(
                    conn,
                    depends_on_definition_ids or (),
                    definition_id=definition_id,
                )
            clean_name = _validate_name(name) if name is not None else str(current["name"])

            scheduling_changed = depends_on_definition_ids is not UNSET or any(
                value is not None
                for value in (
                    name,
                    params,
                    schedule_type,
                    run_at,
                    schedule_time,
                    daily_time,
                    date_offset,
                    trade_date_offset,
                    date_rule,
                    fixed_date,
                    weekdays,
                    month_day,
                    auto_retry_limit,
                    auto_retry_interval_seconds,
                )
            )
            next_run_at = cast(datetime | None, current["next_run_at"])
            if new_schedule in PERIODIC_SCHEDULES:
                if new_enabled and (scheduling_changed or enabled is True):
                    next_run_at = _next_occurrence(
                        new_schedule,
                        cast(time, new_time),
                        datetime.now(UTC),
                        weekdays=validated["weekdays"],
                        month_day=validated["month_day"],
                    )
                elif not new_enabled:
                    next_run_at = None
            elif new_schedule == "once":
                next_run_at = new_run_at if new_enabled else None
            else:
                next_run_at = None

            cur.execute(
                """
                UPDATE task_definition SET
                  name = %s, params = %s, schedule_type = %s, run_at = %s,
                  schedule_time = %s, date_offset = %s, date_rule = %s,
                  fixed_date = %s, weekdays = %s, month_day = %s,
                  auto_retry_limit = %s, auto_retry_interval_seconds = %s,
                  enabled = %s, next_run_at = %s,
                  last_error = NULL, updated_at = now()
                WHERE definition_id = %s
                """,
                (
                    clean_name,
                    Jsonb(jsonable(clean_params)),
                    new_schedule,
                    new_run_at if new_schedule == "once" else None,
                    new_time if new_schedule in PERIODIC_SCHEDULES else None,
                    new_offset,
                    new_rule,
                    new_fixed if new_rule == "fixed" else None,
                    Jsonb(validated["weekdays"]),
                    validated["month_day"],
                    retry_limit,
                    retry_interval,
                    new_enabled,
                    next_run_at,
                    definition_id,
                ),
            )
            if dependency_ids is not None:
                _replace_dependencies(conn, definition_id, dependency_ids)
            return self._get(conn, definition_id)

    def delete(self, definition_id: int) -> None:
        """删除配置并保留历史执行；活动任务须先取消，避免脱离配置继续运行。"""
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT definition_id FROM task_definition WHERE definition_id = %s FOR UPDATE",
                (definition_id,),
            )
            if cur.fetchone() is None:
                raise ValueError(f"任务配置 {definition_id} 不存在")
            if _dependency_in_use(conn, definition_id):
                raise TaskConflict("该配置仍被其他配置或活动任务依赖，请先解除依赖")
            cur.execute(
                "SELECT count(*) FROM task_run WHERE definition_id = %s "
                "AND status IN ('queued', 'running', 'cancelling')",
                (definition_id,),
            )
            active = cur.fetchone()
            if active and int(active[0]) > 0:
                raise TaskConflict("该配置仍有排队或运行中的任务，请先取消后再删除")
            cur.execute(
                "UPDATE task_run SET definition_id = NULL WHERE definition_id = %s",
                (definition_id,),
            )
            cur.execute("DELETE FROM task_definition WHERE definition_id = %s", (definition_id,))

    def set_enabled(self, definition_id: int, enabled: bool) -> dict[str, Any]:
        return self.update(definition_id, enabled=enabled)

    def run_now(self, definition_id: int, *, target_date: date | None = None) -> dict[str, Any]:
        """额外执行一次；可选日期仅覆盖本次，不推进正常计划。"""
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT * FROM task_definition WHERE definition_id = %s FOR UPDATE",
                (definition_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"任务配置 {definition_id} 不存在")
            task = self._materialize(
                conn,
                dict(row),
                occurrence_key=f"manual:{row['schedule_type']}:{uuid4().hex}",
                manual=True,
                target_override=target_date,
            )
            if task is None:
                raise ValueError("未生成执行记录")
            return task

    def materialize_due(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """原子认领到点槽位；闭市日也生成 occurrence，由目标规则归一到交易日。"""
        with self._session() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT * FROM task_definition
                WHERE enabled AND next_run_at IS NOT NULL AND next_run_at <= now()
                ORDER BY next_run_at, definition_id
                FOR UPDATE SKIP LOCKED LIMIT %s
                """,
                (max(1, min(int(limit), 100)),),
            )
            definitions = [dict(row) for row in cur.fetchall()]
            tasks: list[dict[str, Any]] = []
            for definition in definitions:
                schedule_type = str(definition["schedule_type"])
                planned = cast(datetime, definition["next_run_at"])
                occurrence = (
                    f"{schedule_type}:{_local_date(planned).isoformat()}"
                    if schedule_type in PERIODIC_SCHEDULES
                    else f"once:{planned.isoformat()}"
                )
                task = self._materialize(conn, definition, occurrence_key=occurrence)
                if task is not None:
                    tasks.append(task)
            return tasks

    def _materialize(
        self,
        conn: Connection,
        definition: dict[str, Any],
        *,
        occurrence_key: str,
        manual: bool = False,
        target_override: date | None = None,
    ) -> dict[str, Any] | None:
        definition_id = int(definition["definition_id"])
        schedule_type = str(definition["schedule_type"])
        planned = (
            datetime.now(UTC)
            if manual or schedule_type == "now"
            else cast(datetime, definition["next_run_at"])
        )
        target: date | None = None
        error: str | None = None
        params = dict(definition["params"] or {})
        periodic = schedule_type in PERIODIC_SCHEDULES
        if target_override is not None and definition["kind"] in (
            "strategy_backtest",
            "ai_research_trial",
        ):
            raise ValueError("回测/研究试验使用固定区间，不支持指定目标交易日")
        if periodic or target_override is not None:
            anchor = _local_date(planned)
            try:
                target = target_override or _resolve_date_rule(
                    conn,
                    anchor,
                    str(definition["date_rule"]),
                    int(definition["date_offset"]),
                    cast(date | None, definition["fixed_date"]),
                )
                if definition["kind"] == "daily_ingest":
                    params.update(start=target.isoformat(), end=target.isoformat())
                elif definition["kind"] == "replay_ingest":
                    params.update(start=target.isoformat(), end=target.isoformat())
                    normalized = normalize_replay_params(params)
                    params.update(normalized)
                    params["start"] = _replay_earliest_missing(
                        conn,
                        target,
                        normalized["backfill_days"],
                        normalized["channels"],
                    ).isoformat()
                else:
                    params["trade_date"] = target.isoformat()
            except ValueError as exc:
                error = str(exc)

        task_name = str(definition["name"])
        if target is not None:
            task_name = f"{task_name} · {target.isoformat()}"[:160]
        if error is None:
            try:
                params = _normalized_params(str(definition["kind"]), params)
            except ValueError as exc:
                error = str(exc)

        task = self.tasks.create(
            name=task_name,
            kind=str(definition["kind"]),
            params=params,
            progress_total=_progress_total(str(definition["kind"]), params),
            run_at=planned,
            definition_id=definition_id,
            depends_on_definition_ids=_definition_dependencies(conn, definition_id),
            occurrence_key=occurrence_key,
            auto_retry_limit=int(definition["auto_retry_limit"]),
            auto_retry_interval_seconds=int(definition["auto_retry_interval_seconds"]),
            conn=conn,
        )
        if error is not None:
            self.tasks.fail(int(task["task_id"]), error, conn=conn)
            task.update(status="failed", error=error)
        if manual:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE task_definition SET last_error = %s, updated_at = now() "
                    "WHERE definition_id = %s",
                    (error, definition_id),
                )
        else:
            self._advance(conn, definition, planned, error)
        return task

    @staticmethod
    def _advance(
        conn: Connection,
        definition: Mapping[str, Any],
        planned: datetime,
        error: str | None,
    ) -> None:
        schedule_type = str(definition["schedule_type"])
        if schedule_type in PERIODIC_SCHEDULES:
            next_run_at = _next_occurrence(
                schedule_type,
                cast(time, definition["schedule_time"]),
                planned,
                minimum_day=_local_date(planned) + timedelta(days=1),
                weekdays=list(definition["weekdays"] or []),
                month_day=definition["month_day"],
            )
            enabled = True
        else:
            next_run_at = None
            enabled = schedule_type == "now"
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE task_definition SET next_run_at = %s, enabled = %s,
                       last_error = %s, updated_at = now()
                WHERE definition_id = %s
                """,
                (next_run_at, enabled, error, definition["definition_id"]),
            )


def _validate_dependencies(
    conn: Connection,
    depends_on_definition_ids: Sequence[int],
    *,
    definition_id: int | None = None,
) -> list[int]:
    dependency_ids = sorted({int(value) for value in depends_on_definition_ids})
    if not dependency_ids:
        return []
    if definition_id is not None and definition_id in dependency_ids:
        raise ValueError("任务配置不能依赖自身")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT definition_id FROM task_definition WHERE definition_id = ANY(%s::bigint[])",
            (dependency_ids,),
        )
        existing = {int(row[0]) for row in cur.fetchall()}
        missing = sorted(set(dependency_ids) - existing)
        if missing:
            raise ValueError(f"前置任务配置 {missing[0]} 不存在")
        if definition_id is not None:
            cur.execute(
                """
                WITH RECURSIVE reachable(dependency_definition_id) AS (
                  SELECT dependency_definition_id FROM task_definition_dependency
                  WHERE definition_id = ANY(%s::bigint[])
                  UNION
                  SELECT dep.dependency_definition_id FROM task_definition_dependency dep
                  JOIN reachable r ON dep.definition_id = r.dependency_definition_id
                )
                SELECT 1 FROM reachable WHERE dependency_definition_id = %s LIMIT 1
                """,
                (dependency_ids, definition_id),
            )
            if cur.fetchone() is not None:
                raise ValueError("任务配置依赖不能形成循环")
    return dependency_ids


def _definition_dependencies(conn: Connection, definition_id: int) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT dependency_definition_id FROM task_definition_dependency "
            "WHERE definition_id = %s ORDER BY dependency_definition_id",
            (definition_id,),
        )
        return [int(row[0]) for row in cur.fetchall()]


def _replace_dependencies(
    conn: Connection, definition_id: int, dependency_ids: Sequence[int]
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM task_definition_dependency WHERE definition_id = %s", (definition_id,)
        )
        cur.executemany(
            "INSERT INTO task_definition_dependency (definition_id, dependency_definition_id) "
            "VALUES (%s, %s)",
            [(definition_id, dependency_id) for dependency_id in dependency_ids],
        )


def _dependency_in_use(conn: Connection, definition_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM task_definition_dependency WHERE dependency_definition_id = %s LIMIT 1",
            (definition_id,),
        )
        if cur.fetchone() is not None:
            return True
        cur.execute(
            "SELECT 1 FROM task_run_dependency rd "
            "JOIN task_run t ON t.task_id = rd.task_id "
            "WHERE rd.dependency_definition_id = %s "
            "AND t.status IN ('queued', 'running', 'cancelling') LIMIT 1",
            (definition_id,),
        )
        return cur.fetchone() is not None


def _validate_name(name: str) -> str:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("任务名称不能为空")
    if len(clean_name) > 160:
        raise ValueError("任务名称不能超过 160 个字符")
    return clean_name


def _validate_schedule(
    *,
    kind: str,
    schedule_type: str,
    run_at: datetime | None,
    schedule_time: time | None,
    date_offset: int,
    date_rule: str,
    fixed_date: date | None,
    weekdays: Sequence[int] | None,
    month_day: int | None,
    auto_retry_limit: int,
    auto_retry_interval_seconds: int,
    require_future_once: bool = True,
) -> dict[str, Any]:
    if schedule_type not in SCHEDULE_TYPES:
        raise ValueError(f"未知执行方式 {schedule_type!r}")
    if kind in ("strategy_backtest", "ai_research_trial") and schedule_type not in (
        "now",
        "once",
    ):
        raise ValueError("回测/研究试验使用固定区间，仅支持立即或一次性定时执行")
    if not -30 <= int(date_offset) <= 30:
        raise ValueError("日期偏移须在 -30 到 30 之间")
    if date_rule not in DATE_RULES:
        raise ValueError(f"未知目标日期规则 {date_rule!r}")
    if date_rule == "fixed" and fixed_date is None:
        raise ValueError("固定日期规则必须提供 fixed_date")
    if not 0 <= int(auto_retry_limit) <= 20:
        raise ValueError("自动重试次数须在 0 到 20 之间")
    if not 0 <= int(auto_retry_interval_seconds) <= 86400:
        raise ValueError("自动重试间隔须在 0 到 86400 秒之间")
    if schedule_type == "once":
        if run_at is None or run_at.tzinfo is None:
            raise ValueError("单次定时必须提供带时区的执行时间")
        if require_future_once and run_at.astimezone(UTC) <= datetime.now(UTC):
            raise ValueError("计划执行时间必须晚于当前时间")
    clean_weekdays = sorted(set(int(day) for day in (weekdays or [1])))
    if schedule_type == "weekly" and (
        not weekdays or any(day < 1 or day > 7 for day in clean_weekdays)
    ):
        raise ValueError("每周执行至少选择一个有效的 ISO 星期（1～7）")
    if schedule_type in PERIODIC_SCHEDULES and schedule_time is None:
        raise ValueError("周期执行必须提供执行时刻")
    clean_month_day = int(month_day or 1)
    if schedule_type == "monthly" and clean_month_day != -1 and not 1 <= clean_month_day <= 31:
        raise ValueError("每月执行日期须为 1～31，或 -1 表示月末")
    return {"weekdays": clean_weekdays, "month_day": clean_month_day}


def _initial_next_run(
    *,
    schedule_type: str,
    run_at: datetime | None,
    schedule_time: time | None,
    weekdays: Sequence[int],
    month_day: int,
    now: datetime,
) -> datetime | None:
    if schedule_type == "once":
        return run_at
    if schedule_type in PERIODIC_SCHEDULES:
        return _next_occurrence(
            schedule_type,
            cast(time, schedule_time),
            now,
            weekdays=weekdays,
            month_day=month_day,
        )
    return now


def _normalized_params(kind: str, params: Mapping[str, Any]) -> dict[str, Any]:
    if kind == "daily_ingest":
        return normalize_ingest_params(params)
    if kind == "replay_ingest":
        return normalize_replay_params(params)
    if kind == "daily_pipeline":
        try:
            date.fromisoformat(str(params["trade_date"]))
        except (KeyError, ValueError) as exc:
            raise ValueError("日终链路必须提供 YYYY-MM-DD 格式的 trade_date") from exc
        if params.get("mode", "manual") not in ("manual", "scheduled"):
            raise ValueError("日终链路 mode 仅支持 manual/scheduled")
        normalized = dict(params)
        normalized["fund_flow_backfill_days"] = normalize_fund_flow_backfill_days(
            params.get("fund_flow_backfill_days", 0)
        )
        return normalized
    if kind == "ai_research_trial":
        try:
            campaign_id = int(params["campaign_id"])
            generation_id = int(params["generation_id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("研究试验必须提供 campaign_id 与 generation_id") from exc
        raw_ids = params.get("trial_ids")
        if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
            raise ValueError("研究试验必须提供非空 trial_ids")
        try:
            trial_ids = sorted({int(value) for value in raw_ids})
        except (TypeError, ValueError) as exc:
            raise ValueError("trial_ids 必须是整数列表") from exc
        if campaign_id <= 0 or generation_id <= 0 or any(value <= 0 for value in trial_ids):
            raise ValueError("campaign_id/generation_id/trial_ids 必须为正整数")
        return {
            "campaign_id": campaign_id,
            "generation_id": generation_id,
            "trial_ids": trial_ids,
            "rebalance": str(params.get("rebalance") or "monthly"),
        }
    return dict(params)


def _progress_total(kind: str, params: Mapping[str, Any]) -> int | None:
    if kind == "strategy_backtest":
        return 1
    if kind == "ai_research_trial":
        return len(params.get("trial_ids") or []) or None
    if kind == "daily_ingest" and not params.get("all_market"):
        return len(params.get("symbols") or [])
    return None


def _resolve_date_rule(
    conn: Connection,
    anchor: date,
    rule: str,
    offset: int,
    fixed_date: date | None,
) -> date:
    if rule == "fixed":
        if fixed_date is None:
            raise ValueError("固定日期规则缺少 fixed_date")
        return fixed_date
    if rule == "trading_day":
        return resolve_trade_date(conn, anchor, offset)
    if rule == "calendar_day":
        return anchor + timedelta(days=offset)
    if rule == "workday":
        base = anchor
        if base.weekday() == 5:
            base -= timedelta(days=1)
        elif base.weekday() == 6:
            base -= timedelta(days=2)
        direction = 1 if offset >= 0 else -1
        remaining = abs(offset)
        while remaining:
            base += timedelta(days=direction)
            if base.weekday() < 5:
                remaining -= 1
        return base
    raise ValueError(f"未知目标日期规则 {rule!r}")


def _local_date(value: datetime) -> date:
    return value.astimezone(SHANGHAI).date()


def _replay_earliest_missing(
    conn: Connection,
    target: date,
    backfill_days: int,
    channels: Sequence[str],
) -> date:
    """复盘周期任务：在 backfill 窗口内只回补缺失的交易日。

    返回窗口内最早有任一渠道缺失的交易日；若全部已覆盖，则只处理 target 当天。
    """
    if backfill_days <= 0:
        return target
    start = target - timedelta(days=backfill_days)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cal_date FROM trade_calendar "
            "WHERE is_open AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (start, target),
        )
        open_days = [row[0] for row in cur.fetchall()]
        if not open_days:
            return start
        cur.execute(
            "SELECT trade_date, channel FROM alt_data_coverage "
            "WHERE trade_date = ANY(%s) AND channel = ANY(%s)",
            (open_days, list(channels)),
        )
        covered = {(row[0], row[1]) for row in cur.fetchall()}
    for day in open_days:
        if any((day, channel) not in covered for channel in channels):
            return day
    return target


def _next_occurrence(
    schedule_type: str,
    schedule_time: time,
    after: datetime,
    *,
    minimum_day: date | None = None,
    weekdays: Sequence[int] | None = None,
    month_day: int | None = None,
) -> datetime:
    local_after = after.astimezone(SHANGHAI)
    first_day = max(local_after.date(), minimum_day or local_after.date())
    if schedule_type == "daily":
        for delta in range(0, 3700):
            day = first_day + timedelta(days=delta)
            candidate = datetime.combine(day, schedule_time, tzinfo=SHANGHAI)
            if candidate > local_after and day >= first_day:
                return candidate.astimezone(UTC)
    elif schedule_type == "weekly":
        allowed = set(weekdays or [])
        for delta in range(0, 3700):
            day = first_day + timedelta(days=delta)
            if day.isoweekday() not in allowed:
                continue
            candidate = datetime.combine(day, schedule_time, tzinfo=SHANGHAI)
            if candidate > local_after and day >= first_day:
                return candidate.astimezone(UTC)
    elif schedule_type == "monthly":
        year, month = first_day.year, first_day.month
        for _ in range(240):
            last_day = month_calendar.monthrange(year, month)[1]
            day_number = last_day if month_day == -1 else int(month_day or 1)
            if day_number <= last_day:
                day = date(year, month, day_number)
                candidate = datetime.combine(day, schedule_time, tzinfo=SHANGHAI)
                if day >= first_day and candidate > local_after:
                    return candidate.astimezone(UTC)
            month += 1
            if month == 13:
                year, month = year + 1, 1
    raise ValueError(f"无法计算 {schedule_type} 的下一次执行时间")


def _next_daily(
    daily_time: time,
    after: datetime,
    *,
    minimum_day: date | None = None,
) -> datetime:
    """保留给既有调用方；新代码使用 _next_occurrence。"""
    return _next_occurrence("daily", daily_time, after, minimum_day=minimum_day)


def _resolve_target(conn: Connection, anchor: date, offset: int) -> date:
    """兼容旧测试和调用：T 为 anchor 当日或之前最近开市日。"""
    return resolve_trade_date(conn, anchor, offset)
