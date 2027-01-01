"""研究试验 worker：TaskService handler，复用回测主链路跑单候选。

一个 `ai_research_trial` 任务承载同一代次的多条候选，每条候选对应一个
`task_work_item`（`trial:<trial_id>`）。worker 只推进研究表与任务明细：
不写 `strategy_config`，发布由票 110 的发布事务负责。

终态口径：
- 正常跑完 → trial `scored`，指标与产物一次事务落库；
- 用户取消 → trial `cancelled/CANCELLED`，剩余候选一并取消；
- 阶段边界或回测内部超时 → trial `failed/TIMEOUT`，任务整体失败；
- 进程崩溃 → `reap_stale_tasks` 把租约过期的任务置 `abandoned`，
  其 trial 置 `failed/WORKER_LOST`，已登记的产物保持完整引用。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg import sql
from psycopg.connection import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from quant.backtest.market_rules import load_rule_book
from quant.backtest.multiple_testing import MIN_SAMPLES, psr
from quant.backtest.strategy_runner import (
    BacktestCancelled,
    StrategyRunSettings,
    run_strategy_backtest,
)
from quant.core.config import get_settings
from quant.core.db import connect
from quant.core.jsonutil import jsonable
from quant.pipeline.backend import DefaultBackend
from quant.research_ai.autotune import SearchPruned, search_monitor
from quant.research_ai.evidence import attribution, compare, evaluate_windows
from quant.research_ai.experimental import evaluate_factor, trial_config
from quant.research_ai.orchestrator import transition_trial
from quant.research_ai.protocol import parse_date_pair, resolve_rebalance
from quant.research_ai.snapshot import verify_inputs
from quant.strategy.config import StrategyConfig, StrategyConfigError
from quant.strategy.engine import ConfigurableStrategy
from quant.tasks.service import TaskService

logger = logging.getLogger(__name__)

TASK_KIND = "ai_research_trial"
WORK_ITEM_CHANNEL = "research_trial"
ACTIVE_TRIAL_STATUSES = ("received", "validated", "queued", "running")
TERMINAL_TRIAL_STATUSES = ("succeeded", "failed", "cancelled", "scored", "skipped")
ARTIFACT_SCHEMA_VERSION = "1"
RESULT_FILE_NAME = "result.json"

BacktestRunner = Callable[..., Mapping[str, Any]]


class ResearchWorkerError(ValueError):
    """worker 参数或数据不一致的明确错误。"""


def _trial_id_from_key(unit_key: str) -> int | None:
    prefix, _, raw = unit_key.partition(":")
    if prefix != "trial":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def enqueue_research_trials(
    task_service: TaskService,
    conn: Connection,
    *,
    campaign_id: int,
    generation_id: int,
    trial_ids: list[int] | tuple[int, ...],
    name: str | None = None,
) -> int:
    """登记一代次的候选批次：同一代次只保留一个活动任务，候选逐个落 work item。"""
    ids = sorted({int(value) for value in trial_ids})
    if not ids:
        raise ResearchWorkerError("trial_ids 不能为空")
    campaign_id = int(campaign_id)
    generation_id = int(generation_id)
    task_name = (name or f"研究试验 · 项目 {campaign_id} · 第 {generation_id} 代")[:160]
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT campaign_id FROM research_campaign WHERE campaign_id = %s FOR UPDATE",
                (campaign_id,),
            )
            if cur.fetchone() is None:
                raise ResearchWorkerError(f"研究项目不存在：{campaign_id}")
            cur.execute(
                """
                SELECT task_id, params FROM task_run
                WHERE kind = %s AND status IN ('queued','running')
                  AND NOT (params @> '{"batch_sealed":true}'::jsonb)
                  AND params->>'campaign_id' = %s AND params->>'generation_id' = %s
                ORDER BY task_id DESC LIMIT 1
                FOR UPDATE
                """,
                (TASK_KIND, str(campaign_id), str(generation_id)),
            )
            existing = cur.fetchone()
        if existing is None:
            task = task_service.create(
                name=task_name,
                kind=TASK_KIND,
                params={
                    "campaign_id": campaign_id,
                    "generation_id": generation_id,
                    "trial_ids": ids,
                },
                progress_total=len(ids),
                conn=conn,
            )
            task_id = int(task["task_id"])
        else:
            task_id = int(existing[0])
            merged = sorted({int(value) for value in (existing[1] or {}).get("trial_ids") or []})
            merged = sorted(set(merged) | set(ids))
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE task_run SET params = jsonb_set(params, '{trial_ids}', %s), "
                    "progress_total = %s, updated_at = now() WHERE task_id = %s",
                    (Jsonb(merged), len(merged), task_id),
                )
        with conn.cursor() as cur:
            for trial_id in ids:
                cur.execute(
                    "SELECT campaign_id, generation_id, task_id FROM research_trial "
                    "WHERE trial_id = %s",
                    (trial_id,),
                )
                trial = cur.fetchone()
                if trial is None:
                    raise ResearchWorkerError(f"研究试验不存在：{trial_id}")
                if int(trial[0]) != campaign_id or int(trial[1]) != generation_id:
                    raise ResearchWorkerError(f"试验 {trial_id} 不属于目标项目/代次")
                if trial[2] is not None and int(trial[2]) != task_id:
                    raise ResearchWorkerError(f"试验 {trial_id} 已绑定其他任务")
                cur.execute(
                    "UPDATE research_trial SET task_id = %s WHERE trial_id = %s",
                    (task_id, trial_id),
                )
                cur.execute(
                    """
                    INSERT INTO task_work_item
                      (task_id, unit_key, channel, status, result)
                    VALUES (%s, %s, %s, 'queued', '{}'::jsonb)
                    ON CONFLICT (task_id, unit_key) DO NOTHING
                    """,
                    (task_id, f"trial:{trial_id}", WORK_ITEM_CHANNEL),
                )
    return task_id


def _dated_values(series: pd.Series) -> list[dict[str, Any]]:
    dates = pd.DatetimeIndex(series.index).strftime("%Y-%m-%d")
    return [{"date": day, "value": float(value)} for day, value in zip(dates, series, strict=True)]


def _default_runner(conn: Connection, data_dir: Path, trial: dict[str, Any]) -> BacktestRunner:
    def run(
        config: StrategyConfig,
        start: date,
        end: date,
        *,
        should_cancel: Callable[[], bool] | None,
        on_progress: Callable[[int, int, str], None] | None,
        rebalance: str,
    ) -> Mapping[str, Any]:
        settings = StrategyRunSettings.from_config(config, start=start, end=end)
        backend = DefaultBackend(conn, data_dir)
        protocol = trial["protocol"]
        base = StrategyConfig.from_dict(trial["baseline"])
        source = base if trial["dsl"] else config
        panels, meta, bars, benchmark = backend.backtest_inputs(
            source, settings.start, settings.end, factor_versions=trial.get("factor_versions")
        )
        rule_book = load_rule_book(conn)
        review = {}
        if trial["dsl"]:
            review = evaluate_factor(trial["dsl"], bars, panels, protocol)
        strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)
        monitor = trial.pop("_search_monitor", None)
        result = run_strategy_backtest(
            strategy,
            bars,
            benchmark,
            settings,
            rebalance=rebalance,
            should_cancel=should_cancel,
            on_progress=on_progress,
            rule_book=rule_book,
            on_nav=monitor.observe if monitor else None,
        )
        payload = dict(jsonable(result.to_dict()))
        if monitor:
            payload["metrics"]["search_path"] = monitor.path
            payload["metrics"]["degraded"] = bool(result.degraded or result.data_missing_flags)
        if review:
            payload["metrics"]["factor_review"] = review
        payload["nav"] = _dated_values(result.nav)
        payload["trades"] = jsonable(result.trades)
        payload["daily_returns"] = _dated_values(result.daily_returns)
        payload["n_samples"] = int(len(result.daily_returns))
        payload["window_name"] = "research"
        return payload

    return run


def _load_trial(conn: Connection, trial_id: int) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT t.trial_id, t.campaign_id, t.generation_id, t.task_id, t.status,
                   t.resolved_config, t.spec_hash, s.protocol,s.config AS baseline,
                   s.factor_versions,s.data_snapshot_date,s.data_fingerprint,s.rule_set_hash,t.action_type
            FROM research_trial t
            JOIN research_snapshot s ON s.snapshot_id = t.snapshot_id
            WHERE t.trial_id = %s
            """,
            (trial_id,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    trial = dict(row)
    trial["dsl"] = None
    if trial["action_type"] in ("propose_factor", "mutate_factor"):
        record = conn.execute(
            """SELECT request->'payload'->'dsl' FROM research_action
              WHERE trial_id=%s ORDER BY action_id LIMIT 1""",
            (trial_id,),
        ).fetchone()
        if record:
            trial["dsl"] = record[0]
    return trial


def _resume_running_trial(conn: Connection, trial_id: int) -> None:
    """崩溃后任务被重新认领时，把上次遗留的 running 复位为 queued 再执行。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_trial SET status = 'queued', error_code = NULL, "
            "error_detail = NULL WHERE trial_id = %s AND status = 'running'",
            (trial_id,),
        )


def _fail_trial(conn: Connection, trial_id: int, code: str, detail: str) -> None:
    current = _trial_status(conn, trial_id)
    if current is None or current in ("succeeded", "failed", "cancelled", "scored", "skipped"):
        return
    if current in ("received", "validated", "queued"):
        transition_trial(conn, trial_id, "failed", error_code=code, error_detail=detail)
        return
    if current == "running":
        transition_trial(conn, trial_id, "failed", error_code=code, error_detail=detail)


def _cancel_trial(conn: Connection, trial_id: int, detail: str = "用户取消") -> None:
    current = _trial_status(conn, trial_id)
    if current is None or current in ("succeeded", "failed", "cancelled", "scored", "skipped"):
        return
    transition_trial(conn, trial_id, "cancelled", error_code="CANCELLED", error_detail=detail)


def _trial_status(conn: Connection, trial_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM research_trial WHERE trial_id = %s", (trial_id,))
        row = cur.fetchone()
    return None if row is None else str(row[0])


def _move_to_running(conn: Connection, trial: dict[str, Any]) -> None:
    """校验配置并推进 received→validated→queued→running。"""
    status = str(trial["status"])
    if status == "received":
        try:
            trial_config(trial)
        except StrategyConfigError as exc:
            raise ResearchWorkerError(f"CONFIG_INVALID: {exc}") from exc
        transition_trial(conn, int(trial["trial_id"]), "validated")
        status = "validated"
    if status == "validated":
        transition_trial(conn, int(trial["trial_id"]), "queued")
        status = "queued"
    if status == "queued":
        transition_trial(conn, int(trial["trial_id"]), "running")


def _error_code(exc: Exception) -> str:
    text = str(exc)
    code = getattr(exc, "code", None)
    if code:
        return str(code)[:48]
    if "相关性超限" in text:
        return "FACTOR_REDUNDANT"
    if "因子覆盖不足" in text:
        return "FACTOR_LOW_COVERAGE"
    if isinstance(exc, StrategyConfigError):
        return "CONFIG_INVALID"
    if isinstance(exc, ResearchWorkerError) and text.startswith("CONFIG_INVALID:"):
        return "CONFIG_INVALID"
    if isinstance(exc, ResearchWorkerError) and text.startswith("PROTOCOL_INVALID:"):
        return "PROTOCOL_INVALID"
    if "无 bar 数据" in text or "数据不足" in text:
        return "DATA_INSUFFICIENT"
    return "BACKTEST_FAILED"


def _returns_values(payload: Mapping[str, Any]) -> list[float]:
    raw = payload.get("daily_returns") or []
    values: list[float] = []
    for item in raw:
        try:
            value = item.get("value") if isinstance(item, Mapping) else item
            if value is None:
                continue
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            values.append(number)
    return values


def _window_rows(payload: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    windows = payload.get("windows")
    if isinstance(windows, Mapping) and windows:
        rows: list[tuple[str, Mapping[str, Any]]] = []
        for name, value in windows.items():
            item = value if isinstance(value, Mapping) else {"metrics": value}
            rows.append((str(name), item))
        return rows
    return [(str(payload.get("window_name") or "research"), payload)]


def _psr_value(
    payload: Mapping[str, Any], window: Mapping[str, Any], returns: list[float]
) -> tuple[float | None, int]:
    explicit = window.get("psr", payload.get("psr"))
    n_samples = int(
        window.get("n_samples")
        or payload.get("n_samples")
        or len(returns)
        or payload.get("nav_points")
        or 0
    )
    if isinstance(explicit, (int, float)) and not isinstance(explicit, bool):
        return float(explicit), n_samples
    if explicit is not None or not returns:
        return None, n_samples
    stat = psr(returns)
    return (float(stat.value) if stat.value is not None else None), n_samples


def _coverage_value(payload: Mapping[str, Any], window: Mapping[str, Any]) -> float | None:
    raw = window.get("coverage", payload.get("coverage"))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if 0.0 <= value <= 1.0:
            return value
    return None


def _persist_result(
    conn: Connection,
    trial_id: int,
    payload: Mapping[str, Any],
    *,
    data_dir: Path,
) -> dict[str, Any]:
    """产物先原子写盘，再与指标、trial 状态在同一事务登记；失败清理文件。"""
    body = dict(jsonable(payload))
    path = data_dir / "research" / "trials" / f"trial_{trial_id}" / RESULT_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)
    content_hash = hashlib.sha256(raw).hexdigest()
    returns = _returns_values(body)
    nav = body.get("nav") or []
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                    INSERT INTO research_artifact
                      (trial_id, kind, uri, schema_version, row_count, content_hash, bytes)
                    VALUES (%s, 'trial_result', %s, %s, %s, %s, %s)
                    RETURNING artifact_id
                    """,
                (
                    trial_id,
                    str(path),
                    ARTIFACT_SCHEMA_VERSION,
                    len(nav) or int(body.get("n_samples") or 0) or None,
                    content_hash,
                    len(raw),
                ),
            )
            artifact = cur.fetchone()
            if artifact is None:
                raise ResearchWorkerError("回测产物登记失败")
            artifact_id = int(artifact[0])
            summary: dict[str, Any] = {}
            for name, window in _window_rows(body):
                metrics = window.get("metrics")
                if not isinstance(metrics, Mapping):
                    metrics = {key: value for key, value in window.items() if key != "metrics"}
                value, n_samples = _psr_value(body, window, returns)
                verdict = (
                    "insufficient"
                    if n_samples < MIN_SAMPLES
                    else ("ok" if value is not None else "indeterminate")
                )
                cur.execute(
                    """
                        INSERT INTO research_metric
                          (trial_id, window_name, metrics, sample_n, coverage, psr, verdict)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (trial_id, window_name) DO UPDATE SET
                          metrics = EXCLUDED.metrics, sample_n = EXCLUDED.sample_n,
                          coverage = EXCLUDED.coverage, psr = EXCLUDED.psr,
                          verdict = EXCLUDED.verdict
                        """,
                    (
                        trial_id,
                        name,
                        Jsonb(jsonable(dict(metrics))),
                        n_samples or None,
                        _coverage_value(body, window),
                        value,
                        verdict,
                    ),
                )
                summary[name] = {
                    "metrics": dict(metrics),
                    "sample_n": n_samples,
                    "psr": value,
                    "verdict": verdict,
                }
            transition_trial(conn, trial_id, "succeeded")
            transition_trial(conn, trial_id, "scored")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {
        "status": "scored",
        "result_path": str(path),
        "artifact_id": artifact_id,
        "content_hash": content_hash,
        "windows": summary,
    }


