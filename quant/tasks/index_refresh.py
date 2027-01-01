"""任务中心「大盘指数日线刷新」执行器（kind=index_refresh）。

每天晚间执行一次，避开 #15 全市场日线任务（16:00）撞上游发布延迟的问题。
取数窗口向前回看 lookback_days 天，容忍源端偶发滞后；写入走 append_index_daily
增量合并，不截断历史。新浪源不带成交额，对 baostock 支持的指数用 baostock
二次合并补回 amount，补不到的记入 amount_failures（不判任务失败）。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from quant.data.index_members import (
    INDEX_REFRESH_CODES,
    append_index_daily,
    fetch_index_daily,
)
from quant.data.ingestion.baostock_adapter import BaostockAdapter

# 这些指数 baostock 有对应代码；北证50 无，新浪源本身也不带成交额。
_AMOUNT_CODES = frozenset({"000001.SH", "399001.SZ", "399006.SZ", "000300.SH"})


def normalize_index_params(params: dict[str, Any] | Any) -> dict[str, Any]:
    """参数全部可选：默认刷今天+前 3 天，6 个大盘/基准指数。"""
    raw_date = params.get("trade_date")
    try:
        trade_date = date.fromisoformat(str(raw_date)) if raw_date else date.today()
    except ValueError as exc:
        raise ValueError("trade_date 必须是 YYYY-MM-DD") from exc

    try:
        lookback = int(params.get("lookback_days", 3))
    except (TypeError, ValueError) as exc:
        raise ValueError("lookback_days 必须是整数") from exc
    if not 0 <= lookback <= 30:
        raise ValueError("lookback_days 必须在 0~30 之间")

    raw_codes = params.get("codes")
    codes = list(INDEX_REFRESH_CODES) if raw_codes is None else [str(c).upper() for c in raw_codes]
    if not codes:
        raise ValueError("codes 不能为空")
    if len(set(codes)) != len(codes):
        raise ValueError("codes 不能重复")
    for code in codes:
        if len(code) != 9 or code[6] != "." or not code[:6].isdigit():
            raise ValueError(f"非法指数代码：{code}")

    return {
        "trade_date": trade_date.isoformat(),
        "lookback_days": lookback,
        "codes": codes,
    }


def refresh_indices(
    data_dir: Path,
    codes: list[str],
    start: date,
    end: date,
    *,
    on_step: Any = None,
) -> dict[str, Any]:
    """刷新指数日线；返回 {codes, failures, amount_failures}。"""
    detail: dict[str, Any] = {"results": {}, "failures": {}, "amount_failures": {}}
    for i, code in enumerate(codes, start=1):
        if on_step is not None:
            on_step(code, i)
        try:
            daily = fetch_index_daily(code, start, end)
            _path, rows = append_index_daily(data_dir, code, daily)
            detail["results"][code] = {"rows": rows, "written": len(daily)}
        except Exception as exc:  # noqa: BLE001 - 单指数失败不阻断其余
            detail["failures"][code] = f"{type(exc).__name__}: {exc}"
            continue

        if code not in _AMOUNT_CODES or bool(daily["amount"].notna().any()):
            continue
        try:
            bs = BaostockAdapter()
            try:
                raw = bs.fetch_index_daily(code, start, end)
            finally:
                bs.logout()
            if not raw.empty and "amount" in raw.columns and bool(raw["amount"].notna().any()):
                append_index_daily(data_dir, code, raw, source="baostock:index")
                detail["results"][code]["amount_filled"] = True
        except Exception as exc:  # noqa: BLE001 - 成交额补不到不影响 OHLC 结论
            detail["amount_failures"][code] = f"{type(exc).__name__}: {exc}"
    return detail


def execute_index_refresh(
    *,
    task_service: Any,
    task_id: int,
    data_dir: Path,
    params: dict[str, Any] | Any,
) -> None:
    try:
        normalized = normalize_index_params(params)
        end = date.fromisoformat(normalized["trade_date"])
        start = end - timedelta(days=int(normalized["lookback_days"]))
        detail = refresh_indices(
            data_dir,
            normalized["codes"],
            start,
            end,
            on_step=lambda code, i: task_service.progress(
                task_id, i, total=len(normalized["codes"]), message=f"刷新指数 {code}"
            ),
        )
        task_service.progress(
            task_id,
            len(normalized["codes"]),
            total=len(normalized["codes"]),
            message=f"完成：{len(detail['results'])}/{len(normalized['codes'])} 个指数",
        )
        payload = {**normalized, **detail}
        if detail["failures"]:
            task_service.fail(
                task_id,
                f"{len(detail['failures'])} 个指数刷新失败：{detail['failures']}",
                payload,
            )
        else:
            task_service.succeed(task_id, payload)
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", {})
