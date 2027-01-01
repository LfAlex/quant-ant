"""数据库驱动的轻量任务派发器；服务重启后会补发到点任务。"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from quant.tasks.definitions import TaskDefinitionService
from quant.tasks.service import TaskService

logger = logging.getLogger(__name__)
TaskHandler = Callable[[dict[str, Any]], None]

DEFAULT_CONCURRENCY = {
    "daily_ingest": 1,
    "replay_ingest": 1,
    "strategy_backtest": 2,
    "daily_pipeline": 1,
    "board_refresh": 1,
    "index_refresh": 1,
    "anchor_check": 1,
    "social_ingest": 1,
    "social_watch": 1,
    "walk_forward": 1,
    "ai_research_trial": 1,
    "factor_backfill": 1,
}


class TaskDispatcher:
    def __init__(
        self,
        task_service: TaskService,
        handlers: Mapping[str, TaskHandler],
        *,
        concurrency: Mapping[str, int] | None = None,
        poll_interval: float = 0.5,
        definition_service: TaskDefinitionService | None = None,
        stale_reaper: Callable[[], Any] | None = None,
    ) -> None:
        self.task_service = task_service
        self.definition_service = definition_service
        self.stale_reaper = stale_reaper
        self.handlers = dict(handlers)
        self.concurrency = {**DEFAULT_CONCURRENCY, **dict(concurrency or {})}
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._scheduler: threading.Thread | None = None
        self._workers: dict[int, threading.Thread] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._scheduler is not None and self._scheduler.is_alive():
            return
        self._stop.clear()
        self._scheduler = threading.Thread(
            target=self._run,
            name="task-dispatcher",
            daemon=True,
        )
        self._scheduler.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._scheduler is not None:
            self._scheduler.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def wait_for(self, task_id: int, timeout: float = 30.0) -> bool:
        with self._lock:
            worker = self._workers.get(task_id)
        if worker is None:
            return True
        worker.join(timeout)
        return not worker.is_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.dispatch_due()
            except Exception:  # noqa: BLE001 - 数据库短暂故障不能杀死派发器
                logger.exception("任务派发轮询失败")
            self._wake.wait(self.poll_interval)
            self._wake.clear()

    def dispatch_due(self) -> int:
        claimed = 0
        if self.definition_service is not None:
            self.definition_service.materialize_due()
        self.task_service.materialize_due_retries()
        if self.stale_reaper is not None:
            try:
                self.stale_reaper()
            except Exception:  # noqa: BLE001 - 回收失败不阻塞正常派发
                logger.exception("僵尸任务回收失败")
        with self._lock:
            self._workers = {
                task_id: worker for task_id, worker in self._workers.items() if worker.is_alive()
            }
        for kind, handler in self.handlers.items():
            capacity = max(0, int(self.concurrency.get(kind, 1)))
            available = max(0, capacity - self.task_service.running_count(kind))
            if available == 0:
                continue
            for task in self.task_service.claim_due(kind, limit=available):
                task_id = int(task["task_id"])
                worker = threading.Thread(
                    target=self._execute,
                    args=(task, handler),
                    name=f"task-{task_id}",
                    daemon=True,
                )
                with self._lock:
                    self._workers[task_id] = worker
                worker.start()
                claimed += 1
        return claimed

    def _execute(self, task: dict[str, Any], handler: TaskHandler) -> None:
        task_id = int(task["task_id"])
        try:
            items = self.task_service.work_items(task_id)
            if (
                task["kind"] not in {"daily_ingest", "replay_ingest"}
                and items
                and all(item["status"] in {"succeeded", "skipped"} for item in items)
            ):
                result = {
                    "skipped": len(items),
                    "executed": 0,
                    "items": [dict(item["result"] or {}) for item in items],
                }
                self.task_service.progress(task_id, len(items), total=len(items))
                self.task_service.log(
                    task_id,
                    "info",
                    f"重试链 {len(items)} 个工作单元均已成功，本次无重复执行",
                )
                self.task_service.succeed(task_id, result)
                return
            handler(task)
        except Exception as exc:  # noqa: BLE001 - 执行器未捕获的异常统一落终态
            logger.exception("任务 %s 执行失败", task_id)
            self.task_service.fail(task_id, f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._workers.pop(task_id, None)
