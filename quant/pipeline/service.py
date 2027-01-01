"""Web 端触发日终链路（票 63）：advisory lock + 后台线程 + 状态回读。

链路本身沿用 `DailyPipeline`，这里只解决三件事：

1. **同一时刻只允许一个运行**：`pg_try_advisory_lock` 抢 session 级锁，抢不到立刻 409，
   不排队、不阻塞请求线程。锁跟随后台线程自建的连接，线程结束显式释放。
2. **请求线程不被链路拖住**：先在请求线程里把 `pipeline_run` 行写成 `running` 并拿到
   `run_id` 返回给前端，再起 daemon 线程执行；线程自己 `connect()`（psycopg 连接不跨线程）。
3. **异常不能让行永远 `running`**：线程内任何异常都落 `failed` + 错误文本。服务重启后残留的
   `running` 行由 `abandon` 人工收口（不杀进程、不猜状态）。

与 CLI（`scripts/run_pipeline.py`）的差别：这里不提供 `--force` 之外的参数面，且不推送成功
摘要（`notify_on_success=False`），避免 Web 误触时重复打扰。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.core.db import connect
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import (
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_RUNNING,
    STEP_NAMES,
    DailyPipeline,
    PipelineResult,
    PipelineSettings,
    StepResult,
    normalize_fund_flow_backfill_days,
)
from quant.pipeline.notify import DingTalkNotifier
from quant.tasks.service import TaskConflict, TaskService

# 常量取 "qpln" 的 ASCII；只在本应用内约定，不与事件回补等其它锁冲突
LOCK_KEY = 0x71706C6E
MODES = ("manual", "scheduled")
DEFAULT_WAIT_SECONDS = 30.0

Runner = Callable[[date, str], PipelineResult | None]


class PipelineStartError(Exception):
    """触发被拒（映射到 409）。"""


class NonTradingDay(PipelineStartError):
    pass


class RunInProgress(PipelineStartError):
    pass


def is_trading_day(conn: Connection, day: date) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT is_open FROM trade_calendar WHERE cal_date = %s", (day,))
        row = cur.fetchone()
    return bool(row[0]) if row is not None else False


class PipelineRunService:
    """把「触发 → 后台执行 → 状态可查」串起来，供 FastAPI 路由与测试注入。"""

    def __init__(
        self,
        *,
        connect_fn: Callable[[], Connection] = connect,
        runner: Runner | None = None,
        data_dir: Path | str | None = None,
        lock_key: int = LOCK_KEY,
        task_service: TaskService | None = None,
    ) -> None:
        self._connect = connect_fn
        self._runner = runner
        self.data_dir = data_dir
        self.lock_key = lock_key
        self.task_service = task_service
        self._threads: dict[int, threading.Thread] = {}
        self._thread_tasks: dict[int, int] = {}
        self._cancel_events: dict[int, threading.Event] = {}

    # ---- 触发 ----

    def start(
        self,
        trade_date: date,
        *,
        mode: str = "manual",
        force: bool = False,
        fund_flow_backfill_days: int = 0,
        parent_task_id: int | None = None,
        existing_task_id: int | None = None,
    ) -> dict[str, Any]:
        if mode not in MODES:
            raise PipelineStartError(f"未知 mode {mode!r}，可选：{list(MODES)}")
        try:
            fund_flow_backfill_days = normalize_fund_flow_backfill_days(fund_flow_backfill_days)
        except ValueError as exc:
            raise PipelineStartError(str(exc)) from exc
        conn = self._connect()
        try:
            if not force and not is_trading_day(conn, trade_date):
                raise NonTradingDay(f"{trade_date} 不是交易日（trade_calendar 未开市或缺该日期）")
            if not _try_lock(conn, self.lock_key):
                raise RunInProgress("已有日终运行在执行（advisory lock 被占用）")
            run_id = _create_run(conn, trade_date, mode)
            task_id: int | None = existing_task_id
            if self.task_service is not None and self.task_service.available(conn):
                if existing_task_id is not None:
                    self.task_service.bind_source(existing_task_id, "pipeline_run", run_id)
                    self.task_service.progress(
                        existing_task_id, 0, total=len(STEP_NAMES), message="日终链路开始执行"
                    )
                else:
                    task = self.task_service.create(
                        name=f"日终链路 {trade_date}",
                        kind="daily_pipeline",
                        status="running",
                        params={
                            "trade_date": trade_date,
                            "mode": mode,
                            "force": force,
                            "fund_flow_backfill_days": fund_flow_backfill_days,
                        },
                        progress_total=len(STEP_NAMES),
                        source_type="pipeline_run",
                        source_id=None if parent_task_id is not None else run_id,
                        parent_task_id=parent_task_id,
                        conn=conn,
                    )
                    task_id = int(task["task_id"])
            conn.commit()
        except Exception:
            _safe_unlock(conn, self.lock_key)
            conn.close()
            raise

        thread = threading.Thread(
            target=self._execute,
            args=(conn, run_id, trade_date, mode, task_id, fund_flow_backfill_days),
            name=f"pipeline-run-{run_id}",
            daemon=True,
        )
        self._threads[run_id] = thread
        self._cancel_events[run_id] = threading.Event()
        if task_id is not None:
            self._thread_tasks[run_id] = task_id
        thread.start()
        payload = {
            "run_id": run_id,
            "trade_date": trade_date,
            "mode": mode,
            "status": STATUS_RUNNING,
        }
        if task_id is not None:
            payload["task_id"] = task_id
        return jsonable(payload)

    def wait_for(self, run_id: int, timeout: float = DEFAULT_WAIT_SECONDS) -> bool:
        """测试/脚本等待后台线程结束；超时返回 False（不杀线程）。"""
        thread = self._threads.get(run_id)
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ---- 后台执行 ----

    def _execute(
        self,
        conn: Connection,
        run_id: int,
        trade_date: date,
        mode: str,
        task_id: int | None,
        fund_flow_backfill_days: int = 0,
    ) -> None:
        try:
            result = (
                self._runner(trade_date, mode)
                if self._runner
                else self._run_default(trade_date, mode, task_id, fund_flow_backfill_days)
            )
            if result is not None:
                _finish_run(conn, run_id, result)
                conn.commit()
                self._sync_task_result(task_id, result)
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常丢给调用方
            logger.exception("Web 触发的日终运行 {} 异常：{}", run_id, exc)
            error = f"{type(exc).__name__}: {exc}"
            try:
                _fail_run(conn, run_id, error)
                conn.commit()
            except Exception:  # noqa: BLE001 - 连失败都写不进去时只能留日志
                logger.exception("运行 {} 的 failed 状态写入失败", run_id)
            if task_id is not None and self.task_service is not None:
                try:
                    self.task_service.fail(task_id, error)
                except Exception:  # noqa: BLE001
                    logger.exception("任务 {} 的 failed 状态写入失败", task_id)
        finally:
            _safe_unlock(conn, self.lock_key)
            conn.close()
            self._threads.pop(run_id, None)
            self._thread_tasks.pop(run_id, None)
            self._cancel_events.pop(run_id, None)

    def request_cancel(self, run_id: int) -> bool:
        """活跃运行进入 cancelling；不再伪装成已终止的 abandoned。"""
        thread = self._threads.get(run_id)
        if thread is None or not thread.is_alive():
            return False
        event = self._cancel_events.setdefault(run_id, threading.Event())
        event.set()
        task_id = self._thread_tasks.get(run_id)
        if self.task_service is not None and task_id is not None:
            self.task_service.cancel(task_id)
        return True

    def cancel_task(self, task_id: int) -> dict[str, Any]:
        if self.task_service is None:
            raise TaskConflict("任务中心不可用")
        task = self.task_service.get(task_id)
        run_id = self._active_run_for_task(task)
        if run_id is not None:
            event = self._cancel_events.setdefault(run_id, threading.Event())
            event.set()
        return self.task_service.cancel(task_id)

    def abandon_task(self, task_id: int) -> dict[str, Any]:
        if self.task_service is None:
            raise TaskConflict("任务中心不可用")
        task = self.task_service.get(task_id)
        run_id = self._active_run_for_task(task)
        if run_id is not None:
            self.request_cancel(run_id)
            return self.task_service.get(task_id)
        return self.task_service.abandon(task_id)

    def _active_run_for_task(self, task: dict[str, Any]) -> int | None:
        if task.get("kind") != "daily_pipeline" or task.get("source_type") != "pipeline_run":
            return None
        run_id = task.get("source_id")
        if run_id is None:
            return None
        thread = self._threads.get(int(run_id))
        return int(run_id) if thread is not None and thread.is_alive() else None

    def _should_cancel(self, task_id: int | None) -> bool:
        if task_id is not None:
            for run_id, mapped_task_id in self._thread_tasks.items():
                if mapped_task_id == task_id:
                    event = self._cancel_events.get(run_id)
                    if event is not None and event.is_set():
                        return True
        return bool(
            self.task_service is not None
            and task_id is not None
            and self.task_service.should_cancel(task_id)
        )

    def _sync_task_result(self, task_id: int | None, result: PipelineResult) -> None:
        if task_id is None or self.task_service is None:
            return
        payload = {"run_id": result.run_id, "status": result.status}
        try:
            if result.status == STATUS_CANCELLED:
                self.task_service.cancelled(task_id, payload)
            elif result.ok:
                self.task_service.succeed(task_id, payload)
            else:
                self.task_service.fail(task_id, result.error or "日终链路失败")
        except Exception:  # noqa: BLE001 - 统一任务状态失败不改变原运行结果
            logger.exception("任务 {} 的终态写入失败", task_id)

    def _run_default(
        self,
        trade_date: date,
        mode: str,
        task_id: int | None = None,
        fund_flow_backfill_days: int = 0,
    ) -> PipelineResult:
        settings = get_settings()
        pipeline_settings = PipelineSettings(
            alert_webhook_url=settings.dingtalk_webhook_url,
            strategy_webhooks=settings.strategy_webhooks,
            fund_flow_backfill_days=fund_flow_backfill_days,
            refresh_stock_list=True,
        )
        conn = self._connect()
        tasks = self.task_service
        daily_sync_reuse = (
            tasks.find_reusable_daily_ingest(task_id, trade_date)
            if task_id is not None and tasks is not None
            else None
        )
        if daily_sync_reuse is None and task_id is not None and tasks is not None:
            daily_sync_reuse = tasks.find_partial_daily_ingest(task_id, trade_date)
            if daily_sync_reuse is not None:
                daily_sync_reuse["partial"] = True
                tasks.copy_successful_work_items(task_id, int(daily_sync_reuse["root_task_id"]))
        alt_completed_channels: set[str] = set()
        if task_id is not None and tasks is not None:
            alt_completed_channels = {
                str(item["unit_key"]).removeprefix("alt:")
                for item in tasks.work_items(task_id)
                if str(item.get("unit_key", "")).startswith("alt:")
                and item.get("status") in {"succeeded", "skipped"}
            }
        on_ingest_progress: Callable[[str], None] | None = None
        on_alt_work_item: Callable[[str, str, int | None, str | None], None] | None = None
        if task_id is not None and tasks is not None:

            def report_ingest_progress(message: str) -> None:
                tasks.progress(task_id, 0, total=12, message=message)

            def report_alt_work_item(
                channel: str, status: str, row_count: int | None, error: str | None
            ) -> None:
                tasks.record_work_item(
                    task_id,
                    f"alt:{channel}",
                    channel,
                    status,
                    row_count=row_count,
                    error=error,
                )

            on_ingest_progress = report_ingest_progress
            on_alt_work_item = report_alt_work_item

        try:
            from quant.notify import build_router

            router = build_router(settings, conn=conn)
            backend = DefaultBackend(
                conn,
                Path(self.data_dir or settings.data_dir),
                pipeline_settings,
                notify_router=router,
                daily_sync_reuse=daily_sync_reuse,
                on_ingest_progress=on_ingest_progress,
                alt_completed_channels=alt_completed_channels,
                on_alt_work_item=on_alt_work_item,
            )

            def parallel_backend_factory() -> DefaultBackend:
                branch_conn = self._connect()
                try:
                    return DefaultBackend(
                        branch_conn,
                        Path(self.data_dir or settings.data_dir),
                        pipeline_settings,
                    )
                except Exception:
                    branch_conn.close()
                    raise

            pipeline = DailyPipeline(
                backend,
                pipeline_settings,
                conn=conn,
                notifier=DingTalkNotifier(),
                notify_router=router,
                log_dir=Path("logs") / "pipeline",
                parallel_backend_factory=parallel_backend_factory,
            )

            def should_cancel() -> bool:
                return self._should_cancel(task_id)

            on_step: Callable[[int, int, StepResult], None] | None = None
            if task_id is not None and tasks is not None:

                def report_step(current: int, total: int, step: StepResult) -> None:
                    tasks.progress(
                        task_id,
                        current,
                        total=total,
                        message=f"步骤 {step.name}：{step.status}",
                        detail=step.to_dict(),
                    )

                on_step = report_step

            result = pipeline.run(
                trade_date,
                mode=mode,
                should_cancel=should_cancel,
                on_step=on_step,
            )
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _try_lock(conn: Connection, key: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
        row = cur.fetchone()
    return bool(row and row[0])


def _safe_unlock(conn: Connection, key: int) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (key,))
        conn.commit()
    except Exception:  # noqa: BLE001 - 连接已断时锁随 session 消失
        logger.debug("advisory lock 释放失败（连接可能已断开）", exc_info=True)


def _create_run(conn: Connection, trade_date: date, mode: str) -> int:
    """先落 running 行拿到 run_id；线程里 `PostgresRunStore.start` 会对同一行再 upsert 一次。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pipeline_run
              (trade_date, data_snapshot_date, mode, status, steps, started_at, finished_at, error)
            VALUES (%s, %s, %s, %s, '[]'::jsonb, now(), NULL, NULL)
            ON CONFLICT (trade_date, data_snapshot_date) DO UPDATE SET
              mode = EXCLUDED.mode,
              status = EXCLUDED.status,
              steps = '[]'::jsonb,
              started_at = now(),
              finished_at = NULL,
              error = NULL
            RETURNING run_id
            """,
            (trade_date, trade_date, mode, STATUS_RUNNING),
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("pipeline_run 写入未返回 run_id")
    return int(row[0])


def _finish_run(conn: Connection, run_id: int, result: PipelineResult) -> None:
    payload = [step.to_dict() for step in result.steps]
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE pipeline_run
            SET status = %s, steps = %s, finished_at = now(), error = %s
            WHERE run_id = %s
            """,
            (result.status, _json(payload), result.error, run_id),
        )


def _fail_run(conn: Connection, run_id: int, error: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE pipeline_run
            SET status = %s, error = %s, finished_at = now()
            WHERE run_id = %s
            """,
            (STATUS_FAILED, error, run_id),
        )


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)


__all__ = [
    "LOCK_KEY",
    "MODES",
    "NonTradingDay",
    "PipelineRunService",
    "PipelineStartError",
    "RunInProgress",
    "is_trading_day",
]
