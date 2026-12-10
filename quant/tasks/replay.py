"""复盘数据准备任务：按交易日与渠道记录可重试工作单元。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from psycopg.connection import Connection

from quant.core.params import bounded_int
from quant.data.ingestion.alt_refresh import AltDataSource, DefaultAltDataSource
from quant.data.limit_pool import store_limit_pool
from quant.data.margin import store_margin
from quant.data.top_traders import store_top_traders
from quant.tasks.service import TaskService

REPLAY_CHANNELS = ("limit_pool", "top_traders", "margin")


def normalize_replay_params(params: Mapping[str, Any]) -> dict[str, Any]:
    try:
        start = date.fromisoformat(str(params["start"]))
        end = date.fromisoformat(str(params["end"]))
    except (KeyError, ValueError) as exc:
        raise ValueError("复盘任务必须提供 YYYY-MM-DD 格式的 start/end") from exc
    if start > end:
        raise ValueError("start 不能晚于 end")
    backfill_days = bounded_int(
        params.get("backfill_days", 30), name="backfill_days", minimum=0, maximum=None
    )
    raw_channels = params.get("channels") or list(REPLAY_CHANNELS)
    if isinstance(raw_channels, str):
        raw_channels = [item.strip() for item in raw_channels.split(",") if item.strip()]
    channels = list(dict.fromkeys(str(item) for item in raw_channels))
    invalid = [item for item in channels if item not in REPLAY_CHANNELS]
    if invalid or not channels:
        raise ValueError(f"复盘渠道可选：{', '.join(REPLAY_CHANNELS)}")
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "channels": channels,
        "backfill_days": backfill_days,
    }


def execute_replay_ingest(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    params: Mapping[str, Any],
    source: AltDataSource | None = None,
) -> None:
    normalized = normalize_replay_params(params)
    conn = connect_fn()
    data_source = source or DefaultAltDataSource()
    failures: dict[str, str] = {}
    refreshed: dict[str, int] = {}
    skipped = 0
    executed = 0
    try:
        start = date.fromisoformat(normalized["start"])
        end = date.fromisoformat(normalized["end"])
        with conn.cursor() as cur:
            cur.execute(
                "SELECT cal_date FROM trade_calendar "
                "WHERE is_open AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
                (start, end),
            )
            days = [row[0] for row in cur.fetchall()]
            coverage_rows = []
            if days:
                cur.execute(
                    "SELECT trade_date, channel, row_count FROM alt_data_coverage "
                    "WHERE trade_date = ANY(%s) AND channel = ANY(%s)",
                    (days, normalized["channels"]),
                )
                coverage_rows = cur.fetchall()
        conn.commit()
        units = [(day, channel) for day in days for channel in normalized["channels"]]
        unit_keys = {f"{day.isoformat()}:{channel}" for day, channel in units}
        covered = {
            f"{day.isoformat()}:{channel}": int(row_count)
            for day, channel, row_count in coverage_rows
            if f"{day.isoformat()}:{channel}" in unit_keys
        }
        inherited = {
            item["unit_key"]
            for item in task_service.work_items(task_id)
            if item["status"] in {"succeeded", "skipped"} and item["unit_key"] in unit_keys
        }
        skip_keys = set(covered) | inherited
        task_service.progress(
            task_id,
            0,
            total=len(units),
            message=f"复盘数据准备：{len(days)} 个交易日，跳过 {len(skip_keys)} 个已覆盖单元",
        )
        stores = {
            "limit_pool": store_limit_pool,
            "top_traders": store_top_traders,
            "margin": store_margin,
        }
        for index, (day, channel) in enumerate(units, start=1):
            if task_service.should_cancel(task_id):
                task_service.cancelled(task_id, _result(refreshed, failures, skipped, executed))
                return
            unit_key = f"{day.isoformat()}:{channel}"
            if unit_key in skip_keys:
                skipped += 1
                if unit_key not in inherited:
                    row_count = covered[unit_key]
                    task_service.record_work_item(
                        task_id,
                        unit_key,
                        channel,
                        "skipped",
                        row_count=row_count,
                        result={
                            "trade_date": day.isoformat(),
                            "channel": channel,
                            "rows": row_count,
                        },
                    )
                task_service.progress(task_id, index, total=len(units), message=f"{unit_key}：跳过")
                continue
            executed += 1
            task_service.record_work_item(task_id, unit_key, channel, "running")
            try:
                records = getattr(data_source, channel)(day)
                with conn.transaction():
                    row_count = int(stores[channel](conn, records))
                    with conn.cursor() as cur:
                        cur.execute(
                            "INSERT INTO alt_data_coverage "
                            "(trade_date, channel, row_count, fetched_at) "
                            "VALUES (%s, %s, %s, now()) "
                            "ON CONFLICT (trade_date, channel) DO UPDATE SET "
                            "row_count = EXCLUDED.row_count, fetched_at = now()",
                            (day, channel, row_count),
                        )
                refreshed[unit_key] = row_count
                task_service.record_work_item(
                    task_id,
                    unit_key,
                    channel,
                    "succeeded",
                    row_count=row_count,
                    result={"trade_date": day.isoformat(), "channel": channel, "rows": row_count},
                )
                message = f"{unit_key}：成功，{row_count} 行"
            except Exception as exc:  # noqa: BLE001 - 单日期单渠道失败不阻断其它单元
                conn.rollback()
                error = f"{type(exc).__name__}: {exc}"
                failures[unit_key] = error
                task_service.record_work_item(
                    task_id,
                    unit_key,
                    channel,
                    "failed",
                    error=error,
                    result={"trade_date": day.isoformat(), "channel": channel},
                )
                message = f"{unit_key}：失败（{error}）"
            task_service.progress(task_id, index, total=len(units), message=message)
        if executed:
            # 复盘数据补采后主动失效缓存，避免历史补跑后页面仍读到旧结果。
            from quant.api.review_cache import invalidate_review_cache

            invalidate_review_cache()
        result = _result(refreshed, failures, skipped, executed)
        task_service.log(
            task_id, "info", f"本次跳过 {skipped} 个已覆盖单元，实际执行 {executed} 个单元"
        )
        if failures:
            task_service.fail(task_id, f"{len(failures)} 个复盘工作单元失败", result)
        else:
            task_service.succeed(task_id, result)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        task_service.fail(
            task_id,
            f"{type(exc).__name__}: {exc}",
            _result(refreshed, failures, skipped, executed),
        )
    finally:
        try:
            data_source.close()
        finally:
            conn.close()


def _result(
    refreshed: Mapping[str, int],
    failures: Mapping[str, str],
    skipped: int,
    executed: int,
) -> dict[str, Any]:
    return {
        "refreshed": dict(refreshed),
        "failures": dict(failures),
        "skipped": skipped,
        "executed": executed,
    }
