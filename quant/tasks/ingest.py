"""任务中心的受控日线拉取模板；不接受命令、脚本或自由 Shell 参数。"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.core.params import bounded_int
from quant.data.calendar import open_days
from quant.data.fingerprint import record_daily_fingerprints
from quant.data.index_members import (
    INDEX_REFRESH_CODES,
    append_index_daily,
    fetch_index_daily,
)
from quant.data.ingestion.daily_sync import (
    ExactSyncCancelled,
    SyncSummary,
    iter_symbols_exact_parallel,
)
from quant.tasks.service import TaskService
from quant.watchlist import load_symbol_table

_SYMBOL = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")


def normalize_ingest_params(params: Mapping[str, Any]) -> dict[str, Any]:
    symbols_value = params.get("symbols") or []
    if isinstance(symbols_value, str):
        symbols = [item.strip().upper() for item in symbols_value.split(",") if item.strip()]
    elif isinstance(symbols_value, Sequence):
        symbols = [str(item).strip().upper() for item in symbols_value if str(item).strip()]
    else:
        raise ValueError("symbols 必须是股票代码数组或逗号分隔字符串")
    symbols = list(dict.fromkeys(symbols))
    invalid = [symbol for symbol in symbols if not _SYMBOL.fullmatch(symbol)]
    if invalid:
        raise ValueError(f"股票代码格式错误：{', '.join(invalid)}；示例 000001.SZ")

    all_market = bool(params.get("all_market", False))
    if all_market and symbols:
        raise ValueError("all_market 与 symbols 不能同时指定")
    if all_market and params.get("confirm") is not True:
        raise ValueError("全市场拉取必须显式设置 confirm=true 二次确认")
    if not all_market and not symbols:
        raise ValueError("请指定 symbols，或使用 all_market=true 并二次确认")

    try:
        start = date.fromisoformat(str(params.get("start") or "2007-01-01"))
        end = date.fromisoformat(str(params.get("end") or date.today().isoformat()))
    except ValueError as exc:
        raise ValueError("start/end 必须是 YYYY-MM-DD 日期") from exc
    if start > end:
        raise ValueError("start 不能晚于 end")
    backfill_days = bounded_int(
        params.get("backfill_days", 30), name="backfill_days", minimum=0, maximum=None
    )
    return {
        "symbols": symbols,
        "all_market": all_market,
        "confirm": all_market,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "backfill_days": backfill_days,
        "workers": bounded_int(params.get("workers", 2), name="workers", minimum=1, maximum=4),
        "symbol_timeout_seconds": bounded_int(
            params.get("symbol_timeout_seconds", 120),
            name="symbol_timeout_seconds",
            minimum=30,
            maximum=1800,
        ),
    }


def execute_daily_ingest(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    params: Mapping[str, Any],
) -> None:
    summary = SyncSummary()
    try:
        normalized = normalize_ingest_params(params)
        symbols = list(normalized["symbols"])
        start = date.fromisoformat(normalized["start"])
        end = date.fromisoformat(normalized["end"])
        inherited = {
            item["unit_key"]: item
            for item in task_service.work_items(task_id)
            if item["status"] in {"succeeded", "skipped"}
        }
        task = task_service.get(task_id)
        occurrence = str(task.get("occurrence_key") or "")
        periodic_prefixes = (
            "daily:",
            "weekly:",
            "monthly:",
            "manual:daily:",
            "manual:weekly:",
            "manual:monthly:",
        )
        if occurrence.startswith(periodic_prefixes) and start == end:
            start -= timedelta(days=int(normalized["backfill_days"]))

        conn = connect_fn()
        try:
            if normalized["all_market"]:
                symbols = sorted(load_symbol_table(conn).names)
            candidates = [symbol for symbol in symbols if f"symbol:{symbol}" not in inherited]
            expected_by_symbol: dict[str, set[date]] = {}
            end_by_symbol: dict[str, date] = {}
            skip_reasons: dict[str, str] = {}
            if candidates:
                calendar_days = open_days(conn, start, end)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT s.symbol, s.list_date, d.delist_date "
                        "FROM stock s LEFT JOIN delisting_info d ON d.symbol = s.symbol "
                        "WHERE s.symbol = ANY(%s)",
                        (candidates,),
                    )
                    rows = cur.fetchall()
                metadata = {
                    symbol: (list_date, delist_date) for symbol, list_date, delist_date in rows
                }
                for symbol in candidates:
                    list_date, delist_date = metadata.get(symbol, (None, None))
                    if delist_date is not None and delist_date < start:
                        skip_reasons[symbol] = "窗口开始前已退市"
                        continue
                    expected = {
                        day
                        for day in calendar_days
                        if (list_date is None or day >= list_date)
                        and (delist_date is None or day < delist_date)
                    }
                    if not expected:
                        skip_reasons[symbol] = "窗口内无待拉取交易日"
                        continue
                    symbol_end = max(expected) if delist_date is not None else end
                    expected_by_symbol[symbol] = expected
                    end_by_symbol[symbol] = symbol_end
            active_symbols = [symbol for symbol in candidates if symbol not in skip_reasons]
        finally:
            conn.close()

        total = len(symbols)
        skipped = 0
        completed = 0
        task_service.progress(
            task_id,
            0,
            total=total,
            message=f"开始同步 {total} 只股票（{start} ~ {end}），跳过 {len(inherited)} 个成功单元",
        )
        for symbol in symbols:
            unit_key = f"symbol:{symbol}"
            if unit_key not in inherited and symbol not in skip_reasons:
                continue
            if task_service.should_cancel(task_id):
                task_service.cancelled(task_id, _summary_payload(summary, skipped))
                return
            skipped += 1
            completed += 1
            if unit_key in inherited:
                message = f"{symbol}：重试链已成功，跳过"
            else:
                reason = skip_reasons[symbol]
                task_service.record_work_item(
                    task_id,
                    unit_key,
                    "daily",
                    "skipped",
                    row_count=0,
                    result={"symbol": symbol, "status": "skipped", "reason": reason},
                )
                message = f"{symbol}：{reason}，跳过"
            task_service.progress(task_id, completed, total=total, message=message)

        try:
            results = iter_symbols_exact_parallel(
                data_dir,
                active_symbols,
                start,
                end,
                expected_by_symbol,
                end_by_symbol=end_by_symbol,
                workers=int(normalized["workers"]),
                symbol_timeout_seconds=int(normalized["symbol_timeout_seconds"]),
                should_cancel=lambda: task_service.should_cancel(task_id),
                on_start=lambda symbol: task_service.record_work_item(
                    task_id, f"symbol:{symbol}", "daily", "running"
                ),
            )
            for item, coverage in results:
                summary.consume(*item)
                symbol, written, status = item
                # 停牌/退市股在预期开市日无 K 线属正常现象，记为跳过而不是失败。
                succeeded = status in {"ok", "up-to-date", "empty"}
                work_status = (
                    "failed" if not succeeded else "skipped" if status == "empty" else "succeeded"
                )
                task_service.record_work_item(
                    task_id,
                    f"symbol:{symbol}",
                    "daily",
                    work_status,
                    row_count=int(written),
                    result={"symbol": symbol, "status": status, **coverage},
                    error=None if succeeded else str(status),
                )
                completed += 1
                task_service.progress(
                    task_id,
                    completed,
                    total=total,
                    message=f"{symbol}：{status}",
                    detail={"symbol": symbol, "written": written, "status": status},
                )
        except ExactSyncCancelled:
            task_service.cancelled(task_id, _summary_payload(summary, skipped))
            return
        index_detail = (
            _refresh_index_daily(
                task_service=task_service,
                task_id=task_id,
                data_dir=data_dir,
                start=start,
                end=end,
            )
            if normalized["all_market"]
            else {"skipped": True}
        )
        fingerprint_detail = (
            _record_fingerprints(
                task_service=task_service,
                task_id=task_id,
                connect_fn=connect_fn,
                data_dir=data_dir,
                start=start,
                end=end,
            )
            if normalized["all_market"]
            else {"skipped": True}
        )
        payload = {
            **_summary_payload(summary, skipped),
            "window": {"start": start.isoformat(), "end": end.isoformat()},
            "index_daily": index_detail,
            "fingerprint": fingerprint_detail,
            "data_revised": fingerprint_detail.get("revisions", []),
        }
        task_service.log(
            task_id,
            "info",
            f"本次跳过 {skipped} 个成功单元，实际执行 {summary.attempted} 个单元",
        )
        if summary.failures:
            task_service.fail(
                task_id,
                f"{len(summary.failures)} 只股票同步失败；其余已完成",
                payload,
            )
        else:
            task_service.succeed(task_id, payload)
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", _summary_payload(summary))


def _refresh_index_daily(
    *,
    task_service: TaskService,
    task_id: int,
    data_dir: Path,
    start: date,
    end: date,
) -> dict[str, Any]:
    """刷新大盘与基准指数日线。

    指数日线走独立 parquet（data/snapshots/index_daily_*.parquet），不在个股
    日线分区里；失败只记入结果，不改变个股同步的成功/失败结论。
    """
    detail: dict[str, Any] = {"codes": {}, "failures": {}}
    for code in INDEX_REFRESH_CODES:
        if task_service.should_cancel(task_id):
            detail["cancelled"] = True
            break
        try:
            daily = fetch_index_daily(code, start, end)
            _path, rows = append_index_daily(data_dir, code, daily)
        except Exception as exc:  # noqa: BLE001 - 单个指数失败不阻断个股任务
            detail["failures"][code] = f"{type(exc).__name__}: {exc}"
            task_service.log(task_id, "warning", f"指数 {code} 日线刷新失败：{exc}")
            continue
        detail["codes"][code] = {"rows": rows}
        task_service.log(task_id, "info", f"指数 {code} 日线已刷新（累计 {rows} 行）")
    return detail


def _record_fingerprints(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    start: date,
    end: date,
) -> dict[str, Any]:
    """写盘后记录各数据域指纹；失败只降级并告警，不改变日终同步结论。"""
    task_service.log(task_id, "info", f"开始计算数据指纹（{start} ~ {end}）")
    try:
        conn = connect_fn()
        try:
            detail = record_daily_fingerprints(conn, data_dir, start, end)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 指纹失败不能阻断日终主任务
        message = f"{type(exc).__name__}: {exc}"
        task_service.log(task_id, "warning", f"数据指纹计算失败，已降级：{message}")
        return {"status": "degraded", "error": message}
    revisions = detail.get("revisions") or []
    if revisions:
        task_service.log(
            task_id,
            "warning",
            f"数据指纹发现 {len(revisions)} 处修订，日报标记 data_revised",
        )
    task_service.log(
        task_id,
        "info",
        f"数据指纹完成：{detail.get('written', 0)} 条，修订 {len(revisions)} 处",
    )
    return detail


def _summary_payload(summary: SyncSummary, skipped: int = 0) -> dict[str, Any]:
    return {
        "skipped": skipped,
        "executed": summary.attempted,
        "written": summary.written,
        "ok": summary.ok,
        "up_to_date": summary.up_to_date,
        "empty": summary.empty,
        "failures": dict(summary.failures),
        "attempted": summary.attempted,
        "status_text": summary.status_text(),
    }
