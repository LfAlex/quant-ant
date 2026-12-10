"""票 25 测试：FastAPI 全端点、保存校验、异步回测契约、静态托管、仅本机监听。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from psycopg.errors import ForeignKeyViolation

from quant.api.app import API_HOST, create_app
from quant.api.repository import Conflict, NotFound, PgRepository
from quant.strategy.config import known_factor_names

CONFIG: dict[str, Any] = {
    "name": "api测试策略",
    "factors": [{"name": "momentum_20", "weight": 1.0}],
    "filters": {},
    "selection": {"top_n": 5},
    "backtest": {"start": "2024-01-01", "end": "2024-06-30"},
}

STRATEGY = {
    "strategy_id": 7,
    "name": "api测试策略",
    "version": 2,
    "status": "active",
    "config_hash": "abc123",
    "config": CONFIG,
    "lineage": {"data_snapshot_date": "2024-06-28", "config_hash": "abc123"},
}

SIGNALS = {
    "strategy_id": 7,
    "strategy_name": "api测试策略",
    "trade_date": "2024-06-28",
    "signals": [
        {
            "rank": 1,
            "symbol": "600000.SH",
            "score": 1.25,
            "weight": 0.2,
            "reason_codes": ["动量", "涨停"],
            "factor_contributions": {"momentum_20": 1.25},
            "hit": {"entry_date": "2024-07-01", "entry_price": 10.0, "hit_summary": {}},
        }
    ],
    "market_summary": {"limit_up": 30, "limit_break": 5},
}

FACTORS = [
    {
        "factor_id": 1,
        "name": "momentum_20",
        "display_name": "20日动量",
        "description": "定义、计算、数据和判断意义完整的动量说明。",
        "category": "tech",
        "func_name": "quant.factor.factors.momentum_20",
        "version": 1,
        "status": "active",
        "params": {"window": 20},
        "preprocess": ["zscore"],
    },
    {
        "factor_id": 2,
        "name": "rsi_14",
        "display_name": "14日相对强弱",
        "description": "定义、计算、数据和判断意义完整的 RSI 说明。",
        "category": "tech",
        "func_name": "quant.factor.factors.rsi_14",
        "version": 2,
        "status": "active",
        "params": {},
        "preprocess": [],
    },
]

BACKTEST_RUN = {
    "run_id": 11,
    "strategy_id": 7,
    "strategy_name": "api测试策略",
    "status": "done",
    "params": {"start": "2024-01-01", "end": "2024-06-30", "rebalance": "monthly"},
    "metrics": {"annual_return": 0.12, "max_drawdown": -0.08},
    "result_path": "data/backtests/run_11.json",
    "created_at": "2024-07-02T09:00:00",
}


class FakeRepository:
    """覆盖全部 Repository 方法的内存实现，记录调用参数。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.health_report: dict[str, Any] = {
            "status": "ok",
            "database": "ok",
            "data_dir": "data",
        }
        self.strategies: list[dict[str, Any]] = [dict(STRATEGY)]
        self.signals_payload: dict[str, Any] = dict(SIGNALS)
        self.factor_rows: list[dict[str, Any]] = [dict(item) for item in FACTORS]
        self.industry_rows: list[str] = ["银行", "电子"]
        self.runs: list[dict[str, Any]] = [dict(BACKTEST_RUN)]
        self.submit_error: ValueError | None = None
        self.delete_error: Conflict | None = None

    def health(self) -> dict[str, Any]:
        return dict(self.health_report)

    def list_industries(self) -> list[str]:
        self.calls.append(("list_industries", None))
        return list(self.industry_rows)

    def list_strategies(
        self,
        status: str | None = None,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_strategies", status))
        rows = [item for item in self.strategies if status is None or item["status"] == status]
        return [
            {key: item[key] for key in ("strategy_id", "name", "version", "status", "config_hash")}
            for item in rows
        ]

    def get_strategy(self, strategy_id: int, owner_id: int | None = None) -> dict[str, Any]:
        for item in self.strategies:
            if item["strategy_id"] == strategy_id:
                return dict(item)
        raise NotFound(f"策略 {strategy_id} 不存在")

    def create_strategy(
        self,
        data: dict[str, Any],
        status: str = "draft",
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("create_strategy", (data.get("name"), status)))
        return {
            "strategy_id": 8,
            "name": str(data.get("name")),
            "version": 1,
            "config_hash": "newhash",
            "created": True,
        }

    def save_strategy(
        self,
        strategy_id: int,
        data: dict[str, Any],
        status: str | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("save_strategy", (strategy_id, status)))
        stored = self.get_strategy(strategy_id)
        if data.get("name") != stored["name"]:
            raise Conflict("保存时不允许改策略名")
        stored["config"] = data
        stored["version"] += 1
        return stored

    def clone_strategy(
        self,
        strategy_id: int,
        new_name: str,
        status: str = "draft",
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("clone_strategy", (strategy_id, new_name, status)))
        self.get_strategy(strategy_id)
        return {
            "strategy_id": 9,
            "name": new_name,
            "version": 1,
            "config_hash": "clonehash",
            "created": True,
        }

    def update_strategy_status(
        self,
        strategy_id: int,
        status: str,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("update_strategy_status", (strategy_id, status)))
        stored = self.get_strategy(strategy_id)
        for item in self.strategies:
            if item["strategy_id"] == strategy_id:
                item["status"] = status
        return {**stored, "status": status}

    def delete_strategy(self, strategy_id: int, owner_id: int | None = None) -> None:
        self.calls.append(("delete_strategy", strategy_id))
        self.get_strategy(strategy_id)
        if self.delete_error is not None:
            raise self.delete_error
        self.strategies = [item for item in self.strategies if item["strategy_id"] != strategy_id]

    def signals(
        self,
        strategy_id: int | None,
        trade_date: date | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("signals", (strategy_id, trade_date)))
        if strategy_id is None:
            return {
                "strategy_id": None,
                "strategy_name": None,
                "trade_date": "2024-06-28",
                "signals": [
                    {
                        "symbol": "600000.SH",
                        "name": "浦发银行",
                        "board": "主板",
                        "concepts": ["银行"],
                    }
                ],
                "market_summary": {"limit_up": 30, "limit_break": 5},
            }
        self.get_strategy(strategy_id)
        return dict(self.signals_payload)

    def hit_tracking(
        self,
        strategy_id: int,
        start: date | None = None,
        end: date | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("hit_tracking", (strategy_id, start, end)))
        return {
            "strategy_id": strategy_id,
            "summary": [
                {"strategy_id": strategy_id, "horizon": 5, "hit_rate": 0.6, "avg_excess": 0.01}
            ],
            "timeseries": [{"trade_date": "2024-06-28", "horizon": 5, "hit_rate": 0.5, "n": 2}],
        }

    def factors(self, category: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
        self.calls.append(("factors", (category, q)))
        rows = [
            item for item in self.factor_rows if category is None or item["category"] == category
        ]
        if q is not None:
            needle = q.lower()
            rows = [
                item
                for item in rows
                if any(
                    needle in str(item[field]).lower()
                    for field in ("name", "display_name", "description")
                )
            ]
        return [dict(item) for item in rows]

    def factor_registry(self, category: str | None = None) -> dict[str, Any]:
        self.calls.append(("factor_registry", category))
        rows = self.factors(category=category)
        return {
            "total": len(rows),
            "active": sum(1 for row in rows if row.get("status") == "active"),
            "factors": rows,
        }

    def factor_ic(self, identifier: str) -> dict[str, Any]:
        self.calls.append(("factor_ic", identifier))
        if identifier not in {"1", "momentum_20"}:
            raise NotFound(f"因子 {identifier} 不存在")
        return {
            "factor": {**FACTORS[0]},
            "ic_stats": [{"ic_mean": 0.03, "ir": 0.8}],
            "decile_returns": [],
            "decay_curve": [],
            "rolling_ic": [],
            "rolling_ir": [],
            "review_flags": [],
        }

    def list_backtest_runs(
        self,
        strategy_id: int | None = None,
        limit: int = 50,
        owner_id: int | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_backtest_runs", (strategy_id, limit)))
        return [dict(item) for item in self.runs]

    def submit_backtest(
        self,
        strategy_id: int,
        overrides: dict[str, Any] | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("submit_backtest", (strategy_id, overrides)))
        self.get_strategy(strategy_id)
        if self.submit_error is not None:
            raise self.submit_error
        return {"run_id": 12, "status": "running"}

    def backtest_report(self, run_id: int, owner_id: int | None = None) -> dict[str, Any]:
        self.calls.append(("backtest_report", run_id))
        if run_id != 11:
            raise NotFound(f"回测 {run_id} 不存在")
        return {
            "run": dict(BACKTEST_RUN),
            "metrics": {"annual_return": 0.12},
            "nav": [{"date": "2024-01-02", "value": 1.0}],
            "trades": [],
        }

    def replay(self, trade_date: date, owner_id: int | None = None) -> dict[str, Any]:
        self.calls.append(("replay", trade_date))
        return {
            "trade_date": trade_date.isoformat(),
            "market": {"limit_up": 20, "limit_break": 3},
            "limit_pool": [{"symbol": "600000.SH", "pool_type": "zt", "consec_boards": 2}],
            "top_traders": [{"symbol": "600000.SH", "seat_name": "机构专用", "net_amount": 1e8}],
        }


@pytest.fixture()
def repo() -> FakeRepository:
    return FakeRepository()


@pytest.fixture()
def client(repo: FakeRepository) -> TestClient:
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))


def test_openapi_lists_all_design_endpoints(client: TestClient) -> None:
    paths = set(client.get("/openapi.json").json()["paths"])
    expected = {
        "/healthz",
        "/api/signals",
        "/api/signals/hit-tracking",
        "/api/factors",
        "/api/factors/{factor_id}/ic",
        "/api/backtest/runs",
        "/api/backtest/run",
        "/api/backtest/{run_id}/report",
        "/api/strategies",
        "/api/strategies/{strategy_id}",
        "/api/strategies/{strategy_id}/save",
        "/api/strategies/{strategy_id}/clone",
        "/api/strategies/{strategy_id}/status",
        "/api/replay/{trade_date}",
    }
    assert expected <= paths


def test_healthz_ok_and_degraded(repo: FakeRepository) -> None:
    client = TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"

    repo.health_report = {"status": "degraded", "database": "error", "detail": "boom"}
    response = client.get("/healthz")
    assert response.status_code == 503
    assert response.json()["database"] == "error"


def test_signals_include_reason_tags_and_hit(client: TestClient, repo: FakeRepository) -> None:
    response = client.get("/api/signals", params={"strategy_id": 7})
    assert response.status_code == 200
    data = response.json()
    assert data["trade_date"] == "2024-06-28"
    assert data["signals"][0]["reason_codes"] == ["动量", "涨停"]
    assert data["signals"][0]["hit"]["entry_date"] == "2024-07-01"
    assert data["market_summary"]["limit_up"] == 30
    assert repo.calls[-1] == ("signals", (7, None))


def test_signals_without_strategy_returns_all_stocks_and_not_found(client: TestClient) -> None:
    response = client.get("/api/signals")
    assert response.status_code == 200
    assert response.json()["strategy_id"] is None
    assert response.json()["signals"][0]["concepts"] == ["银行"]
    assert client.get("/api/signals", params={"strategy_id": 99}).status_code == 404


def test_signals_with_explicit_date(client: TestClient, repo: FakeRepository) -> None:
    response = client.get("/api/signals", params={"strategy_id": 7, "date": "2024-06-27"})
    assert response.status_code == 200
    assert repo.calls[-1] == ("signals", (7, date(2024, 6, 27)))


def test_hit_tracking_endpoint(client: TestClient) -> None:
    response = client.get(
        "/api/signals/hit-tracking",
        params={"strategy_id": 7, "start": "2024-01-01", "end": "2024-06-30"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["strategy_id"] == 7
    assert data["summary"][0]["hit_rate"] == 0.6
    assert data["timeseries"][0]["horizon"] == 5


def test_industries_endpoint_and_empty(client: TestClient, repo: FakeRepository) -> None:
    response = client.get("/api/industries")
    assert response.status_code == 200
    assert response.json() == ["银行", "电子"]
    assert repo.calls[-1] == ("list_industries", None)

    repo.industry_rows = []
    assert client.get("/api/industries").json() == []


def test_pg_industries_are_distinct_nonempty_and_sorted(tmp_path: Path) -> None:
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchall.return_value = [("银行",), ("电子",)]
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)

    assert repo.list_industries() == ["银行", "电子"]
    sql = " ".join(cursor.execute.call_args.args[0].split())
    assert sql == (
        "SELECT DISTINCT sw_name FROM sw_industry_map "
        "WHERE sw_name IS NOT NULL AND btrim(sw_name) <> '' ORDER BY sw_name"
    )


def test_factors_and_ic(client: TestClient) -> None:
    response = client.get("/api/factors", params={"category": "tech"})
    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == ["momentum_20", "rsi_14"]

    response = client.get("/api/factors/1/ic")
    assert response.status_code == 200
    data = response.json()
    assert data["factor"]["name"] == "momentum_20"
    assert data["ic_stats"][0]["ic_mean"] == 0.03

    assert client.get("/api/factors/999/ic").status_code == 404


def test_factor_search_trims_query_and_combines_category(
    client: TestClient, repo: FakeRepository
) -> None:
    response = client.get("/api/factors", params={"category": "tech", "q": "  RSI  "})
    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == ["rsi_14"]
    assert repo.calls[-1] == ("factors", ("tech", "RSI"))

    assert client.get("/api/factors", params={"category": "alt", "q": "RSI"}).json() == []
    assert [item["name"] for item in client.get("/api/factors", params={"q": "动量"}).json()] == [
        "momentum_20"
    ]


def test_factor_search_blank_query_means_no_search(
    client: TestClient, repo: FakeRepository
) -> None:
    response = client.get("/api/factors", params={"q": " \t "})
    assert response.status_code == 200
    assert len(response.json()) == 2
    assert repo.calls[-1] == ("factors", (None, None))


def test_pg_factor_search_uses_parameterized_literal_substring(tmp_path: Path) -> None:
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchall.return_value = []
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)

    assert repo.factors(category="tech", q="  Mo%_  ") == []
    sql, params = cursor.execute.call_args.args
    normalized = " ".join(sql.split())
    assert normalized.startswith("SELECT factor_id, name, category")
    assert "FROM factor_registry WHERE category = %s AND (" in normalized
    assert normalized.count("POSITION(%s IN LOWER(") == 3
    assert "LOWER(name)" in normalized
    assert "LOWER(display_name)" in normalized
    assert "LOWER(description)" in normalized
    assert normalized.endswith("ORDER BY name")
    assert params == ("tech", "mo%_", "mo%_", "mo%_")


def test_backtest_runs_submit_and_report(client: TestClient, repo: FakeRepository) -> None:
    response = client.get("/api/backtest/runs", params={"strategy_id": 7, "limit": 10})
    assert response.status_code == 200
    assert response.json()["runs"][0]["run_id"] == 11
    assert repo.calls[-1] == ("list_backtest_runs", (7, 10))

    response = client.post(
        "/api/backtest/run",
        json={"strategy_id": 7, "start": "2024-02-01", "rebalance": "weekly"},
    )
    assert response.status_code == 202
    assert response.json() == {"run_id": 12, "status": "running"}
    _, overrides = repo.calls[-1][1]
    assert overrides == {"start": date(2024, 2, 1), "rebalance": "weekly"}

    report = client.get("/api/backtest/11/report")
    assert report.status_code == 200
    assert report.json()["metrics"]["annual_return"] == 0.12
    assert report.json()["nav"][0]["value"] == 1.0
    assert client.get("/api/backtest/99/report").status_code == 404


def test_backtest_submit_rejects_repo_value_error(client: TestClient, repo: FakeRepository) -> None:
    repo.submit_error = ValueError("回测开始日晚于结束日")
    response = client.post("/api/backtest/run", json={"strategy_id": 7})
    assert response.status_code == 422
    assert "晚于结束日" in response.json()["detail"]


def test_backtest_submit_unknown_strategy_and_bad_body(client: TestClient) -> None:
    assert client.post("/api/backtest/run", json={"strategy_id": 99}).status_code == 404
    assert client.post("/api/backtest/run", json={}).status_code == 422
    assert (
        client.post(
            "/api/backtest/run",
            json={"strategy_id": 7, "fee": 0.5},
        ).status_code
        == 422
    )


def test_strategies_list_get_and_filters(client: TestClient) -> None:
    response = client.get("/api/strategies", params={"status": "active"})
    assert response.status_code == 200
    assert response.json()[0]["strategy_id"] == 7

    detail = client.get("/api/strategies/7")
    assert detail.status_code == 200
    assert detail.json()["config"]["name"] == "api测试策略"
    assert detail.json()["lineage"]["data_snapshot_date"] == "2024-06-28"

    assert client.get("/api/strategies", params={"status": "bogus"}).status_code == 422
    assert client.get("/api/strategies/99").status_code == 404


def test_strategy_create_validates_and_saves(client: TestClient, repo: FakeRepository) -> None:
    response = client.post("/api/strategies", json=CONFIG)
    assert response.status_code == 201
    assert response.json()["strategy_id"] == 8
    assert repo.calls[-1] == ("create_strategy", ("api测试策略", "draft"))

    response = client.post("/api/strategies", json=CONFIG, params={"status": "active"})
    assert response.status_code == 201
    assert repo.calls[-1] == ("create_strategy", ("api测试策略", "active"))


def test_strategy_create_rejects_invalid_config(client: TestClient) -> None:
    bad_factor = {**CONFIG, "factors": [{"name": "no_such_factor", "weight": 1.0}]}
    response = client.post("/api/strategies", json=bad_factor)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    assert any("未知因子" in line for line in detail)

    bad_weight = {**CONFIG, "factors": [{"name": "momentum_20", "weight": 0.5}]}
    response = client.post("/api/strategies", json=bad_weight)
    assert response.status_code == 422
    assert any("权重之和" in line for line in response.json()["detail"])


def test_strategy_save_requires_stop_and_take_profit_values(client: TestClient) -> None:
    empty = {
        **CONFIG,
        "exit_rules": {
            "stop_loss_conditions": [],
            "take_profit_conditions": [],
            "max_holding_days": 5,
        },
    }
    response = client.post("/api/strategies", json=empty)
    assert response.status_code == 422
    assert any("至少需要保留一个止损条件" in line for line in response.json()["detail"])
    assert any("至少需要保留一个止盈条件" in line for line in response.json()["detail"])

    complete = {
        **CONFIG,
        "exit_rules": {
            "stop_loss_conditions": [{"mode": "pct"}],
            "stop_loss": 0.08,
            "take_profit_conditions": [{"mode": "climax_exit"}],
            "climax_exit": True,
        },
    }
    assert client.post("/api/strategies", json=complete).status_code == 201


def test_strategy_save_and_name_conflict(client: TestClient, repo: FakeRepository) -> None:
    response = client.post("/api/strategies/7/save", json=CONFIG, params={"status": "active"})
    assert response.status_code == 200
    assert response.json()["version"] == 3
    assert repo.calls[-1] == ("save_strategy", (7, "active"))

    renamed = {**CONFIG, "name": "改了名字"}
    response = client.post("/api/strategies/7/save", json=renamed)
    assert response.status_code == 409
    assert "不允许改策略名" in response.json()["detail"]


def test_strategy_save_validation_and_missing(client: TestClient) -> None:
    bad = {**CONFIG, "selection": {"top_n": 0}}
    assert client.post("/api/strategies/7/save", json=bad).status_code == 422
    assert client.post("/api/strategies/99/save", json=CONFIG).status_code == 404


def test_strategy_clone(client: TestClient, repo: FakeRepository) -> None:
    response = client.post("/api/strategies/7/clone", json={"name": "克隆版"})
    assert response.status_code == 201
    assert response.json()["name"] == "克隆版"
    assert repo.calls[-1] == ("clone_strategy", (7, "克隆版", "draft"))
    assert client.post("/api/strategies/99/clone", json={"name": "x"}).status_code == 404
    assert client.post("/api/strategies/7/clone", json={}).status_code == 422


def test_strategy_status_update_and_delete(client: TestClient, repo: FakeRepository) -> None:
    response = client.patch("/api/strategies/7/status", json={"status": "retired"})
    assert response.status_code == 200
    assert response.json()["status"] == "retired"
    assert response.json()["version"] == 2
    assert repo.calls[-1] == ("update_strategy_status", (7, "retired"))

    assert client.patch("/api/strategies/99/status", json={"status": "draft"}).status_code == 404
    assert client.patch("/api/strategies/7/status", json={"status": "bogus"}).status_code == 422
    assert (
        client.patch(
            "/api/strategies/7/status", json={"status": "draft", "extra": True}
        ).status_code
        == 422
    )

    repo.delete_error = Conflict("策略仍被任务引用")
    conflict = client.delete("/api/strategies/7")
    assert conflict.status_code == 409
    assert "任务引用" in conflict.json()["detail"]

    repo.delete_error = None
    assert client.delete("/api/strategies/7").status_code == 204
    assert repo.calls[-1] == ("delete_strategy", 7)
    assert client.delete("/api/strategies/7").status_code == 404


def test_pg_strategy_delete_rejects_task_and_history_references(tmp_path: Path) -> None:
    row = (7, CONFIG["name"], 2, CONFIG, {"config_hash": "abc123"}, "draft")
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.side_effect = [row, (True,)]
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)

    with pytest.raises(Conflict, match="任务配置或活动回测"):
        repo.delete_strategy(7)

    reference_sql, reference_params = cursor.execute.call_args_list[1].args
    assert "task_definition" in reference_sql
    assert "queued', 'running', 'cancelling" in reference_sql
    assert reference_params == ("7", "7")
    assert all(
        "DELETE FROM strategy_config" not in call.args[0] for call in cursor.execute.call_args_list
    )

    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    cursor.fetchone.side_effect = [row, (False,)]

    def execute(sql, params=None):
        if "DELETE FROM strategy_config" in sql:
            raise ForeignKeyViolation("strategy_id referenced by strategy_signal")

    cursor.execute.side_effect = execute
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)

    with pytest.raises(Conflict, match="研究历史"):
        repo.delete_strategy(7)
    conn.rollback.assert_called_once()


