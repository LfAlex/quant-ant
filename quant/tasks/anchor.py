"""Scheduled CSI 300 equal-weight tracking check."""

from collections.abc import Callable, Mapping
from datetime import date, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

from quant.backtest.anchor import run_anchor
from quant.core.config import get_settings
from quant.data.index_members import load_index_daily, load_members
from quant.notify.base import NotifyMessage
from quant.notify.router import build_router
from quant.pipeline.backend import DefaultBackend


def normalize_anchor_params(params: Mapping[str, Any]) -> dict[str, Any]:
    end = date.fromisoformat(str(params.get("trade_date") or date.today()))
    days = int(str(params.get("lookback_days", 365)))
    if not 60 <= days <= 1095:
        raise ValueError("lookback_days 需在 60 到 1095 之间")
    return {"trade_date": end.isoformat(), "lookback_days": days}


def execute_anchor(
    *,
    task_service: Any,
    task_id: int,
    connect_fn: Callable[[], Any],
    data_dir: Path,
    params: Mapping[str, Any],
) -> None:
    payload: dict[str, Any] = {}
    try:
        payload = normalize_anchor_params(params)
        end = date.fromisoformat(payload["trade_date"])
        start = end - timedelta(days=payload["lookback_days"])
        members = load_members(data_dir)
        benchmark = load_index_daily(data_dir)
        if members.empty or benchmark is None or benchmark.empty:
            raise ValueError("缺少沪深300成分快照或指数日线")
        with connect_fn() as conn:
            symbols = sorted(set(members["symbol"]))
            bars = DefaultBackend(conn, data_dir).price_bars(symbols, start, end)
            result = run_anchor(bars, members, benchmark, start=start, end=end)
            if not isfinite(result.correlation):
                raise ValueError("锚点相关性不可计算")
            payload.update(
                correlation=result.correlation,
                threshold=0.95,
                passed=result.correlation >= 0.95,
                diagnostics=result.diagnostics.to_dict(),
            )
            if not payload["passed"]:
                message = NotifyMessage(
                    kind="alert",
                    title="沪深300等权锚点偏离",
                    text=f"{start} 至 {end} 相关性 {result.correlation:.4f}，低于 0.95",
                    trade_date=end,
                )
                payload["notification"] = (
                    build_router(get_settings(), conn=conn).send(message).to_dict()
                )
        if payload["passed"]:
            task_service.succeed(task_id, payload)
        else:
            task_service.fail(task_id, "锚点相关性低于 0.95", payload)
    except Exception as exc:
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", payload)
