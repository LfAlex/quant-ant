"""任务中心「板块归属刷新」执行器（kind=board_refresh）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date

from psycopg.connection import Connection

from quant.data.boards import STEPS, refresh_boards
from quant.tasks.service import TaskService


def normalize_board_params(params: Mapping[str, object]) -> dict[str, object]:
    """params 全部可选：默认三个来源都刷，快照日期默认今天。"""
    raw_date = params.get("snap_date")
    try:
        snap_date = date.fromisoformat(str(raw_date)) if raw_date else date.today()
    except ValueError as exc:
        raise ValueError("snap_date 必须是 YYYY-MM-DD") from exc
    return {
        "snap_date": snap_date.isoformat(),
        "include_sw": bool(params.get("include_sw", True)),
        "include_em": bool(params.get("include_em", True)),
        "include_concepts": bool(params.get("include_concepts", True)),
    }


def execute_board_refresh(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    params: Mapping[str, object],
) -> None:
    try:
        normalized = normalize_board_params(params)
        snap_date = date.fromisoformat(str(normalized["snap_date"]))
        conn = connect_fn()
        try:
            summary = refresh_boards(
                conn,
                snap_date,
                include_sw=bool(normalized["include_sw"]),
                include_em=bool(normalized["include_em"]),
                include_concepts=bool(normalized["include_concepts"]),
                on_step=lambda name: task_service.progress(
                    task_id,
                    STEPS.index(name),
                    total=len(STEPS),
                    message=f"刷新 {name}",
                ),
            )
            task_service.progress(
                task_id,
                len(STEPS),
                total=len(STEPS),
                message=(
                    f"完成：申万 {summary.sw_rows} 条，东财行业 {summary.em_industry_rows} 条，"
                    f"概念 {summary.concept_rows} 条"
                ),
            )
        finally:
            conn.close()
        payload = summary.to_dict()
        if summary.failures:
            task_service.fail(
                task_id,
                f"{len(summary.failures)} 个来源失败：{summary.failures}",
                payload,
            )
        else:
            task_service.succeed(task_id, payload)
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", {})
