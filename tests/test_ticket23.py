"""票 23 测试：日终主链路 8 步编排（详细设计 §9）。"""

from __future__ import annotations

import json
import threading
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.pipeline import (
    ABORT_ON_FAILURE,
    STEP_NAMES,
    DailyPipeline,
    FileEventLogger,
    InMemoryRunStore,
    PipelineContext,
    PipelineSettings,
    PostgresRunStore,
    RecordingNotifier,
    augment_reason_codes,
    market_context,
    market_summary,
)
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.reasons import (
    TAG_CONSECUTIVE,
    TAG_LHB,
    TAG_LIMIT_BREAK,
    TAG_LIMIT_UP,
    TAG_SENTIMENT,
)
from quant.strategy.engine import Signal

T0 = date(2026, 10, 29)


def signal(symbol: str, rank: int, *, reasons: list[str] | None = None) -> Signal:
    return Signal(
        trade_date=T0,
        symbol=symbol,
        rank=rank,
        score=1.0 - rank * 0.1,
        weight=0.2,
        factor_contributions={"mom20": 0.3},
        reason_codes=list(reasons or ["mom20"]),
    )


class FakeBackend:
    """11 步替身：可注入失败次数、崩溃点与告警。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        fail: dict[str, int] | None = None,
        crash_at: str | None = None,
        warn: set[str] | None = None,
        crash_error: type[BaseException] = KeyboardInterrupt,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.fail = dict(fail or {})
        self.crash_at = crash_at
        self.warn = set(warn or ())
        self.crash_error = crash_error
        self.calls: list[str] = []
        self.attempts: Counter[str] = Counter()

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        self.attempts[name] += 1
        if self.crash_at == name:
            self.crash_at = None
            raise self.crash_error(name)
        limit = self.fail.get(name, 0)
        if limit == -1 or self.attempts[name] <= limit:
            raise RuntimeError(f"{name} boom")

    def ingest(self, ctx: PipelineContext) -> dict:
        self._enter("ingest")
        ctx.symbols = ["600000.SH", "000001.SZ"]
        self._write("ingest.json", {"symbols": ctx.symbols})
        return {"symbols": 2, "written": 4, "failed": 0}

    def cross_check(self, ctx: PipelineContext) -> dict:
        self._enter("cross_check")
        detail = {"gaps": 0, "filled": 0}
        if "cross_check" in self.warn:
            detail["warn"] = True
            detail["discrepancies"] = 1
        return detail

    def adjust(self, ctx: PipelineContext) -> dict:
        self._enter("adjust")
        ctx.recompute_dates = [ctx.trade_date]
        return {"events": 0, "recompute_dates": 1}

    def factors(self, ctx: PipelineContext) -> dict:
        self._enter("factors")
        self._write("factors.json", {"dates": [d.isoformat() for d in ctx.recompute_dates]})
        return {"factors": 5, "rows": 10}

    def signals(self, ctx: PipelineContext) -> dict:
        self._enter("signals")
        ctx.signals = {
            1: [signal("600000.SH", 1), signal("000001.SZ", 2)],
            2: [],
        }
        ctx.strategy_names = {1: "alpha", 2: "beta"}
        return {"strategies": 2, "signals": 2}

    def publish(self, ctx: PipelineContext) -> dict:
        self._enter("publish")
        payload = {
            str(sid): [sig.to_dict() for sig in sigs] for sid, sigs in sorted(ctx.signals.items())
        }
        self._write("signals.json", payload)
        return {"published": {name: 2 for name in ctx.strategy_names.values()}}

    def news(self, ctx: PipelineContext) -> dict:
        self._enter("news")
        return {"skipped": True, "reason": "测试替身不抓新闻"}

    def confirm(self, ctx: PipelineContext) -> dict:
        self._enter("confirm")
        return {"generated": {"alpha": 2}, "backfilled": {"alpha": 1}, "failures": {}}

    def hit_tracking(self, ctx: PipelineContext) -> dict:
        self._enter("hit_tracking")
        return {"n_rows": 8, "updated_signals": 2}

    def paper_portfolio(self, ctx: PipelineContext) -> dict:
        self._enter("paper_portfolio")
        return {"portfolios": 2, "nav_days": 180, "failed": 0}

    def strategy_health(self, ctx: PipelineContext) -> dict:
        self._enter("strategy_health")
        return {"evaluated": 2, "ok": 2, "watch": 0, "alert": 0}

    def decision(self, ctx: PipelineContext) -> dict:
        self._enter("decision")
        return {"cards": 2, "conclusions": {"关注": 1, "观望": 1}, "degraded": 0, "changed": True}

    def llm_analysis(self, ctx: PipelineContext) -> dict:
        self._enter("llm_analysis")
        return {"status": "disabled", "skipped": True, "count": 0, "committed": 0}

    def delivery(self, ctx: PipelineContext) -> dict:
        self._enter("delivery")
        path = self._write(
            "snapshot.json",
            {
                str(sid): [sig.to_dict() for sig in sigs]
                for sid, sigs in sorted(ctx.signals.items())
            },
        )
        return {"snapshot": str(path)}

    def alert_rules(self, ctx: PipelineContext) -> dict:
        self._enter("alert_rules")
        return {"evaluated": 3, "emitted": 0, "skipped": 3}

    def _write(self, name: str, payload: object) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / name
        path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        return path


def build(
    tmp_path: Path,
    backend: FakeBackend,
    *,
    settings: PipelineSettings | None = None,
    notifier: RecordingNotifier | None = None,
) -> tuple[DailyPipeline, InMemoryRunStore, Path]:
    log_dir = tmp_path / "logs"
    store = InMemoryRunStore(FileEventLogger(log_dir))
    pipeline = DailyPipeline(
        backend,
        settings or PipelineSettings(),
        run_store=store,
        notifier=notifier,
    )
    return pipeline, store, log_dir


def read_events(log_dir: Path, day: date = T0) -> list[dict]:
    path = log_dir / f"{day.isoformat()}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# ---- 验收 1：手动触发单日全链路成功出榜单 ----


def test_single_day_full_run_outputs_board(tmp_path):
    backend = FakeBackend(tmp_path / "out")
    pipeline, store, log_dir = build(tmp_path, backend)

    result = pipeline.run(T0)

    assert result.ok
    assert result.status == "done"
    assert result.mode == "manual"
    assert [step.name for step in result.steps] == list(STEP_NAMES)
    assert all(step.status == "ok" for step in result.steps)
    assert all(step.attempts == 1 for step in result.steps)
    assert result.signal_counts == {1: 2, 2: 0}
    assert result.strategy_names == {1: "alpha", 2: "beta"}
    assert result.error is None

    snapshot = tmp_path / "out" / "snapshot.json"
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert [item["symbol"] for item in payload["1"]] == ["600000.SH", "000001.SZ"]
    assert payload["2"] == []

    row = store.runs[(T0, T0)]
    assert row["status"] == "done"
    assert [step["name"] for step in row["steps"]] == list(STEP_NAMES)

    events = read_events(log_dir)
    assert events[0]["event"] == "run_start"
    assert events[-1]["event"] == "run_finish"
    step_events = [event for event in events if event["event"] == "step"]
    assert [event["name"] for event in step_events] == list(STEP_NAMES)
    assert result.to_dict()["signal_counts"] == {"1": 2, "2": 0}


def test_news_and_hit_tracking_run_in_parallel_with_independent_backends(tmp_path):
    barrier = threading.Barrier(2)
    branches: list[FakeBackend] = []

    class ParallelBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__(tmp_path / "parallel")
            self.closed = False

        def news(self, ctx):
            barrier.wait(timeout=2)
            return super().news(ctx)

        def hit_tracking(self, ctx):
            barrier.wait(timeout=2)
            return super().hit_tracking(ctx)

        def close(self):
            self.closed = True

    def factory() -> FakeBackend:
        branch = ParallelBackend()
        branches.append(branch)
        return branch

    store = InMemoryRunStore(FileEventLogger(tmp_path / "logs"))
    pipeline = DailyPipeline(
        FakeBackend(tmp_path / "out"),
        PipelineSettings(),
        run_store=store,
        parallel_backend_factory=factory,
    )
    result = pipeline.run(T0)

    assert result.ok
    assert [step.name for step in result.steps] == list(STEP_NAMES)
    assert len(branches) == 2
    assert all(branch.closed for branch in branches)
    assert {call for branch in branches for call in branch.calls} == {"news", "hit_tracking"}


# ---- 验收 2：同日重跑两次结果一致（幂等） ----


def test_same_day_rerun_is_idempotent(tmp_path):
    backend = FakeBackend(tmp_path / "out")
    pipeline, store, _ = build(tmp_path, backend)

    first = pipeline.run(T0)
    snapshot_first = (tmp_path / "out" / "snapshot.json").read_bytes()
    signs_first = (tmp_path / "out" / "signals.json").read_bytes()

    second = pipeline.run(T0)

    assert second.run_id == first.run_id
    assert second.status == first.status == "done"
    assert second.signal_counts == first.signal_counts
    assert (tmp_path / "out" / "snapshot.json").read_bytes() == snapshot_first
    assert (tmp_path / "out" / "signals.json").read_bytes() == signs_first
    assert len(store.runs) == 1
    assert [step.name for step in second.steps] == list(STEP_NAMES)


# ---- 验收 3：中途崩溃后重跑能恢复且结果一致 ----


def test_crash_then_rerun_recovers_and_matches_clean_run(tmp_path):
    crashing = FakeBackend(tmp_path / "crash", crash_at="factors")
    pipeline, store, _ = build(tmp_path, crashing)

    with pytest.raises(KeyboardInterrupt):
        pipeline.run(T0)

    row = store.runs[(T0, T0)]
    assert row["status"] == "running"
    assert "factors" in crashing.calls
    assert not (tmp_path / "crash" / "snapshot.json").exists()
    assert not any(event["event"] == "run_finish" for event in store.events[0][1:])

    recovered = pipeline.run(T0)
    assert recovered.status == "done"
    assert [step.name for step in recovered.steps] == list(STEP_NAMES)

    clean_dir = tmp_path / "clean"
    clean_pipeline, _, _ = build(tmp_path / "clean-root", FakeBackend(clean_dir))
    clean_pipeline.run(T0)

    assert (tmp_path / "crash" / "snapshot.json").read_bytes() == (
        clean_dir / "snapshot.json"
    ).read_bytes()
    assert store.runs[(T0, T0)]["status"] == "done"


def test_crash_on_publish_leaves_running_then_rerun(tmp_path):
    backend = FakeBackend(tmp_path / "out", crash_at="publish")
    pipeline, store, _ = build(tmp_path, backend)

    with pytest.raises(KeyboardInterrupt):
        pipeline.run(T0)
    assert store.runs[(T0, T0)]["status"] == "running"

    result = pipeline.run(T0)
    assert result.status == "done"
    assert store.runs[(T0, T0)]["status"] == "done"


# ---- 验收 4：每步失败处理与日志齐全 ----


def test_ingest_failure_aborts_and_skips_rest(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(alert_webhook_url="https://hook/global", max_retries=2)
    backend = FakeBackend(tmp_path / "out", fail={"ingest": -1})
    pipeline, store, _ = build(tmp_path, backend, settings=settings, notifier=notifier)

    result = pipeline.run(T0)

    assert result.status == "failed"
    assert not result.ok
    assert result.error is not None and "ingest" in result.error
    assert backend.attempts["ingest"] == 2
    statuses = {step.name: step.status for step in result.steps}
    assert statuses["ingest"] == "failed"
    assert all(statuses[name] == "skipped" for name in STEP_NAMES[1:])
    assert backend.calls == ["ingest", "ingest"]
    assert not (tmp_path / "out" / "snapshot.json").exists()
    assert len(notifier.messages) == 1
    assert "failed" in notifier.messages[0][1]
    assert store.runs[(T0, T0)]["status"] == "failed"


def test_cancel_inside_step_does_not_retry_or_report_failure(tmp_path):
    backend = FakeBackend(tmp_path / "out", fail={"ingest": -1})
    pipeline, _, _ = build(tmp_path, backend, settings=PipelineSettings(max_retries=3))

    result = pipeline.run(T0, should_cancel=lambda: backend.attempts["ingest"] > 0)

    assert result.status == "cancelled"
    assert backend.attempts["ingest"] == 1
    assert result.steps[0].status == "skipped"
    assert all(step.status == "skipped" for step in result.steps)


def test_signals_failure_degrades_to_empty_board(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(alert_webhook_url="https://hook/global", max_retries=1)
    backend = FakeBackend(tmp_path / "out", fail={"signals": -1})
    pipeline, _, _ = build(tmp_path, backend, settings=settings, notifier=notifier)

    result = pipeline.run(T0)

    assert result.status == "degraded"
    assert result.ok
    assert result.signal_counts == {}
    assert "publish" in backend.calls and "delivery" in backend.calls
    snapshot = json.loads((tmp_path / "out" / "snapshot.json").read_text(encoding="utf-8"))
    assert snapshot == {}
    assert len(notifier.messages) == 1


def test_soft_step_failure_degrades_but_continues(tmp_path):
    backend = FakeBackend(tmp_path / "out", fail={"cross_check": -1})
    pipeline, _, _ = build(tmp_path, backend)

    result = pipeline.run(T0)

    assert result.status == "degraded"
    statuses = {step.name: step.status for step in result.steps}
    assert statuses["cross_check"] == "failed"
    assert statuses["publish"] == "ok"
    assert statuses["delivery"] == "ok"
    assert (tmp_path / "out" / "snapshot.json").exists()


def test_publish_failure_is_abort(tmp_path):
    backend = FakeBackend(tmp_path / "out", fail={"publish": -1})
    pipeline, _, _ = build(tmp_path, backend, settings=PipelineSettings(max_retries=1))

    result = pipeline.run(T0)

    assert result.status == "failed"
    statuses = {step.name: step.status for step in result.steps}
    assert statuses["publish"] == "failed"
    assert statuses["hit_tracking"] == "skipped"
    assert statuses["delivery"] == "skipped"
    assert "publish" in ABORT_ON_FAILURE


def test_retry_then_success_records_attempts(tmp_path):
    backend = FakeBackend(tmp_path / "out", fail={"factors": 2})
    pipeline, _, _ = build(tmp_path, backend, settings=PipelineSettings(max_retries=3))

    result = pipeline.run(T0)

    assert result.status == "done"
    factors = next(step for step in result.steps if step.name == "factors")
    assert factors.attempts == 3
    assert backend.attempts["factors"] == 3


def test_warn_step_marks_degraded_and_alerts(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(alert_webhook_url="https://hook/global")
    backend = FakeBackend(tmp_path / "out", warn={"cross_check"})
    pipeline, _, log_dir = build(tmp_path, backend, settings=settings, notifier=notifier)

    result = pipeline.run(T0)

    assert result.status == "degraded"
    cross = next(step for step in result.steps if step.name == "cross_check")
    assert cross.status == "warn"
    assert cross.detail["discrepancies"] == 1
    assert len(notifier.messages) == 1
    events = read_events(log_dir)
    step_events = [event for event in events if event["event"] == "step"]
    assert any(
        event["name"] == "cross_check" and event["status"] == "warn" for event in step_events
    )


def test_alert_failure_does_not_break_run(tmp_path):
    notifier = RecordingNotifier()
    notifier.fail = True
    settings = PipelineSettings(alert_webhook_url="https://hook/global")
    backend = FakeBackend(tmp_path / "out", fail={"cross_check": -1})
    pipeline, _, _ = build(tmp_path, backend, settings=settings, notifier=notifier)

    result = pipeline.run(T0)
    assert result.status == "degraded"


# ---- 验收 5：入选原因标签随榜单输出 ----


def test_market_context_tags():
    conn, cursor = _mock_conn()
    cursor.fetchall.side_effect = [
        [("600000.SH", "zt", 3), ("000001.SZ", "zb", 1)],
        [("600000.SH",)],
    ]

    tags = market_context(conn, T0, ["600000.SH", "000001.SZ"])

    assert tags["600000.SH"] == [TAG_LIMIT_UP, TAG_CONSECUTIVE, TAG_SENTIMENT, TAG_LHB]
    assert tags["000001.SZ"] == [TAG_LIMIT_BREAK]
    assert conn.cursor.called


def test_augment_reason_codes_keeps_factor_tags_first_and_dedupes():
    conn, cursor = _mock_conn()
    cursor.fetchall.side_effect = [
        [("600000.SH", "zt", 2)],
        [],
    ]
    signals = [signal("600000.SH", 1, reasons=[TAG_LIMIT_UP, "mom20"])]

    enriched = augment_reason_codes(conn, T0, signals)

    assert enriched[0].reason_codes == [TAG_LIMIT_UP, "mom20", TAG_CONSECUTIVE, TAG_SENTIMENT]
    assert enriched[0].symbol == "600000.SH"


def test_market_summary_counts():
    conn, cursor = _mock_conn()
    cursor.fetchall.return_value = [("zt", 42), ("zb", 7)]
    assert market_summary(conn, T0) == {"limit_up": 42, "limit_break": 7}


def test_snapshot_carries_reason_tags(tmp_path):
    backend = DefaultBackend(MagicMock(spec=Connection), tmp_path, PipelineSettings())
    ctx = PipelineContext(trade_date=T0, data_snapshot_date=T0)
    ctx.strategy_names = {1: "alpha"}
    ctx.signals = {1: [signal("600000.SH", 1, reasons=["mom20", TAG_LIMIT_UP, TAG_LHB])]}

    path = backend._write_snapshot(ctx)  # noqa: SLF001

    frame = pd.read_parquet(path)
    assert frame.loc[0, "reason_codes"] == json.dumps(
        ["mom20", TAG_LIMIT_UP, TAG_LHB], ensure_ascii=False
    )
    summary = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    assert summary["signals"] == {"alpha": 1}
    assert summary["data_snapshot_date"] == T0.isoformat()


# ---- 成功推送 / 运行记录 / 参数校验 ----


def test_notify_success_routes_per_strategy(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(
        notify_on_success=True,
        alert_webhook_url="https://hook/global",
        strategy_webhooks={"alpha": "https://hook/alpha", "beta": "https://hook/beta"},
    )
    pipeline, _, _ = build(
        tmp_path, FakeBackend(tmp_path / "out"), settings=settings, notifier=notifier
    )

    result = pipeline.run(T0)

    assert result.status == "done"
    routes = dict(notifier.messages)
    assert set(routes) == {"https://hook/alpha", "https://hook/beta"}
    assert "alpha" in routes["https://hook/alpha"] and "2 只" in routes["https://hook/alpha"]
    assert "beta" in routes["https://hook/beta"] and "0 只" in routes["https://hook/beta"]


def test_notify_success_falls_back_to_global_summary(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(notify_on_success=True, alert_webhook_url="https://hook/global")
    pipeline, _, _ = build(
        tmp_path, FakeBackend(tmp_path / "out"), settings=settings, notifier=notifier
    )

    pipeline.run(T0)

    assert len(notifier.messages) == 1
    webhook, text = notifier.messages[0]
    assert webhook == "https://hook/global"
    assert "alpha" in text and "beta" in text


def test_notify_success_disabled_or_degraded(tmp_path):
    notifier = RecordingNotifier()
    settings = PipelineSettings(alert_webhook_url="https://hook/global")
    pipeline, _, _ = build(
        tmp_path, FakeBackend(tmp_path / "out"), settings=settings, notifier=notifier
    )
    pipeline.run(T0)
    assert notifier.messages == []

    notifier2 = RecordingNotifier()
    settings2 = PipelineSettings(notify_on_success=True, alert_webhook_url="https://hook/fail")
    backend2 = FakeBackend(tmp_path / "out2", fail={"cross_check": -1})
    pipeline2, _, _ = build(tmp_path, backend2, settings=settings2, notifier=notifier2)
    pipeline2.run(T0)
    assert len(notifier2.messages) == 1
    webhook, text = notifier2.messages[0]
    assert webhook == "https://hook/fail"
    assert "degraded" in text and "cross_check" in text


def test_postgres_run_store_upsert_and_finish():
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    cursor.fetchone.return_value = (7,)
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    logger = MagicMock(spec=FileEventLogger)
    store = PostgresRunStore(conn, logger)

    run_id = store.start(T0, T0, "scheduled")

    assert run_id == 7
    sql = cursor.execute.call_args_list[0].args[0]
    assert "ON CONFLICT (trade_date, data_snapshot_date) DO UPDATE" in sql
    conn.commit.assert_called_once_with()
    logger.log.assert_called()

    ctx = PipelineContext(trade_date=T0, data_snapshot_date=T0)
    ctx.strategy_names = {1: "alpha"}
    ctx.signals = {1: [signal("600000.SH", 1)]}
    result = pipeline_result(run_id, ctx)
    cursor.reset_mock()
    store.record_step(run_id, result.steps[0])
    sql, params = cursor.execute.call_args.args
    assert "steps = COALESCE(steps" in sql
    assert params[1] == run_id
    assert conn.commit.call_count == 2

    cursor.reset_mock()
    store.finish(result)

    sql, params = cursor.execute.call_args.args
    assert "UPDATE pipeline_run" in sql
    assert params[0] == "done" and params[3] == 7


def test_pipeline_settings_validation():
    with pytest.raises(ValueError):
        PipelineSettings(max_retries=0)
    with pytest.raises(ValueError):
        PipelineSettings(retry_delay=-1)
    with pytest.raises(ValueError):
        PipelineSettings(cross_check_symbols=-1)
    with pytest.raises(ValueError):
        PipelineSettings(factor_lookback_days=5)


def test_missing_run_store_and_conn_raises():
    with pytest.raises(ValueError):
        DailyPipeline(FakeBackend(Path("/tmp/unused")), PipelineSettings())


def test_file_event_logger_appends(tmp_path):
    logger = FileEventLogger(tmp_path)
    logger.log(T0, {"event": "a"})
    logger.log(T0, {"event": "b", "value": 1})
    lines = (tmp_path / f"{T0.isoformat()}.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["value"] == 1
    assert "ts" in json.loads(lines[0])


def test_step_detail_jsonable_in_store(tmp_path):
    backend = FakeBackend(tmp_path / "out")
    pipeline, store, _ = build(tmp_path, backend)

    pipeline.run(T0)

    detail = store.runs[(T0, T0)]["steps"][0]["detail"]
    json.dumps(detail)


def _mock_conn() -> tuple[MagicMock, MagicMock]:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def pipeline_result(run_id: int, ctx: PipelineContext):
    from quant.pipeline.daily import PipelineResult, StepResult

    now = "2026-10-29T15:40:00"
    steps = [
        StepResult(name=name, status="ok", attempts=1, started_at=now, finished_at=now)
        for name in STEP_NAMES
    ]
    return PipelineResult(
        run_id=run_id,
        trade_date=ctx.trade_date,
        data_snapshot_date=ctx.data_snapshot_date,
        mode="scheduled",
        status="done",
        steps=steps,
        signal_counts={1: 1},
        strategy_names=dict(ctx.strategy_names),
    )


def _multi_year_frame() -> pd.DataFrame:
    dates = [
        date(2022, 12, 30),
        date(2023, 6, 2),
        date(2023, 12, 29),
        date(2024, 1, 2),
        date(2024, 1, 3),
        date(2024, 6, 3),
    ]
    close = [8.0, 7.0, 10.0, 9.0, 9.2, 9.5]
    return pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": [1_000] * len(dates),
            "amount": [c * 1_000 for c in close],
        }
    )


def test_year_pruning_keeps_window_returns_identical(tmp_path, monkeypatch):
    """按年分区裁剪读取不得改变窗口收益（hfq 绝对价随锚点缩放，收益不变）。"""
    from decimal import Decimal

    from quant.data.adjust import CorporateEvent
    from quant.data.store import store_daily

    symbol = "600000.SH"
    store_daily(tmp_path, symbol, _multi_year_frame())
    events = [
        # 窗口前事件（只影响 2023 年及更早的行）
        CorporateEvent(
            symbol=symbol,
            ex_date=date(2023, 6, 2),
            event_type="cash_div",
            cash_per_share=Decimal("1"),
        ),
        # 窗口后事件：锚点 2024-06-03 之前，必须压进窗口内每一行
        CorporateEvent(
            symbol=symbol,
            ex_date=date(2024, 6, 3),
            event_type="cash_div",
            cash_per_share=Decimal("1"),
        ),
        CorporateEvent(
            symbol=symbol,
            ex_date=date(2024, 1, 3),
            event_type="cash_div",
            cash_per_share=Decimal("1"),
        ),
    ]
    monkeypatch.setattr("quant.pipeline.backend.load_events", lambda conn, symbol=None: events)
    backend = DefaultBackend(MagicMock(spec=Connection), tmp_path, PipelineSettings())
    start, end = date(2024, 1, 2), date(2024, 1, 3)

    pruned = backend._load_long_prices([symbol], start, end)

    monkeypatch.setattr(DefaultBackend, "_window_paths", lambda self, paths, start: list(paths))
    full = backend._load_long_prices([symbol], start, end)

    assert pruned["date"].tolist() == [start, end]
    pd.testing.assert_series_equal(
        pruned["hfq_close"].pct_change(fill_method=None),
        full["hfq_close"].pct_change(fill_method=None),
        check_names=False,
    )
    # 裁剪窗口的 hfq 锚在窗口首日：1/2 收 9.0，1/3 收 9.2 且当日除权 1 元
    assert pruned["hfq_close"].tolist()[0] == pytest.approx(9.0)
    assert pruned["hfq_close"].tolist()[1] == pytest.approx(9.2 / (8.0 / 9.0))