def _record_remaining(
    task_service: TaskService,
    task_id: int,
    *,
    status: str,
    error: str | None,
    exclude: set[int] | None = None,
) -> None:
    excluded = exclude or set()
    for item in task_service.work_items(task_id):
        if item["channel"] != WORK_ITEM_CHANNEL or item["status"] not in ("queued", "running"):
            continue
        trial_id = _trial_id_from_key(str(item["unit_key"]))
        if trial_id is None or trial_id in excluded:
            continue
        task_service.record_work_item(
            task_id,
            str(item["unit_key"]),
            WORK_ITEM_CHANNEL,
            status,
            result={"trial_id": trial_id, "status": status},
            error=error,
        )


def _finish_remaining_trials(conn: Connection, remaining_ids: list[int], mode: str) -> None:
    for trial_id in remaining_ids:
        if mode == "cancelled":
            _cancel_trial(conn, trial_id, "批次被取消，候选未执行")
        else:
            _fail_trial(conn, trial_id, "TIMEOUT", "批次超时，候选未执行")


def execute_research_trial(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection] = connect,
    data_dir: Path | str = "data",
    params: Mapping[str, Any] | None = None,
    timeout_seconds: int | None = None,
    runner: BacktestRunner | None = None,
) -> None:
    """TaskService handler：一个任务承载同代次多条候选，逐条回测并落研究表。"""
    try:
        _execute(
            task_service=task_service,
            task_id=task_id,
            connect_fn=connect_fn,
            data_dir=Path(data_dir),
            params=dict(params or {}),
            timeout_seconds=timeout_seconds,
            runner=runner,
        )
    except Exception as exc:  # noqa: BLE001 - handler 未捕获异常统一落终态
        logger.exception("研究试验任务 %s 执行失败", task_id)
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}")
        with connect_fn() as conn:
            fail_trials_for_abandoned_task(conn, task_id)


