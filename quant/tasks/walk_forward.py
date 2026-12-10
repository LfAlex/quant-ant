"""任务中心「策略 walk-forward 复验」执行器（kind=walk_forward）。

对启用策略或指定策略做滚动训练/样本外复验；默认全部启用策略。
每个策略写一行 strategy_walk_forward，warn/fail 汇总后发站内/外部告警。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.alerts.store import AlertEvent, emit_alert
from quant.backtest.strategy_runner import REBALANCE_FREQUENCIES
from quant.backtest.walk_forward import (
    WalkForwardCancelled,
    WalkForwardSettings,
    finish_run,
    insert_run,
    run_walk_forward,
)
from quant.core.config import get_settings
from quant.core.logger import logger
from quant.notify.router import build_router
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.feasibility import latest_trade_date
from quant.strategy.store import get_strategy


def normalize_walk_forward_params(params: Mapping[str, Any] | Any) -> dict[str, Any]:
    raw_strategy = params.get("strategy_id")
    strategy_id: int | None = None
    if raw_strategy not in (None, "", 0):
        try:
            strategy_id = int(raw_strategy)
        except (TypeError, ValueError) as exc:
            raise ValueError("strategy_id 必须是正整数") from exc
        if strategy_id <= 0:
            raise ValueError("strategy_id 必须是正整数")
    all_active = bool(params.get("all_active", strategy_id is None))
    if strategy_id is not None and params.get("all_active"):
        raise ValueError("strategy_id 与 all_active 只能二选一")

    try:
        folds = int(params.get("folds", 4))
        train_months = int(params.get("train_months", 6))
        test_months = int(params.get("test_months", 3))
    except (TypeError, ValueError) as exc:
        raise ValueError("folds/train_months/test_months 必须是整数") from exc
    rebalance = str(params.get("rebalance", "monthly"))
    if rebalance not in REBALANCE_FREQUENCIES:
        raise ValueError(f"未知调仓频率 {rebalance!r}，可选 {list(REBALANCE_FREQUENCIES)}")
    # 交由 dataclass 统一校验范围
    WalkForwardSettings(
        train_months=train_months,
        test_months=test_months,
        folds=folds,
        rebalance=rebalance,
    )
    return {
        "strategy_id": strategy_id,
        "all_active": all_active,
        "folds": folds,
        "train_months": train_months,
        "test_months": test_months,
        "rebalance": rebalance,
    }


def _active_strategy_ids(conn: Connection) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id FROM strategy_config WHERE status = 'active' ORDER BY strategy_id"
        )
        return [int(row[0]) for row in cur.fetchall()]


def _emit_degrade_alert(
    conn: Connection,
    *,
    strategy_id: int,
    strategy_name: str,
    anchor: date,
    summary: Mapping[str, Any],
) -> None:
    verdict = str(summary.get("verdict") or "")
    if verdict not in ("warn", "fail"):
        return
    severity = "critical" if verdict == "fail" else "warning"
    label = "失效" if verdict == "fail" else "观察"
    reasons = [str(item) for item in summary.get("reasons") or []] or ["未见样本外优势"]
    router = build_router(get_settings(), conn=conn)
    emit_alert(
        conn,
        AlertEvent(
            kind="strategy_health",
            severity=severity,
            source="walk_forward",
            source_ref=str(strategy_id),
            trade_date=anchor,
            title=f"策略复验{label}：{strategy_name}",
            body="\n".join(reasons),
            payload={
                "strategy_id": strategy_id,
                "verdict": verdict,
                "summary": dict(summary),
            },
        ),
        dedupe_key=f"walk_forward:{strategy_id}:{verdict}:{anchor.isoformat()}",
        router=router,
    )


def _fold_progress(
    task_service: Any,
    task_id: int,
    index: int,
    total_strategies: int,
    strategy_id: int,
) -> Callable[[int, int, str], None]:
    def report(current: int, total: int, message: str) -> None:
        task_service.progress(
            task_id,
            index,
            total=total_strategies,
            message=message,
            detail={"strategy_id": strategy_id, "fold_step": current, "fold_total": total},
        )

    return report


def execute_walk_forward(
    *,
    task_service: Any,
    task_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    params: Mapping[str, Any],
) -> None:
    try:
        normalized = normalize_walk_forward_params(params)
        settings = WalkForwardSettings(
            train_months=normalized["train_months"],
            test_months=normalized["test_months"],
            folds=normalized["folds"],
            rebalance=normalized["rebalance"],
        )
        conn = connect_fn()
        try:
            strategy_ids = (
                [normalized["strategy_id"]]
                if normalized["strategy_id"] is not None
                else _active_strategy_ids(conn)
            )
            if not strategy_ids:
                raise ValueError("没有启用中的策略可复验")
            anchor = latest_trade_date(conn)
            task_service.progress(
                task_id,
                0,
                total=len(strategy_ids),
                message=f"复验 {len(strategy_ids)} 个策略，最新交易日 {anchor}",
            )
            results: dict[str, Any] = {}
            failures: dict[str, str] = {}
            for index, strategy_id in enumerate(strategy_ids):
                if task_service.should_cancel(task_id):
                    raise WalkForwardCancelled("用户取消")
                stored = get_strategy(conn, strategy_id)
                if stored is None:
                    failures[str(strategy_id)] = "策略不存在"
                    continue
                task_service.progress(
                    task_id,
                    index,
                    total=len(strategy_ids),
                    message=f"复验 {stored.name}（{index + 1}/{len(strategy_ids)}）",
                )
                wf_id = insert_run(
                    conn,
                    strategy_id=strategy_id,
                    strategy_name=stored.name,
                    params={**normalized, "anchor": anchor.isoformat()},
                    task_id=task_id,
                )
                conn.commit()
                try:
                    backend = DefaultBackend(conn, data_dir)
                    result = run_walk_forward(
                        stored,
                        backend,
                        anchor,
                        settings,
                        should_cancel=lambda: task_service.should_cancel(task_id),
                        on_progress=_fold_progress(
                            task_service,
                            task_id,
                            index,
                            len(strategy_ids),
                            strategy_id,
                        ),
                    )
                    finish_run(
                        conn,
                        wf_id,
                        status="done",
                        folds=result.folds,
                        summary=result.summary,
                    )
                    conn.commit()
                    verdict = str(result.summary.get("verdict") or "")
                    results[str(strategy_id)] = {
                        "strategy_name": stored.name,
                        "wf_id": wf_id,
                        "verdict": verdict,
                        "oos_return": result.summary.get("oos_return"),
                        "oos_sharpe": result.summary.get("oos_sharpe"),
                    }
                    task_service.record_work_item(
                        task_id,
                        f"strategy:{strategy_id}",
                        "walk_forward",
                        "succeeded",
                        row_count=len(result.folds),
                        result={"wf_id": wf_id, "verdict": verdict},
                    )
                    try:
                        _emit_degrade_alert(
                            conn,
                            strategy_id=strategy_id,
                            strategy_name=stored.name,
                            anchor=anchor,
                            summary=result.summary,
                        )
                        conn.commit()
                    except Exception as exc:  # noqa: BLE001 - 告警失败不影响复验结果
                        conn.rollback()
                        logger.warning("策略复验告警写入失败 {}：{}", strategy_id, exc)
                except WalkForwardCancelled:
                    finish_run(conn, wf_id, status="cancelled", error="用户取消")
                    conn.commit()
                    raise
                except Exception as exc:  # noqa: BLE001 - 单策略失败不阻断其余
                    logger.exception("策略 {} walk-forward 复验失败", strategy_id)
                    conn.rollback()
                    message = f"{type(exc).__name__}: {exc}"
                    finish_run(conn, wf_id, status="failed", error=message)
                    conn.commit()
                    failures[str(strategy_id)] = message
                    task_service.record_work_item(
                        task_id,
                        f"strategy:{strategy_id}",
                        "walk_forward",
                        "failed",
                        error=message,
                    )
            task_service.progress(
                task_id,
                len(strategy_ids),
                total=len(strategy_ids),
                message=f"完成：成功 {len(results)}，失败 {len(failures)}",
            )
            payload = {
                **normalized,
                "anchor": anchor.isoformat(),
                "results": results,
                "failures": failures,
            }
            if failures and not results:
                task_service.fail(task_id, f"全部策略复验失败：{failures}", payload)
            elif failures:
                task_service.fail(task_id, f"{len(failures)} 个策略复验失败：{failures}", payload)
            else:
                task_service.succeed(task_id, payload)
        finally:
            conn.close()
    except WalkForwardCancelled:
        task_service.cancelled(task_id, {"params": dict(params)})
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", dict(params))


__all__ = ["normalize_walk_forward_params", "execute_walk_forward"]
