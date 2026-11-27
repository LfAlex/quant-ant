"""票 26 测试：前端产物静态托管（History 回退）、诊断参数高原、验证报告字段。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.schemas import BacktestReportResponse
from quant.factor.diagnostics import load_diagnostics
from quant.tasks.dispatcher import TaskDispatcher


class _UnusedRepository:
    """静态托管测试不访问仓储。"""

    def __getattr__(self, name: str) -> Any:  # pragma: no cover - 防御性
        raise AssertionError(f"未预期的仓储调用：{name}")


def _write_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>quant-ant</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    return dist


def test_spa_history_fallback_serves_index(tmp_path: Path) -> None:
    dist = _write_dist(tmp_path)
    with TestClient(create_app(_UnusedRepository(), static_dir=dist)) as client:
        assert "quant-ant" in client.get("/").text
        assert "quant-ant" in client.get("/signals").text
        assert "quant-ant" in client.get("/strategy").text
        assert client.get("/assets/app.js").text == "console.log('ok')"


class _RecoverRepository(_UnusedRepository):
    def __init__(self) -> None:
        self.calls = 0

    def recover_interrupted_backtests(self) -> int:
        self.calls += 1
        return 2


def test_startup_recovers_interrupted_backtests(tmp_path: Path) -> None:
    repo = _RecoverRepository()
    with TestClient(create_app(repo, static_dir=_write_dist(tmp_path))) as client:
        assert client.get("/").status_code == 200
    assert repo.calls == 1


class _StartupTaskService:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def recover_interrupted(self) -> dict[str, int]:
        self.events.append("tasks")
        return {"requeued": 1, "cancelled": 0}


class _StartupRepository(_UnusedRepository):
    def __init__(self) -> None:
        self.events: list[str] = []
        self.task_service = _StartupTaskService(self.events)
        self._connect = lambda: None

    def recover_interrupted_backtests(self) -> int:
        self.events.append("backtests")
        return 0

    def recover_interrupted_pipeline_runs(self) -> int:
        self.events.append("pipelines")
        return 0


def test_startup_recovers_tasks_before_dispatching(tmp_path: Path, monkeypatch) -> None:
    repo = _StartupRepository()
    monkeypatch.setattr(
        TaskDispatcher, "start", lambda dispatcher: repo.events.append("dispatcher")
    )
    with TestClient(create_app(repo, static_dir=_write_dist(tmp_path))) as client:
        assert client.get("/").status_code == 200
    assert repo.events == ["backtests", "pipelines", "tasks", "dispatcher"]


def test_spa_fallback_does_not_mask_api_or_missing_assets(tmp_path: Path) -> None:
    dist = _write_dist(tmp_path)
    client = TestClient(create_app(_UnusedRepository(), static_dir=dist))

    assert client.get("/api/not-exist").status_code == 404
    assert client.get("/assets/missing.js").status_code == 404


def test_load_diagnostics_reads_parameter_plateau(tmp_path: Path) -> None:
    diag_dir = tmp_path / "diagnostics" / "momentum_20"
    diag_dir.mkdir(parents=True)
    payload = [{"base_params": {"window": 20}, "variations": {"80%": {"ic_mean": 0.02}}}]
    (diag_dir / "parameter_plateau.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    diagnostics = load_diagnostics(tmp_path, "momentum_20")

    assert diagnostics["parameter_plateau"] == payload


def test_backtest_report_schema_carries_validation() -> None:
    response = BacktestReportResponse(
        run={
            "run_id": 1,
            "strategy_id": 1,
            "status": "done",
            "params": {},
        },
        validation={"checks": {"stress": {"status": "pass", "title": "压力情景"}}},
    )
    assert response.validation is not None
    assert response.validation["checks"]["stress"]["status"] == "pass"