def _execute(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    params: dict[str, Any],
    timeout_seconds: int | None,
    runner: BacktestRunner | None,
) -> None:
    campaign_id = int(params.get("campaign_id") or 0)
    generation_id = int(params.get("generation_id") or 0)
    if campaign_id <= 0 or generation_id <= 0:
        raise ResearchWorkerError("campaign_id/generation_id 必须是正整数")
    configured_timeout = timeout_seconds or get_settings().research_trial_timeout_seconds
    batch_timeout = max(1, int(configured_timeout))
    # Serialize with enqueue's task row lock before taking the work-item snapshot.
    with connect_fn() as conn:
        conn.execute(
            """UPDATE task_run SET params=params || '{"batch_sealed":true}'::jsonb
            WHERE task_id=%s AND kind=%s""",
            (task_id, TASK_KIND),
        )
    started = time.monotonic()
    items = [
        item
        for item in task_service.work_items(task_id)
        if item["channel"] == WORK_ITEM_CHANNEL and item["status"] in ("queued", "running")
    ]
    if not items:
        params_ids = params.get("trial_ids") or []
        items = [
            {"unit_key": f"trial:{int(value)}", "status": "queued", "result": {}}
            for value in params_ids
        ]
    total = len(items)
    if total == 0:
        task_service.fail(task_id, "没有可执行的候选", {"campaign_id": campaign_id})
        return

    outcomes: list[dict[str, Any]] = []
    halt: str | None = None
    remaining_keys: list[str] = []
    for index, item in enumerate(items, start=1):
        trial_id = _trial_id_from_key(str(item["unit_key"]))
        if trial_id is None:
            task_service.record_work_item(
                task_id, str(item["unit_key"]), WORK_ITEM_CHANNEL, "failed", error="非法候选键"
            )
            outcomes.append(
                {"unit_key": item["unit_key"], "status": "failed", "error": "非法候选键"}
            )
            continue
        elapsed = time.monotonic() - started
        if task_service.should_cancel(task_id):
            halt = "cancelled"
            remaining_keys = [str(rest["unit_key"]) for rest in items[index - 1 :]]
            break
        if elapsed >= batch_timeout:
            halt = "timeout"
            remaining_keys = [str(rest["unit_key"]) for rest in items[index - 1 :]]
            break
        remaining = max(1, int(batch_timeout - elapsed))
        outcome = _run_one(
            task_service=task_service,
            task_id=task_id,
            trial_id=trial_id,
            campaign_id=campaign_id,
            generation_id=generation_id,
            connect_fn=connect_fn,
            data_dir=data_dir,
            timeout_seconds=remaining,
            completed=index - 1,
            total=total,
            rebalance=str(params.get("rebalance") or "monthly"),
            runner=runner,
        )
        outcomes.append(outcome)
        task_service.progress(
            task_id,
            index,
            total=total,
            message=f"候选 {trial_id} 结束：{outcome.get('status')}",
        )
        if outcome.get("halt") == "cancelled":
            halt = "cancelled"
            remaining_keys = [str(rest["unit_key"]) for rest in items[index:]]
            break
        if outcome.get("halt") == "timeout":
            halt = "timeout"
            remaining_keys = [str(rest["unit_key"]) for rest in items[index:]]
            break

    remaining_ids = [
        trial_id for key in remaining_keys if (trial_id := _trial_id_from_key(key)) is not None
    ]
    with connect_fn() as conn:
        if remaining_ids:
            _finish_remaining_trials(conn, remaining_ids, halt or "failed")
    if remaining_keys:
        _record_remaining(
            task_service,
            task_id,
            status="cancelled" if halt == "cancelled" else "failed",
            error="CANCELLED" if halt == "cancelled" else "TIMEOUT",
        )

    result = {
        "campaign_id": campaign_id,
        "generation_id": generation_id,
        "n_candidates": total,
        "outcomes": outcomes,
    }
    if halt == "cancelled":
        task_service.cancelled(task_id, result)
        return
    if halt == "timeout":
        task_service.fail(task_id, "TIMEOUT: 批次超时", result)
        return
    failures = [item for item in outcomes if item.get("status") == "failed"]
    if failures:
        summary = "；".join(
            f"候选 {item['trial_id']}：{item.get('error_code') or item.get('error')}"
            for item in failures
        )
        task_service.fail(task_id, f"{len(failures)} 个候选失败：{summary}", result)
        return
    task_service.succeed(task_id, result)


