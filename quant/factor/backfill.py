"""因子历史回填的任务执行器（票 111）。

`run_backfill` 只接受一个 `compute(name, version, start, end) -> DataFrame`；
这里把版本定义（`factor_version.spec`）与管线行情面板接起来，按版本而不是
注册表当前指针计算，避免回填的是新定义却记在旧版本名下。

任务参数：`{"job_id": <factor_backfill_job.job_id>}`。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.factor.engine import LocalFactorEngine, bar_reference, mask_missing_bar
from quant.factor.preprocess import apply_preprocess
from quant.factor.registry import CATEGORY_TECH
from quant.factor.values import ComputeFn, get_backfill_job, run_backfill
from quant.factor.versions import get_factor_version
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.tasks.service import TaskService


def make_compute(conn: Connection, data_dir: Path) -> ComputeFn:
    settings = PipelineSettings()
    backend = DefaultBackend(conn, Path(data_dir), settings)
    engine = LocalFactorEngine(conn)
    lookback_setting = settings.factor_lookback_days

    def compute(factor_name: str, version: int, start: date, end: date) -> pd.DataFrame:
        pinned = get_factor_version(conn, factor_name, version, allow_staging=True)
        spec = pinned.spec
        func_name = str(spec.get("func_name") or "")
        if not func_name:
            raise ValueError(f"{factor_name} v{version} 缺少 func_name")
        lookback = max(lookback_setting, int(pinned.lookback_days or 0))
        symbols = backend._backtest_symbols(start, end)  # noqa: SLF001 - 与重算脚本同口径
        data = backend._build_factor_data(symbols, start - timedelta(days=lookback), end)  # noqa: SLF001
        if data.raw_close.empty and data.hfq_close.empty:
            raise ValueError(f"回填 {factor_name} v{version}：{start}~{end} 行情为空")
        func = engine._load_func(func_name)  # noqa: SLF001 - 复用注册表函数加载缓存
        values = func(data, dict(spec.get("params") or {}))
        if not isinstance(values, pd.DataFrame):
            raise TypeError(f"{factor_name} 因子函数应返回 DataFrame")
        if spec.get("category") == CATEGORY_TECH:
            values = mask_missing_bar(values, bar_reference(data))
        steps = list(spec.get("preprocess") or [])
        if steps:
            values = apply_preprocess(values, steps, data)
        return values

    return compute


def execute_factor_backfill(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    params: Mapping[str, Any],
) -> None:
    job_id = int(params["job_id"])
    with connect_fn() as conn:
        job = get_backfill_job(conn, job_id)
        if job is None:
            task_service.fail(task_id, f"回填作业不存在：{job_id}")
            return
        result = run_backfill(
            conn,
            job_id,
            compute=make_compute(conn, Path(data_dir)),
            data_dir=Path(data_dir),
        )
        conn.commit()
    status = str(result.get("status") or "")
    detail = {
        "job_id": job_id,
        "status": status,
        "progress_done": int(result.get("progress_done") or 0),
        "progress_total": int(result.get("progress_total") or 0),
    }
    task_service.progress(
        task_id,
        detail["progress_done"],
        total=detail["progress_total"] or None,
        message=f"回填作业 {job_id}：{status}",
        detail=detail,
    )
    if status == "done":
        task_service.succeed(task_id, detail)
    elif status == "cancelled":
        task_service.cancelled(task_id, detail)
    elif status == "paused":
        task_service.requeue_later(task_id, delay_seconds=600, message="回填已暂停，10 分钟后复查")
    else:
        task_service.fail(task_id, f"回填作业状态异常：{status or 'unknown'}")


__all__ = ["execute_factor_backfill", "make_compute"]
