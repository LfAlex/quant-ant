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
    STATUS_FAILED,
    STATUS_RUNNING,
    DailyPipeline,
    PipelineResult,
    PipelineSettings,
)
from quant.pipeline.notify import DingTalkNotifier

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
    ) -> None:
        self._connect = connect_fn
        self._runner = runner
        self.data_dir = data_dir
        self.lock_key = lock_key
        self._threads: dict[int, threading.Thread] = {}

    # ---- 触发 ----

    def start(
        self,
        trade_date: date,
        *,
        mode: str = "manual",
        force: bool = False,
    ) -> dict[str, Any]:
        if mode not in MODES:
            raise PipelineStartError(f"未知 mode {mode!r}，可选：{list(MODES)}")
        conn = self._connect()
        try:
            if not force and not is_trading_day(conn, trade_date):
                raise NonTradingDay(f"{trade_date} 不是交易日（trade_calendar 未开市或缺该日期）")
            if not _try_lock(conn, self.lock_key):
                raise RunInProgress("已有日终运行在执行（advisory lock 被占用）")
            run_id = _create_run(conn, trade_date, mode)
            conn.commit()
        except Exception:
            _safe_unlock(conn, self.lock_key)
            conn.close()
            raise

        thread = threading.Thread(
            target=self._execute,
            args=(conn, run_id, trade_date, mode),
            name=f"pipeline-run-{run_id}",
            daemon=True,
        )
        self._threads[run_id] = thread
        thread.start()
        return jsonable(
            {"run_id": run_id, "trade_date": trade_date, "mode": mode, "status": STATUS_RUNNING}
        )

    def wait_for(self, run_id: int, timeout: float = DEFAULT_WAIT_SECONDS) -> bool:
        """测试/脚本等待后台线程结束；超时返回 False（不杀线程）。"""
        thread = self._threads.get(run_id)
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    # ---- 后台执行 ----

    def _execute(self, conn: Connection, run_id: int, trade_date: date, mode: str) -> None:
        try:
            result = (
                self._runner(trade_date, mode)
                if self._runner
                else self._run_default(trade_date, mode)
            )
            if result is not None:
                _finish_run(conn, run_id, result)
                conn.commit()
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把异常丢给调用方
            logger.exception("Web 触发的日终运行 {} 异常：{}", run_id, exc)
            try:
                _fail_run(conn, run_id, f"{type(exc).__name__}: {exc}")
                conn.commit()
            except Exception:  # noqa: BLE001 - 连失败都写不进去时只能留日志
                logger.exception("运行 {} 的 failed 状态写入失败", run_id)
        finally:
            _safe_unlock(conn, self.lock_key)
            conn.close()
            self._threads.pop(run_id, None)

    def _run_default(self, trade_date: date, mode: str) -> PipelineResult:
        settings = get_settings()
        pipeline_settings = PipelineSettings(
            alert_webhook_url=settings.dingtalk_webhook_url,
            strategy_webhooks=settings.strategy_webhooks,
        )
        conn = self._connect()
        try:
            from quant.notify import build_router

            router = build_router(settings, conn=conn)
            backend = DefaultBackend(
                conn,
                Path(self.data_dir or settings.data_dir),
                pipeline_settings,
                notify_router=router,
            )
            pipeline = DailyPipeline(
                backend,
                pipeline_settings,
                conn=conn,
                notifier=DingTalkNotifier(),
                notify_router=router,
                log_dir=Path("logs") / "pipeline",
            )
            result = pipeline.run(trade_date, mode=mode)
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