def test_replay_endpoint(client: TestClient, repo: FakeRepository) -> None:
    response = client.get("/api/replay/2024-06-28")
    assert response.status_code == 200
    data = response.json()
    assert data["market"]["limit_up"] == 20
    assert data["limit_pool"][0]["pool_type"] == "zt"
    assert data["top_traders"][0]["net_amount"] == 1e8
    assert repo.calls[-1] == ("replay", date(2024, 6, 28))
    assert client.get("/api/replay/not-a-date").status_code == 422


def test_static_frontend_is_served_when_dist_exists(tmp_path: Path, repo: FakeRepository) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>quant-ant ui</html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    client = TestClient(create_app(repo, static_dir=dist))

    root = client.get("/")
    assert root.status_code == 200
    assert "quant-ant ui" in root.text

    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert "console.log" in asset.text

    # API 路由优先于静态托管
    assert client.get("/healthz").json()["status"] == "ok"


def test_static_frontend_absent_does_not_mount(repo: FakeRepository) -> None:
    client = TestClient(create_app(repo, static_dir=Path("/definitely/missing")))
    assert client.get("/").status_code == 404
    assert client.get("/healthz").status_code == 200


def test_api_binds_loopback_only() -> None:
    assert API_HOST == "127.0.0.1"
    script = (Path(__file__).resolve().parents[1] / "scripts" / "run_api.py").read_text(
        encoding="utf-8"
    )
    assert "host=API_HOST" in script
    assert "0.0.0.0" not in script


def test_known_factor_catalog_contains_test_factor() -> None:
    assert "momentum_20" in known_factor_names()
