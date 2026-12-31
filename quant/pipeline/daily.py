"""日终主链路编排（详细设计 §9）。

十二步：ingest → cross_check → adjust → factors → signals → publish → news →
confirm → hit_tracking → decision → llm_analysis → delivery。

- `news` 放在 publish 之后（票 62 的偏差：新闻要抓当日信号池的标的，publish 之后才齐备；
  票面原写「ingest 之后」，若提前只能抓全市场或昨日池）。
- 所有步骤幂等，崩溃恢复 = 重跑同一交易日（同一 data_snapshot_date 覆盖运行记录）。
- 每步可重试；失败策略：
  - ingest / factors / publish：重试后仍失败则中止后续步骤（run failed）
  - signals：失败出空榜 + 告警，继续后续步骤（run degraded）
  - cross_check / adjust / news / confirm / hit_tracking / decision / delivery：
  失败告警但继续（run degraded）
- `pipeline_run` 记录每次运行的状态与逐步结果；`logs/pipeline/<date>.jsonl` 追加全量事件。
- 后端步骤返回 detail 含 `warn=True` 时记为 ok-with-warning：链路继续、运行状态 degraded。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.core.params import bounded_int
from quant.experiment import ExperimentStore, PgExperimentStore
from quant.notify.base import NotifyMessage
from quant.notify.router import NotifyRouter
from quant.strategy.engine import Signal
from quant.strategy.store import StoredStrategy

STEP_NAMES = (
    "ingest",
    "cross_check",
    "adjust",
    "factors",
    "signals",
    "publish",
    "news",
    "confirm",
    "hit_tracking",
    "paper_portfolio",
    "strategy_health",
    "decision",
    "llm_analysis",
    "delivery",
    "alert_rules",
)
ABORT_ON_FAILURE = frozenset({"ingest", "factors", "publish"})
SOFT_FAILURE = frozenset(
    {
        "cross_check",
        "adjust",
        "news",
        "confirm",
        "hit_tracking",
        "paper_portfolio",
        "strategy_health",
        "decision",
        "llm_analysis",
        "delivery",
        "alert_rules",
    }
)

STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

STEP_OK = "ok"
STEP_WARN = "warn"
STEP_FAILED = "failed"
STEP_SKIPPED = "skipped"


def normalize_fund_flow_backfill_days(value: Any) -> int:
    """资金流回补仅允许 0～30 的整数，避免任务参数被静默截断。"""
    return bounded_int(value, name="fund_flow_backfill_days", minimum=0, maximum=30)


@dataclass
class PipelineSettings:
    """日终主链路参数。"""

    strategies: tuple[str, ...] = ()
    max_retries: int = 3
    retry_delay: float = 0.0
    cross_check_symbols: int = 5
    adjust_lookback_days: int = 30
    factor_lookback_days: int = 300
    alt_data: bool = True
    alt_symbol_limit: int = 50
    fund_flow_backfill_days: int = 0
    alt_per_symbol_timeout: int = 60
    daily_sync_workers: int = 6
    refresh_stock_list: bool = False
    hit_tracking: bool = True
    snapshot: bool = True
    news: bool = True
    news_lookback_days: int = 3
    news_limit: int = 20
    alert_webhook_url: str | None = None
    strategy_webhooks: Mapping[str, str] = field(default_factory=dict)
    notify_on_success: bool = False

    def __post_init__(self) -> None:
        if self.max_retries < 1:
            raise ValueError("max_retries 至少为 1")
        if self.retry_delay < 0:
            raise ValueError("retry_delay 不能为负")
        if self.cross_check_symbols < 0:
            raise ValueError("cross_check_symbols 不能为负")
        if self.factor_lookback_days < 20:
            raise ValueError("factor_lookback_days 至少 20 天")
        if self.alt_symbol_limit < 0:
            raise ValueError("alt_symbol_limit 不能为负")
        self.fund_flow_backfill_days = normalize_fund_flow_backfill_days(
            self.fund_flow_backfill_days
        )
        if self.alt_per_symbol_timeout < 0:
            raise ValueError("alt_per_symbol_timeout 不能为负")
        if self.daily_sync_workers < 1:
            raise ValueError("daily_sync_workers 至少为 1")
        if self.news_lookback_days < 1:
            raise ValueError("news_lookback_days 至少 1")
        if self.news_limit < 1:
            raise ValueError("news_limit 至少 1")


@dataclass
class PipelineContext:
    """步骤间共享上下文。"""

    trade_date: date
    data_snapshot_date: date
    mode: str = "manual"
    symbols: list[str] = field(default_factory=list)
    recompute_dates: list[date] = field(default_factory=list)
    signals: dict[int, list[Signal]] = field(default_factory=dict)
    strategy_names: dict[int, str] = field(default_factory=dict)
    filter_unavailable: dict[int, list[str]] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    should_cancel: Callable[[], bool] | None = field(default=None, repr=False)
    effective_configs: list[StoredStrategy] | None = field(default=None, repr=False)


class PipelineBackend(Protocol):
    """日终链路后端（真实数据源或测试替身）。"""

    def ingest(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def cross_check(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def adjust(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def factors(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def signals(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def publish(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def news(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def confirm(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def hit_tracking(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def paper_portfolio(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def strategy_health(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def decision(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def llm_analysis(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def delivery(self, ctx: PipelineContext) -> dict[str, Any]: ...

    def alert_rules(self, ctx: PipelineContext) -> dict[str, Any]: ...


@dataclass
class StepResult:
    """单步执行结果。"""

    name: str
    status: str
    attempts: int
    started_at: str
    finished_at: str
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "name": self.name,
                "status": self.status,
                "attempts": self.attempts,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "detail": self.detail,
                "error": self.error,
            }
        )


@dataclass
class PipelineResult:
    """一次日终运行的结果。"""

    run_id: int
    trade_date: date
    data_snapshot_date: date
    mode: str
    status: str
    steps: list[StepResult]
    signal_counts: dict[int, int]
    strategy_names: dict[int, str] = field(default_factory=dict)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_DONE, STATUS_DEGRADED)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "run_id": self.run_id,
                "trade_date": self.trade_date.isoformat(),
                "data_snapshot_date": self.data_snapshot_date.isoformat(),
                "mode": self.mode,
                "status": self.status,
                "steps": [step.to_dict() for step in self.steps],
                "signal_counts": {str(k): v for k, v in self.signal_counts.items()},
                "strategy_names": {str(k): v for k, v in self.strategy_names.items()},
                "error": self.error,
            }
        )


class PipelineRunStore(Protocol):
    """运行记录存储（PG 或内存）。"""

    def start(self, trade_date: date, snapshot_date: date, mode: str) -> int: ...

    def finish(self, result: PipelineResult) -> None: ...

    def log(self, trade_date: date, event: Mapping[str, Any]) -> None: ...


class FileEventLogger:
    """追加写 `logs/pipeline/<trade_date>.jsonl`。"""

    def __init__(self, log_dir: Path | None = None) -> None:
        self.log_dir = Path(log_dir) if log_dir is not None else Path("logs") / "pipeline"

    def log(self, trade_date: date, event: Mapping[str, Any]) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.log_dir / f"{trade_date.isoformat()}.jsonl"
        payload = {"ts": datetime.now().isoformat(), **jsonable(dict(event))}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


class PostgresRunStore:
    """pipeline_run 表读写；同 (trade_date, snapshot) 覆盖，支持崩溃后重跑。"""

    def __init__(self, conn: Connection, event_logger: FileEventLogger | None = None) -> None:
        self.conn = conn
        self.event_logger = event_logger or FileEventLogger()
        self._step_lock = threading.Lock()

    def start(self, trade_date: date, snapshot_date: date, mode: str) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pipeline_run
                  (trade_date, data_snapshot_date, mode, status, steps,
                   started_at, finished_at, error)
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
                (trade_date, snapshot_date, mode, STATUS_RUNNING),
            )
            row = cur.fetchone()
        if row is None:
            raise RuntimeError("pipeline_run 写入未返回 run_id")
        run_id = int(row[0])
        # 不在外部数据抓取期间持有 pipeline_run 行锁；启动记录立即可见、可取消。
        self.conn.commit()
        self.event_logger.log(
            trade_date,
            {"event": "run_start", "run_id": run_id, "mode": mode},
        )
        return run_id

    def record_step(self, run_id: int, step: StepResult) -> None:
        """逐步提交结果，同时提交该步骤后端写入，缩短事务与行锁持有时长。"""
        with self._step_lock, self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pipeline_run
                SET steps = COALESCE(steps, '[]'::jsonb) || %s::jsonb
                WHERE run_id = %s
                """,
                (json.dumps([step.to_dict()], ensure_ascii=False), run_id),
            )
        self.conn.commit()

    def rollback(self) -> None:
        """失败步骤不保留半笔数据库写入，并允许失败结果继续落库。"""
        self.conn.rollback()

    def finish(self, result: PipelineResult) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pipeline_run
                SET status = %s, steps = %s, finished_at = now(), error = %s
                WHERE run_id = %s
                """,
                (
                    result.status,
                    json.dumps([step.to_dict() for step in result.steps], ensure_ascii=False),
                    result.error,
                    result.run_id,
                ),
            )
        self.conn.commit()
        self.event_logger.log(
            result.trade_date,
            {
                "event": "run_finish",
                "run_id": result.run_id,
                "status": result.status,
                "error": result.error,
                "steps": {step.name: step.status for step in result.steps},
            },
        )

    def log(self, trade_date: date, event: Mapping[str, Any]) -> None:
        self.event_logger.log(trade_date, event)


class InMemoryRunStore:
    """测试用运行记录存储；可挂 FileEventLogger 验证落盘日志。"""

    def __init__(self, event_logger: FileEventLogger | None = None) -> None:
        self.runs: dict[tuple[date, date], dict[str, Any]] = {}
        self.events: list[tuple[date, dict[str, Any]]] = []
        self.event_logger = event_logger
        self._next_id = 1

    def start(self, trade_date: date, snapshot_date: date, mode: str) -> int:
        key = (trade_date, snapshot_date)
        existing = self.runs.get(key)
        run_id = existing["run_id"] if existing else self._next_id
        if existing is None:
            self._next_id += 1
        self.runs[key] = {
            "run_id": run_id,
            "trade_date": trade_date,
            "data_snapshot_date": snapshot_date,
            "mode": mode,
            "status": STATUS_RUNNING,
            "steps": [],
            "error": None,
        }
        self.events.append((trade_date, {"event": "run_start", "run_id": run_id}))
        self._log_event(trade_date, {"event": "run_start", "run_id": run_id, "mode": mode})
        return run_id

    def finish(self, result: PipelineResult) -> None:
        key = (result.trade_date, result.data_snapshot_date)
        row = self.runs[key]
        row.update(
            {
                "status": result.status,
                "steps": [step.to_dict() for step in result.steps],
                "error": result.error,
            }
        )
        self.events.append((result.trade_date, {"event": "run_finish", "status": result.status}))
        self._log_event(
            result.trade_date,
            {
                "event": "run_finish",
                "run_id": result.run_id,
                "status": result.status,
                "error": result.error,
                "steps": {step.name: step.status for step in result.steps},
            },
        )

    def log(self, trade_date: date, event: Mapping[str, Any]) -> None:
        self.events.append((trade_date, dict(event)))
        self._log_event(trade_date, event)

    def _log_event(self, trade_date: date, event: Mapping[str, Any]) -> None:
        if self.event_logger is not None:
            self.event_logger.log(trade_date, event)


class Notifier(Protocol):
    """告警出口。"""

    def send(self, webhook: str, text: str) -> bool: ...


class DailyPipeline:
    """日终 10 步编排器。"""

    def __init__(
        self,
        backend: PipelineBackend,
        settings: PipelineSettings | None = None,
        *,
        run_store: PipelineRunStore | None = None,
        notifier: Notifier | None = None,
        notify_router: NotifyRouter | None = None,
        conn: Connection | None = None,
        log_dir: Path | None = None,
        experiment_store: ExperimentStore | None = None,
        parallel_backend_factory: Callable[[], PipelineBackend] | None = None,
    ) -> None:
        self.backend = backend
        self.settings = settings or PipelineSettings()
        self.notifier = notifier
        self.notify_router = notify_router
        if run_store is None:
            if conn is None:
                raise ValueError("必须提供 run_store 或 conn")
            run_store = PostgresRunStore(conn, FileEventLogger(log_dir))
        self.run_store = run_store
        self.log_dir = log_dir
        self.experiment_store = experiment_store
        self.parallel_backend_factory = parallel_backend_factory
        self._record_lock = threading.Lock()
        if self.experiment_store is None and conn is not None:
            self.experiment_store = PgExperimentStore(conn)

    def run(
        self,
        trade_date: date,
        *,
        mode: str = "manual",
        should_cancel: Callable[[], bool] | None = None,
        on_step: Callable[[int, int, StepResult], None] | None = None,
    ) -> PipelineResult:
        snapshot = trade_date
        ctx = PipelineContext(
            trade_date=trade_date,
            data_snapshot_date=snapshot,
            mode=mode,
            recompute_dates=[trade_date],
            should_cancel=should_cancel,
        )
        run_id = self.run_store.start(trade_date, snapshot, mode)
        ctx.details["run_id"] = run_id
        steps: list[StepResult] = []
        aborted = False
        cancelled = False
        degraded = False
        error: str | None = None

        parallel_results: dict[str, StepResult] = {}
        for name in STEP_NAMES:
            if aborted or cancelled:
                steps.append(self._skipped(name))
                continue
            result = parallel_results.pop(name, None)
            if result is None:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    error = "用户取消，当前及后续步骤未执行"
                    steps.append(self._skipped(name))
                    continue
                if (
                    name == "news"
                    and self.parallel_backend_factory is not None
                    and self.settings.news
                    and self.settings.hit_tracking
                ):
                    parallel_results = self._run_parallel_steps(
                        ("news", "hit_tracking"), ctx, on_step
                    )
                    result = parallel_results.pop("news")
                else:
                    result = self._execute_step(name, ctx, on_step)

            steps.append(result)
            if result.status == STEP_SKIPPED and should_cancel is not None and should_cancel():
                cancelled = True
                error = "用户取消，当前及后续步骤未执行"
            if result.status == STEP_FAILED:
                if name in ABORT_ON_FAILURE:
                    aborted = True
                    error = f"{name} 失败：{result.error}"
                elif name == "signals":
                    degraded = True
                    ctx.signals = {}
                else:
                    degraded = True
            elif result.status == STEP_WARN:
                degraded = True

        status = (
            STATUS_CANCELLED
            if cancelled
            else STATUS_FAILED
            if aborted
            else (STATUS_DEGRADED if degraded else STATUS_DONE)
        )
        steps.sort(key=lambda step: STEP_NAMES.index(step.name))
        result = PipelineResult(
            run_id=run_id,
            trade_date=trade_date,
            data_snapshot_date=snapshot,
            mode=mode,
            status=status,
            steps=steps,
            signal_counts={sid: len(sigs) for sid, sigs in ctx.signals.items()},
            strategy_names=dict(ctx.strategy_names),
            error=error,
        )
        self.run_store.finish(result)
        self._record_experiment(result)
        self._alert_if_needed(result)
        self._notify_success(result, ctx)
        return result

    def _record_experiment(self, result: PipelineResult) -> None:
        """experiment_log 失败不影响主链路（run_key 幂等，重跑覆盖摘要）。"""
        if self.experiment_store is None:
            return
        try:
            self.experiment_store.record_pipeline(result)
        except Exception as exc:  # noqa: BLE001 - 登记失败不改变链路结果
            logger.error("experiment_log 写入失败：{}", exc)

    def _execute_step(
        self,
        name: str,
        ctx: PipelineContext,
        on_step: Callable[[int, int, StepResult], None] | None,
        *,
        backend: PipelineBackend | None = None,
    ) -> StepResult:
        result = self._run_step(name, ctx, backend=backend)
        if backend is not None and backend is not self.backend:
            settle_name = "rollback" if result.status == STEP_FAILED else "commit"
            settle = getattr(backend, settle_name, None)
            if callable(settle):
                settle()
        with self._record_lock:
            # 先提交业务写入与步骤记录，再推进任务状态，避免页面先于数据落库。
            record_step = getattr(self.run_store, "record_step", None)
            if callable(record_step):
                record_step(int(ctx.details["run_id"]), result)
            steps_index = STEP_NAMES.index(name)
            self.run_store.log(
                ctx.trade_date,
                {"event": "step", "run_id": int(ctx.details["run_id"]), **result.to_dict()},
            )
            if on_step is not None:
                on_step(steps_index + 1, len(STEP_NAMES), result)
        return result

    def _run_parallel_steps(
        self,
        names: tuple[str, ...],
        ctx: PipelineContext,
        on_step: Callable[[int, int, StepResult], None] | None,
    ) -> dict[str, StepResult]:
        """执行互不依赖的软步骤；每个分支使用独立后端和数据库连接。"""
        factory = self.parallel_backend_factory
        assert factory is not None

        def execute(name: str) -> tuple[str, StepResult]:
            branch_backend = factory()
            try:
                return name, self._execute_step(name, ctx, on_step, backend=branch_backend)
            finally:
                close = getattr(branch_backend, "close", None)
                if callable(close):
                    close()

        with ThreadPoolExecutor(max_workers=len(names), thread_name_prefix="pipeline-step") as pool:
            return dict(pool.map(execute, names))

    def _run_step(
        self, name: str, ctx: PipelineContext, *, backend: PipelineBackend | None = None
    ) -> StepResult:
        started = datetime.now().isoformat()
        attempts = 0
        last_error: Exception | None = None
        func: Callable[[PipelineContext], dict[str, Any]] = getattr(backend or self.backend, name)

        while attempts < self.settings.max_retries:
            attempts += 1
            try:
                detail = func(ctx) or {}
                status = STEP_WARN if detail.get("warn") else STEP_OK
                return StepResult(
                    name=name,
                    status=status,
                    attempts=attempts,
                    started_at=started,
                    finished_at=datetime.now().isoformat(),
                    detail=dict(detail),
                )
            except Exception as exc:  # noqa: BLE001 - 步骤失败需要记录并决定策略
                rollback = getattr(self.run_store, "rollback", None)
                if (backend is None or backend is self.backend) and callable(rollback):
                    rollback()
                if ctx.should_cancel is not None and ctx.should_cancel():
                    return StepResult(
                        name=name,
                        status=STEP_SKIPPED,
                        attempts=attempts,
                        started_at=started,
                        finished_at=datetime.now().isoformat(),
                        error="用户取消",
                    )
                last_error = exc
                logger.warning(
                    "{} 第 {}/{} 次失败：{}: {}",
                    name,
                    attempts,
                    self.settings.max_retries,
                    type(exc).__name__,
                    exc,
                )
                if attempts < self.settings.max_retries and self.settings.retry_delay:
                    time.sleep(self.settings.retry_delay)

        assert last_error is not None
        if name in SOFT_FAILURE or name == "signals":
            logger.error("{} 失败（降级继续）：{}", name, last_error)
        else:
            logger.error("{} 失败（中止链路）：{}", name, last_error)
        return StepResult(
            name=name,
            status=STEP_FAILED,
            attempts=attempts,
            started_at=started,
            finished_at=datetime.now().isoformat(),
            error=f"{type(last_error).__name__}: {last_error}",
        )

    @staticmethod
    def _skipped(name: str) -> StepResult:
        now = datetime.now().isoformat()
        return StepResult(
            name=name,
            status=STEP_SKIPPED,
            attempts=0,
            started_at=now,
            finished_at=now,
        )

    def _alert_if_needed(self, result: PipelineResult) -> None:
        failed = [step for step in result.steps if step.status in (STEP_FAILED, STEP_WARN)]
        if not failed and result.status == STATUS_DONE:
            return
        webhook = self.settings.alert_webhook_url
        if self.notify_router is None and not webhook and not self.settings.strategy_webhooks:
            return
        lines = [f"日终链路 {result.trade_date} {result.status}（{result.mode}）"]
        for step in failed:
            lines.append(f"- {step.name}: {step.status} {step.error or ''}".rstrip())
        if result.error:
            lines.append(f"error: {result.error}")
        text = "\n".join(lines)
        if self.notify_router is not None:
            title = f"日终链路 {result.trade_date} {result.status}"
            self._send_via_router("alert", title, text, result)
        elif self.notifier is not None and webhook:
            try:
                self.notifier.send(webhook, text)
            except Exception as exc:  # noqa: BLE001 - 告警失败不影响主链路
                logger.error("告警发送失败：{}", exc)
        for name in sorted(self.settings.strategy_webhooks):
            self.alert_strategy(name, text)

    def _send_via_router(self, kind: str, title: str, text: str, result: PipelineResult) -> None:
        assert self.notify_router is not None
        try:
            report = self.notify_router.send(
                NotifyMessage(
                    kind=kind,
                    title=title,
                    text=text,
                    trade_date=result.trade_date,
                    dedupe_key=f"{kind}:{result.trade_date}:{result.run_id}",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响主链路
            logger.error("通知路由失败：{}", exc)
            return
        for item in report.results:
            if not item.ok:
                logger.warning("通知通道 {} 失败：{}", item.channel, item.detail)

    def _notify_success(self, result: PipelineResult, ctx: PipelineContext) -> None:
        """成功运行推送榜单摘要（按策略机器人路由；未配置则全局汇总）。"""
        if not self.settings.notify_on_success:
            return
        if result.status != STATUS_DONE:
            return
        # 票 61：delivery 已把决策仪表盘经 NotifyRouter 发过一次，避免重复推送
        if ctx.details.get("report_sent"):
            return
        summary = self._signal_summary_lines(result)
        if not summary:
            return

        routed = {
            name: sid
            for sid, name in result.strategy_names.items()
            if name in self.settings.strategy_webhooks
        }
        if routed:
            for name, sid in routed.items():
                count = result.signal_counts.get(sid, 0)
                text = (
                    f"日终链路 {result.trade_date} done（{result.mode}）\n策略 {name}：{count} 只"
                )
                self.alert_strategy(name, text)
            return

        webhook = self.settings.alert_webhook_url
        if self.notify_router is None and (self.notifier is None or not webhook):
            return
        header = f"日终链路 {result.trade_date} done（{result.mode}）"
        body = "\n".join([header, *summary])
        if self.notify_router is not None:
            self._send_via_router("report", header, "\n".join(summary), result)
        else:
            if self.notifier is None or not webhook:
                return
            try:
                self.notifier.send(webhook, body)
            except Exception as exc:  # noqa: BLE001 - 成功通知失败不影响主链路
                logger.error("成功通知发送失败：{}", exc)

    def _signal_summary_lines(self, result: PipelineResult) -> list[str]:
        lines: list[str] = []
        for sid, count in sorted(result.signal_counts.items()):
            name = result.strategy_names.get(sid, f"#{sid}")
            lines.append(f"- {name}：{count} 只")
        return lines

    def alert_strategy(self, strategy_name: str, text: str) -> bool:
        """按策略路由告警（一策略一机器人），未配置则回落全局 webhook。"""
        if self.notifier is None:
            return False
        webhook = self.settings.strategy_webhooks.get(
            strategy_name, self.settings.alert_webhook_url
        )
        if not webhook:
            return False
        try:
            return bool(self.notifier.send(webhook, text))
        except Exception as exc:  # noqa: BLE001
            logger.error("策略告警发送失败 {}：{}", strategy_name, exc)
            return False
