"""票 33 测试：experiment_log 幂等、血缘/重放/修正 API、数据新鲜度告警。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import NotFound, _assess_replay
from quant.experiment import (
    backtest_run_key,
    pipeline_run_key,
    record_backtest_experiment,
    record_pipeline_experiment,
)
from quant.pipeline.daily import STEP_NAMES
from quant.pipeline.freshness import (
    _active_strategy_ids,
    _structural_factor_names,
    check_and_alert,
    check_daily,
    check_factors,
    check_freshness,
    check_signals,
    factor_history,
    freshness_window_open,
)
from quant.pipeline.notify import RecordingNotifier

D0 = date(2026, 10, 30)


# ---- experiment_log ----


class _UpsertCursor:
    def __init__(self, conn: _UpsertConn) -> None:
        self.conn = conn
        self._row: tuple[int] | None = None

    def __enter__(self) -> _UpsertCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        assert "INSERT INTO experiment_log" in " ".join(sql.split())
        assert "ON CONFLICT (run_key)" in " ".join(sql.split())
        _exp_type, run_key, payload, metrics = params
        row = self.conn.rows.setdefault(
            run_key, {"id": len(self.conn.rows) + 1, "payload": payload, "metrics": metrics}
        )
        row["payload"] = payload
        row["metrics"] = metrics
        row["writes"] = row.get("writes", 0) + 1
        self._row = (row["id"],)

    def fetchone(self) -> tuple[int] | None:
        return self._row


class _UpsertConn:
    """模拟 run_key 唯一约束：同键 upsert，不新增行。"""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def cursor(self) -> _UpsertCursor:
        return _UpsertCursor(self)


def _pipeline_result() -> SimpleNamespace:
    steps = [SimpleNamespace(name=name, status="ok") for name in STEP_NAMES]
    return SimpleNamespace(
        run_id=12,
        trade_date=D0,
        data_snapshot_date=D0,
        mode="manual",
        status="done",
        steps=steps,
        signal_counts={7: 5, 8: 0},
        strategy_names={7: "动量", 8: "低波"},
        error=None,
    )


def test_pipeline_run_key_stable_and_mode_independent():
    assert pipeline_run_key(D0, D0) == "pipeline:2026-10-30:2026-10-30"
    assert pipeline_run_key(D0, D0) == pipeline_run_key(D0, D0)
    assert backtest_run_key(11) == "backtest:11"


def test_pipeline_experiment_upserts_once_per_run_key(monkeypatch):
    monkeypatch.setattr("quant.experiment.code_version", lambda: "test-sha")
    conn = _UpsertConn()
    result = _pipeline_result()

    first = record_pipeline_experiment(conn, result)
    second = record_pipeline_experiment(conn, result)

    assert first == second
    assert len(conn.rows) == 1
    row = conn.rows[pipeline_run_key(D0, D0)]
    assert row["writes"] == 2
    payload = json.loads(row["payload"])
    assert payload["data_snapshot_date"] == "2026-10-30"
    assert payload["code_version"] == "test-sha"
    assert payload["status"] == "done"
    assert payload["steps"]["ingest"] == "ok"
    assert payload["signal_counts"] == {"7": 5, "8": 0}
    metrics = json.loads(row["metrics"])
    assert metrics["signals"] == 5
    assert metrics["strategies"] == 2


def test_backtest_experiment_records_params_snapshot_and_metrics(monkeypatch):
    monkeypatch.setattr("quant.experiment.code_version", lambda: "test-sha")
    conn = _UpsertConn()

    record_backtest_experiment(
        conn,
        run_id=11,
        strategy_id=7,
        strategy_name="动量",
        params={"start": "2024-01-01", "end": "2024-06-30", "rebalance": "monthly"},
        status="done",
        metrics={"annual_return": 0.12},
        result_path="data/backtests/run_11.json",
    )
    record_backtest_experiment(
        conn,
        run_id=11,
        strategy_id=7,
        strategy_name="动量",
        params={"start": "2024-01-01", "end": "2024-06-30", "rebalance": "weekly"},
        status="done",
        metrics={"annual_return": 0.13},
    )

    assert len(conn.rows) == 1
    row = conn.rows["backtest:11"]
    payload = json.loads(row["payload"])
    assert payload["run_id"] == 11
    assert payload["data_snapshot_date"] == "2024-06-30"
    assert payload["code_version"] == "test-sha"
    assert payload["params"]["rebalance"] == "weekly"
    assert json.loads(row["metrics"]) == {"annual_return": 0.13}


# ---- 血缘 / 重放 / 修正 API ----

LINEAGE = {
    "strategy_id": 7,
    "name": "动量",
    "version": 2,
    "status": "active",
    "config_hash": "abc123",
    "data_snapshot_date": "2026-10-30",
    "lineage": {"data_snapshot_date": "2026-10-30", "seed": 42},
    "factors": [
        {
            "factor_name": "momentum_20",
            "expected_version": 1,
            "factor_version": 1,
            "lineage_found": True,
            "data_snapshot_date": "2026-10-30",
            "input_hash": "in" * 8,
            "output_hash": "out" * 8,
            "created_at": "2026-10-30T16:00:00",
        }
    ],
    "corrections": [],
}

CORRECTION = {
    "correction_id": 3,
    "factor_name": "momentum_20",
    "correction_date": "2026-10-29",
    "affected_start_date": "2026-10-01",
    "affected_end_date": "2026-10-29",
    "correction_type": "data_change",
    "old_version": 1,
    "new_version": 2,
    "reason": "input hash changed",
    "created_at": "2026-10-29T20:00:00",
}


class _FakeRepo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def lineage(self, strategy_id: int, owner_id: int | None = None) -> dict[str, Any]:
        self.calls.append(("lineage", strategy_id))
        if strategy_id != 7:
            raise NotFound(f"策略 {strategy_id} 不存在")
        return dict(LINEAGE)

    def replay_lineage(
        self,
        strategy_id: int,
        snapshot: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("replay_lineage", (strategy_id, snapshot)))
        return {
            **LINEAGE,
            "data_snapshot_date": (
                snapshot.isoformat() if snapshot else LINEAGE["data_snapshot_date"]
            ),
            "consistent": True,
            "notes": ["按血缘校验版本与哈希"],
        }

    def corrections(
        self,
        factor_name: str | None = None,
        start: date | None = None,
        end: date | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        self.calls.append(("corrections", (factor_name, start, end, limit)))
        return [dict(CORRECTION)]


@pytest.fixture()
def api_client() -> tuple[TestClient, _FakeRepo]:
    repo = _FakeRepo()
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist"))), repo


def test_openapi_lists_lineage_replay_corrections(api_client):
    client, _ = api_client
    paths = set(client.get("/openapi.json").json()["paths"])
    assert {"/api/lineage/{strategy_id}", "/api/replay", "/api/corrections"} <= paths


def test_get_lineage_contract(api_client):
    client, repo = api_client
    response = client.get("/api/lineage/7")
    assert response.status_code == 200
    payload = response.json()
    assert payload["strategy_id"] == 7
    assert payload["data_snapshot_date"] == "2026-10-30"
    assert payload["factors"][0]["factor_name"] == "momentum_20"
    assert repo.calls == [("lineage", 7)]


def test_get_lineage_not_found(api_client):
    client, _ = api_client
    response = client.get("/api/lineage/999")
    assert response.status_code == 404
    assert "不存在" in response.json()["detail"]


def test_post_replay_contract(api_client):
    client, repo = api_client
    response = client.post("/api/replay", json={"strategy_id": 7})
    assert response.status_code == 200
    payload = response.json()
    assert payload["consistent"] is True
    assert payload["notes"]
    assert repo.calls == [("replay_lineage", (7, None))]


def test_post_replay_with_snapshot_and_validation(api_client):
    client, repo = api_client
    response = client.post(
        "/api/replay", json={"strategy_id": 7, "data_snapshot_date": "2026-10-29"}
    )
    assert response.status_code == 200
    assert response.json()["data_snapshot_date"] == "2026-10-29"
    assert repo.calls[-1] == ("replay_lineage", (7, date(2026, 10, 29)))

    assert client.post("/api/replay", json={"strategy_id": 0}).status_code == 422
    assert client.post("/api/replay", json={"strategy_id": 7, "extra": 1}).status_code == 422


def test_get_corrections_contract(api_client):
    client, repo = api_client
    response = client.get(
        "/api/corrections",
        params={"factor_name": "momentum_20", "start": "2026-10-01", "limit": 5},
    )
    assert response.status_code == 200
    assert response.json()["corrections"][0]["correction_id"] == 3
    assert repo.calls == [("corrections", ("momentum_20", date(2026, 10, 1), None, 5))]
    assert client.get("/api/corrections", params={"limit": 501}).status_code == 422


def test_assess_replay_detects_version_gap_and_missing_lineage():
    ok = _assess_replay(LINEAGE)
    assert ok["consistent"] is True
    assert ok["notes"]

    mismatch = {
        **LINEAGE,
        "factors": [{**LINEAGE["factors"][0], "factor_version": 3}],
    }
    assert _assess_replay(mismatch)["consistent"] is False

    missing = {
        **LINEAGE,
        "factors": [{**LINEAGE["factors"][0], "lineage_found": False, "factor_version": None}],
    }
    assert _assess_replay(missing)["consistent"] is False

    assert _assess_replay({**LINEAGE, "factors": []})["consistent"] is None


# ---- 数据新鲜度 ----


def _write_daily(data_dir: Path, symbol: str, dates: list[date]) -> None:
    path = data_dir / "daily" / f"year={dates[0].year}" / f"symbol={symbol}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": pd.to_datetime(dates), "close": [1.0] * len(dates)}).to_parquet(
        path, index=False
    )


def _write_factor(data_dir: Path, name: str, day: date) -> None:
    path = data_dir / "factors" / name / f"date={day.isoformat()}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": [day], "symbol": ["600000.SH"], "value": [1.0]}).to_parquet(
        path, index=False
    )


class _SignalCursor:
    """按 SQL 片段派发结果的替身：信号计数、策略名、publish 明细、事件台账。"""

    def __init__(
        self,
        counts: list[tuple[int, int]],
        names: list[tuple[int, str]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        registry: list[tuple[str]] | None = None,
        categories: list[tuple[str, str]] | None = None,
        events: list[tuple[str, date, int]] | None = None,
        event_counts: list[tuple[str, int]] | None = None,
        ledger_symbols: list[tuple[str]] | None = None,
    ) -> None:
        self.counts = counts
        self.names = names or []
        self.steps = steps
        self.registry = registry or []
        self.categories = categories or []
        # 票 58：台账只有一家在档 = 缺源，门禁要失败。默认替身必须是健康的两源台账。
        self.events = events if events is not None else [("akshare", D0, 5), ("baostock", D0, 4)]
        self.event_counts = event_counts if event_counts is not None else []
        self.ledger_symbols = ledger_symbols if ledger_symbols is not None else []
        self.sql = ""

    def __enter__(self) -> _SignalCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql = sql
        return None

    def fetchall(self) -> list[Any]:
        if "strategy_signal" in self.sql:
            return self.counts
        if "strategy_config" in self.sql:
            return self.names
        if "factor_registry" in self.sql:
            # 同名表两种投影：名字列（厚度豁免）与名字+类别（幽灵值体检）
            return self.categories if "category" in self.sql else self.registry
        if "max(ex_date)" in self.sql:
            return self.events
        if "DISTINCT symbol FROM corporate_event_source" in self.sql:
            return self.ledger_symbols
        if "corporate_event_attempt" in self.sql or "corporate_event_ruling" in self.sql:
            # 票 59 的覆盖分桶读这两张表判「抓过没抓过 / 裁决过没裁决过」。这里答"没有"，
            # 因为本用例的宇宙标的靠 `corporate_event` 有行就足以归入「有事件」桶；
            # 若哪天用例的宇宙标的零事件，这份替身必须改成给出 `empty` 尝试行而不是空。
            return []
        if "FROM corporate_event " in self.sql:
            return self.event_counts
        raise AssertionError(f"未预期的查询：{self.sql}")

    def fetchone(self) -> Any:
        if "pipeline_run" in self.sql:
            return (self.steps,) if self.steps is not None else None
        if "trade_calendar" in self.sql:
            # 日历只播种到 D0 之前：缺口扫描取不到窗口起点就不计（门禁项不靠它）
            return (None,)
        raise AssertionError(f"未预期的查询：{self.sql}")


class _SignalConn:
    def __init__(
        self,
        counts: list[tuple[int, int]],
        names: list[tuple[int, str]] | None = None,
        steps: list[dict[str, Any]] | None = None,
        registry: list[tuple[str]] | None = None,
        categories: list[tuple[str, str]] | None = None,
        events: list[tuple[str, date, int]] | None = None,
        event_counts: list[tuple[str, int]] | None = None,
        ledger_symbols: list[tuple[str]] | None = None,
    ) -> None:
        self.counts = counts
        self.names = names
        self.steps = steps
        self.registry = registry
        self.categories = categories
        self.events = events
        self.event_counts = event_counts
        self.ledger_symbols = ledger_symbols

    def cursor(self) -> _SignalCursor:
        return _SignalCursor(
            self.counts,
            self.names,
            self.steps,
            self.registry,
            self.categories,
            self.events,
            self.event_counts,
            self.ledger_symbols,
        )


def test_check_daily_coverage_threshold(tmp_path):
    _write_daily(tmp_path, "600000.SH", [D0])
    _write_daily(tmp_path, "000001.SZ", [D0])
    _write_daily(tmp_path, "600519.SH", [date(2026, 10, 29)])

    report = check_daily(tmp_path, D0, coverage_threshold=0.9)
    assert report.ok is False
    assert report.coverage == pytest.approx(2 / 3)
    assert report.latest == "2026-10-30"

    _write_daily(tmp_path, "600519.SH", [D0])
    assert check_daily(tmp_path, D0, coverage_threshold=0.9).ok is True


def test_check_daily_missing_partition(tmp_path):
    report = check_daily(tmp_path, D0)
    assert report.ok is False
    assert "无日线分区" in report.detail


def test_check_factors_requires_every_active_factor(tmp_path):
    _write_factor(tmp_path, "momentum_20", D0)
    first = check_factors(tmp_path, D0, ["momentum_20", "rsi_14"])
    assert first.ok is False
    assert "rsi_14" in first.detail

    _write_factor(tmp_path, "rsi_14", D0)
    assert check_factors(tmp_path, D0, ["momentum_20", "rsi_14"]).ok is True


def test_factor_history_exposes_thin_backfill(tmp_path):
    """「当日齐备」看不出历史厚度：只算过一天的新因子必须被报告出来。"""
    for offset in range(3):
        _write_factor(tmp_path, "volume_ratio_5", D0 - timedelta(days=offset))
    _write_factor(tmp_path, "leader_rank", D0)

    histories = factor_history(tmp_path, ["volume_ratio_5", "leader_rank", "never_ran"])
    assert histories["volume_ratio_5"] == (date(2026, 10, 28), D0, 3)
    assert histories["leader_rank"][2] == 1
    assert "never_ran" not in histories

    loose = check_factors(tmp_path, D0, ["volume_ratio_5", "leader_rank"])
    assert loose.ok is True
    assert "leader_rank 1 天" in loose.detail

    strict = check_factors(tmp_path, D0, ["volume_ratio_5", "leader_rank"], min_history_days=5)
    assert strict.ok is False
    assert "历史 <5 天" in strict.detail


def test_structural_factors_are_exempt_from_thickness_gate(tmp_path):
    """C 类因子的厚度由上游快照保留期决定，天天告警只会淹没真问题。"""
    for offset in range(6):
        _write_factor(tmp_path, "volume_ratio_5", D0 - timedelta(days=offset))
    _write_factor(tmp_path, "leader_rank", D0)
    names = ["volume_ratio_5", "leader_rank"]

    strict = check_factors(tmp_path, D0, names, min_history_days=5)
    assert strict.ok is False

    waived = check_factors(
        tmp_path, D0, names, min_history_days=5, thickness_exempt=["leader_rank"]
    )
    assert waived.ok is True
    assert "结构性上限豁免 1 个：leader_rank" in waived.detail


def test_thickness_exempt_does_not_waive_missing_daily_partition(tmp_path):
    """豁免只管历史厚度：当日没算出来照样要响。"""
    _write_factor(tmp_path, "volume_ratio_5", D0)

    report = check_factors(
        tmp_path,
        D0,
        ["volume_ratio_5", "leader_rank"],
        min_history_days=5,
        thickness_exempt=["leader_rank"],
    )
    assert report.ok is False
    assert "缺 1/2" in report.detail


def test_structural_factor_names_reads_coverage_class_from_registry():
    sql = ""

    class _Conn:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def execute(self, statement: str, params: Any = None) -> None:
            nonlocal sql
            sql = statement

        def fetchall(self):
            return [("leader_rank",), ("sector_strength",)]

    assert _structural_factor_names(_Conn()) == ["leader_rank", "sector_strength"]
    assert "coverage_class" in sql
    assert "status = 'active'" in sql


def test_check_freshness_resolves_exemption_from_registry(tmp_path):
    """min_history_days>0 时豁免名单取自注册表，不需要调用方手工维护。"""
    for offset in range(6):
        _write_factor(tmp_path, "volume_ratio_5", D0 - timedelta(days=offset))
    _write_factor(tmp_path, "leader_rank", D0)
    conn = _SignalConn([(7, 3)], registry=[("leader_rank",)])

    report = check_freshness(
        conn,
        tmp_path,
        D0,
        factor_names=["volume_ratio_5", "leader_rank"],
        strategy_ids=[7],
        min_history_days=5,
    )
    factors = next(check for check in report.checks if check.name == "factors")
    assert factors.ok is True
    assert "结构性上限豁免" in factors.detail


def test_check_signals_requires_rows_per_active_strategy():
    conn = _SignalConn([(7, 3), (8, 0)])
    report = check_signals(conn, D0, [7, 8])
    assert report.ok is False
    assert "8" in report.detail
    assert check_signals(conn, D0, [7]).ok is True


def test_zero_signal_strategy_backed_by_publish_counts_as_fresh():
    """过滤后 0 条不是漏跑：当日 publish 明细登记了该策略就不该告警。"""
    conn = _SignalConn(
        [(7, 3), (8, 0)],
        names=[(8, "机构抱团")],
        steps=[{"name": "publish", "detail": {"published": {"机构抱团": 0}}}],
    )
    report = check_signals(conn, D0, [7, 8])
    assert report.ok is True
    assert "榜单为空" in report.detail
    assert report.coverage == 1.0


def test_active_strategy_ids_use_latest_version_per_name():
    """主链路只跑同名最新版本，新鲜度必须同口径，否则旧版本被误报为漏榜。"""
    sql = ""

    class _Conn:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def execute(self, statement: str, params: Any = None) -> None:
            nonlocal sql
            sql = statement

        def fetchall(self):
            return [(16,), (17,)]

    assert _active_strategy_ids(_Conn()) == [16, 17]
    assert "DISTINCT ON (name)" in sql
    assert "version DESC" in sql


def test_freshness_window_opens_one_hour_after_close():
    assert freshness_window_open(D0, datetime(2026, 10, 30, 15, 59)) is False
    assert freshness_window_open(D0, datetime(2026, 10, 30, 16, 0)) is True


def test_check_and_alert_only_inside_window(tmp_path):
    notifier = RecordingNotifier()
    conn = _SignalConn([(7, 1)])
    kwargs = {
        "notifier": notifier,
        "webhook": "https://hook/freshness",
        "factor_names": [],
        "strategy_ids": [7],
    }

    early = check_and_alert(conn, tmp_path, D0, now=datetime(2026, 10, 30, 15, 30), **kwargs)
    assert early.ok is False
    assert early.window_open is False
    assert early.alerted is False
    assert notifier.messages == []

    late = check_and_alert(conn, tmp_path, D0, now=datetime(2026, 10, 30, 16, 30), **kwargs)
    assert late.ok is False
    assert late.window_open is True
    assert late.alerted is True
    assert len(notifier.messages) == 1
    webhook, text = notifier.messages[0]
    assert webhook == "https://hook/freshness"
    assert "daily" in text
    assert "2026-10-30" in text


def test_check_and_alert_silent_when_fresh(tmp_path):
    _write_daily(tmp_path, "600000.SH", [D0])
    _write_factor(tmp_path, "momentum_20", D0)
    notifier = RecordingNotifier()
    report = check_and_alert(
        _SignalConn([(7, 2)], event_counts=[("600000.SH", 3)]),
        tmp_path,
        D0,
        notifier=notifier,
        webhook="https://hook/freshness",
        factor_names=["momentum_20"],
        strategy_ids=[7],
        event_universe=["600000.SH"],
        now=datetime(2026, 10, 30, 16, 30),
    )
    assert report.ok is True
    assert report.alerted is False
    assert notifier.messages == []