def _run_one(
    *,
    task_service: TaskService,
    task_id: int,
    trial_id: int,
    campaign_id: int,
    generation_id: int,
    connect_fn: Callable[[], Connection],
    data_dir: Path,
    timeout_seconds: int,
    completed: int,
    total: int,
    rebalance: str,
    runner: BacktestRunner | None,
) -> dict[str, Any]:
    with connect_fn() as conn:
        trial = _load_trial(conn, trial_id)
        if trial is None:
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "failed",
                result={"trial_id": trial_id},
                error="试验不存在",
            )
            return {"trial_id": trial_id, "status": "failed", "error_code": "TRIAL_NOT_FOUND"}
        bound_task = trial.get("task_id")
        if (
            int(trial["campaign_id"]) != campaign_id
            or int(trial["generation_id"]) != generation_id
            or (bound_task is not None and int(bound_task) != task_id)
        ):
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "failed",
                result={"trial_id": trial_id},
                error="ENVELOPE_MISMATCH",
            )
            _fail_trial(conn, trial_id, "ENVELOPE_MISMATCH", "试验不属于当前任务/代次")
            return {"trial_id": trial_id, "status": "failed", "error_code": "ENVELOPE_MISMATCH"}
        status = str(trial["status"])
        if status in ("succeeded", "scored", "skipped"):
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "skipped",
                result={"trial_id": trial_id, "status": status},
            )
            return {"trial_id": trial_id, "status": "skipped"}
        if status in ("failed", "cancelled"):
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "skipped",
                result={"trial_id": trial_id, "status": status},
                error=status,
            )
            return {"trial_id": trial_id, "status": status}
        if status == "running":
            _resume_running_trial(conn, trial_id)
            trial["status"] = "queued"
        task_service.record_work_item(
            task_id,
            f"trial:{trial_id}",
            WORK_ITEM_CHANNEL,
            "running",
            result={"trial_id": trial_id},
        )
        task_service.log(task_id, "info", f"候选 {trial_id} 开始回测")
        try:
            _move_to_running(conn, trial)
            start, end = parse_date_pair(
                trial["protocol"].get("research_window"), "research_window"
            )
            config = trial_config(trial)
        except ResearchWorkerError as exc:
            code = _error_code(exc)
            _fail_trial(conn, trial_id, code, str(exc))
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "failed",
                result={"trial_id": trial_id},
                error=str(exc),
            )
            return {"trial_id": trial_id, "status": "failed", "error_code": code, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 单候选失败不阻断同批其余候选
            code = _error_code(exc)
            _fail_trial(conn, trial_id, code, f"{type(exc).__name__}: {exc}")
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "failed",
                result={"trial_id": trial_id},
                error=str(exc),
            )
            return {"trial_id": trial_id, "status": "failed", "error_code": code, "error": str(exc)}

        deadline = time.monotonic() + timeout_seconds
        state = {"timed_out": False}

        def should_cancel() -> bool:
            if time.monotonic() >= deadline:
                state["timed_out"] = True
                return True
            return task_service.should_cancel(task_id)

        def on_progress(current: int, progress_total: int, message: str) -> None:
            # 只刷心跳与时间戳，避免每个调仓日写一条日志。
            task_service.progress(task_id, completed, total=total)

        active_runner = runner or _default_runner(conn, data_dir, trial)
        try:
            if runner is None and trial["protocol"].get("agent") is True:
                verify_inputs(conn, trial)
            options = dict(
                should_cancel=should_cancel,
                on_progress=on_progress,
                rebalance=resolve_rebalance(trial["protocol"], rebalance),
            )
            if runner is None:
                trial["_search_monitor"] = search_monitor(conn, trial)
            payload = dict(active_runner(config, start, end, **options))
            if trial["protocol"].get("agent") is True:
                base = StrategyConfig.from_dict(trial["baseline"])
                baseline_runner = runner or _default_runner(conn, data_dir, {**trial, "dsl": None})
                baseline = baseline_runner(base, start, end, **options)
                metrics = payload.setdefault("metrics", {})
                metrics["degraded"] = bool(metrics.get("degraded") or payload.get("degraded"))
                stat = psr(_returns_values(payload))
                if stat.status == "ok":
                    metrics.update(stat.details)
                reference = {**baseline["metrics"], "degraded": bool(baseline.get("degraded"))}
                metrics["baseline"] = reference
                metrics["comparison"] = compare(metrics, reference)
                metrics["attribution"] = attribution(payload.get("trades", []))
                metrics["baseline_attribution"] = attribution(baseline.get("trades", []))
                # Independent evaluation never enters the model context.
                if metrics["comparison"]["improved"]:
                    try:
                        metrics["promotion"] = evaluate_windows(
                            trial["protocol"], config, base, active_runner, baseline_runner, options
                        )
                    except BacktestCancelled:
                        raise
                    except (ValueError, RuntimeError) as exc:
                        # Keep holdout diagnostics out of the next round's model input.
                        metrics["promotion"] = {"eligible": False, "error_code": _error_code(exc)}
                    if trial["dsl"]:
                        metrics["promotion"]["requires_factor_review"] = True
                        metrics["promotion"]["eligible"] = False
                if runner is None:
                    verify_inputs(conn, trial)
                if should_cancel():
                    raise BacktestCancelled("研究任务已取消")
            if state["timed_out"]:
                raise BacktestCancelled("回测越过超时边界")
            saved = _persist_result(conn, trial_id, payload, data_dir=data_dir)
        except SearchPruned as exc:
            transition_trial(
                conn, trial_id, "cancelled", error_code="SEARCH_PRUNED", error_detail=str(exc)
            )
            outcome = {"trial_id": trial_id, "status": "pruned", "reason": str(exc)}
            task_service.record_work_item(
                task_id, f"trial:{trial_id}", WORK_ITEM_CHANNEL, "skipped", result=outcome
            )
            return outcome
        except BacktestCancelled as exc:
            if state["timed_out"] or not task_service.should_cancel(task_id):
                _fail_trial(conn, trial_id, "TIMEOUT", str(exc) or "回测超时")
                task_service.record_work_item(
                    task_id,
                    f"trial:{trial_id}",
                    WORK_ITEM_CHANNEL,
                    "failed",
                    result={"trial_id": trial_id},
                    error="TIMEOUT",
                )
                return {
                    "trial_id": trial_id,
                    "status": "failed",
                    "error_code": "TIMEOUT",
                    "halt": "timeout",
                }
            _cancel_trial(conn, trial_id, str(exc) or "用户取消")
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "cancelled",
                result={"trial_id": trial_id},
                error="CANCELLED",
            )
            return {"trial_id": trial_id, "status": "cancelled", "halt": "cancelled"}
        except Exception as exc:  # noqa: BLE001 - 单候选失败不阻断同批其余候选
            code = _error_code(exc)
            detail = f"{type(exc).__name__}: {exc}"
            _fail_trial(conn, trial_id, code, detail)
            task_service.record_work_item(
                task_id,
                f"trial:{trial_id}",
                WORK_ITEM_CHANNEL,
                "failed",
                result={"trial_id": trial_id},
                error=detail,
            )
            return {"trial_id": trial_id, "status": "failed", "error_code": code, "error": detail}
        task_service.record_work_item(
            task_id,
            f"trial:{trial_id}",
            WORK_ITEM_CHANNEL,
            "succeeded",
            row_count=1,
            result={"trial_id": trial_id, **saved},
        )
        return {"trial_id": trial_id, "status": "scored", "psr": saved["windows"]}


def reap_stale_tasks(
    *,
    connect_fn: Callable[[], Connection] = connect,
    timeout_seconds: int | None = None,
    lease_seconds: int | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """租约过期的研究任务置 abandoned，其活跃 trial 同步 failed/WORKER_LOST。"""
    configured = timeout_seconds or get_settings().research_trial_timeout_seconds
    lease = int(lease_seconds or max(int(configured) * 2, int(configured) + 600))
    abandoned: list[int] = []
    failed_trials = 0
    with connect_fn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
                SELECT task_id FROM task_run
                WHERE kind = %s AND status IN ('running', 'cancelling')
                  AND updated_at < now() - make_interval(secs => %s)
                ORDER BY task_id
                FOR UPDATE SKIP LOCKED
                LIMIT %s
                """,
            (TASK_KIND, lease, max(1, min(int(limit), 100))),
        )
        task_ids = [int(row["task_id"]) for row in cur.fetchall()]
        for task_id in task_ids:
            cur.execute(
                """
                    UPDATE task_run
                    SET status = 'abandoned',
                        error = COALESCE(error, '心跳租约过期：worker 疑似中断'),
                        finished_at = now(), next_retry_at = NULL, updated_at = now()
                    WHERE task_id = %s
                    """,
                (task_id,),
            )
            cur.execute(
                """
                    UPDATE research_trial
                    SET status = 'failed', error_code = 'WORKER_LOST',
                        error_detail = 'worker 心跳租约过期，任务被回收',
                        finished_at = COALESCE(finished_at, now())
                    WHERE task_id = %s
                      AND status IN ('received', 'validated', 'queued', 'running')
                    RETURNING trial_id
                    """,
                (task_id,),
            )
            failed_trials += len(cur.fetchall())
            cur.execute(
                """
                    UPDATE task_work_item
                    SET status = 'failed', error = 'WORKER_LOST', finished_at = now(),
                        updated_at = now()
                    WHERE task_id = %s AND status IN ('queued', 'running')
                    """,
                (task_id,),
            )
            cur.execute(
                "INSERT INTO task_log (task_id, level, message, detail) "
                "VALUES (%s, 'warning', %s, %s)",
                (
                    task_id,
                    "心跳租约过期，任务回收为僵尸；关联试验标记 WORKER_LOST",
                    Jsonb({"lease_seconds": lease}),
                ),
            )
            abandoned.append(task_id)
    return {"abandoned_task_ids": abandoned, "failed_trials": failed_trials}


def fail_trials_for_abandoned_task(conn: Connection, task_id: int) -> int:
    """人工置僵尸后同步 trial 终态；与自动回收保持同一错误码。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE research_trial
            SET status = 'failed', error_code = 'WORKER_LOST',
                error_detail = '任务被标记为僵尸，trial 中断',
                finished_at = COALESCE(finished_at, now())
            WHERE task_id = %s
              AND status IN ('received', 'validated', 'queued', 'running')
            """,
            (task_id,),
        )
        failed = cur.rowcount
        cur.execute(
            """
            UPDATE task_work_item
            SET status = 'failed', error = 'WORKER_LOST', finished_at = now(), updated_at = now()
            WHERE task_id = %s AND status IN ('queued', 'running')
            """,
            (task_id,),
        )
    return int(failed)


def trial_summary(conn: Connection, task_id: int) -> list[dict[str, Any]]:
    """调试/测试用：按工作项回看任务承载的候选与终态。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            sql.SQL(
                "SELECT w.unit_key, w.status AS work_status, t.trial_id, t.status AS trial_status, "
                "t.error_code FROM task_work_item w "
                "LEFT JOIN research_trial t ON t.trial_id = "
                "NULLIF(split_part(w.unit_key, ':', 2), '')::bigint "
                "WHERE w.task_id = %s AND w.channel = %s ORDER BY w.work_item_id"
            ),
            (task_id, WORK_ITEM_CHANNEL),
        )
        return [dict(row) for row in cur.fetchall()]
