"""票 37 测试：自动降权 + 因子生命周期。"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.factor.lifecycle import (
    LifecycleRules,
    MonthlyMetric,
    adjust_strategy_weights,
    evaluate_lifecycle,
    forward_returns_from_close,
    lifecycle_payload,
    monthly_metrics,
    pin_factor,
    run_lifecycle,
)
from quant.strategy.config import FactorWeight, StrategyConfig
from scripts.run_factor_lifecycle import run_drill


def _metrics(values: list[tuple[str, float | None, float | None]]) -> list[MonthlyMetric]:
    return [MonthlyMetric(*row) for row in values]


def _failing(months: int, rank_ic: float, ir: float) -> list[MonthlyMetric]:
    return [MonthlyMetric(f"2026-0{month}", rank_ic, ir) for month in range(1, months + 1)]


def _config() -> StrategyConfig:
    return StrategyConfig(
        name="降权测试",
        factors=[
            FactorWeight(name="momentum_20", weight=0.5),
            FactorWeight(name="turnover_5d", weight=0.5),
        ],
    )


# ---- 月度序列与边界 ----


def test_monthly_metrics_fills_missing_months():
    index = pd.to_datetime(["2026-01-05", "2026-01-06", "2026-03-02"])
    series = pd.Series([0.1, 0.2, -0.1], index=index)
    metrics = monthly_metrics(series)
    assert [metric.month for metric in metrics] == ["2026-01", "2026-02", "2026-03"]
    assert metrics[0].rank_ic == pytest.approx(0.15)
    assert metrics[1] == MonthlyMetric("2026-02", None, None)
    assert metrics[2].rank_ic == pytest.approx(-0.1)


def test_threshold_equality_is_pass():
    metrics = _metrics(
        [
            ("2026-01", 0.02, 0.5),
            ("2026-02", 0.02, 0.5),
            ("2026-03", 0.02, 0.5),
        ]
    )
    decision = evaluate_lifecycle("alpha", metrics)
    assert decision.action == "hold"
    assert decision.consecutive_fail_months == 0


def test_three_failing_months_trigger_review():
    metrics = _metrics(
        [
            ("2026-01", 0.08, 1.0),
            ("2026-02", 0.01, 0.4),
            ("2026-03", 0.0, 0.3),
            ("2026-04", 0.015, 0.45),
        ]
    )
    decision = evaluate_lifecycle("alpha", metrics)
    assert (decision.action, decision.to_status) == ("review", "review")
    assert decision.consecutive_fail_months == 3


def test_six_failing_months_trigger_retire():
    metrics = _metrics([(f"2026-0{month}", 0.0, 0.2) for month in range(1, 7)])
    decision = evaluate_lifecycle("alpha", metrics)
    assert (decision.action, decision.to_status) == ("retire", "retired")


def test_missing_month_breaks_streak():
    metrics = _metrics(
        [
            ("2026-01", 0.0, 0.1),
            ("2026-02", 0.0, 0.1),
            ("2026-03", None, None),
            ("2026-04", 0.0, 0.1),
            ("2026-05", 0.0, 0.1),
        ]
    )
    decision = evaluate_lifecycle("alpha", metrics)
    assert decision.consecutive_fail_months == 2
    assert decision.action == "hold"


def test_pinned_factor_skips_automatic_change():
    metrics = _metrics([(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)])
    decision = evaluate_lifecycle("alpha", metrics, pinned=True, pin_reason="熊市保护")
    assert decision.action == "skip"
    assert decision.to_status == "active"
    assert "熊市保护" in decision.reason


# ---- 权重调整 ----


def test_review_halves_weight_and_records_before_after():
    metrics = _metrics(
        [
            ("2026-01", 0.01, 0.3),
            ("2026-02", 0.01, 0.3),
            ("2026-03", 0.01, 0.3),
        ]
    )
    decision = evaluate_lifecycle("momentum_20", metrics)
    updated, adjustments = adjust_strategy_weights(_config(), {"momentum_20": decision})
    assert updated is not None
    weights = {factor.name: factor.weight for factor in updated.factors}
    assert weights["momentum_20"] == pytest.approx(0.25)
    assert weights["turnover_5d"] == pytest.approx(0.75)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert adjustments == [
        {
            "factor_name": "momentum_20",
            "action": "downweight",
            "old_weight": 0.5,
            "new_weight": 0.25,
        },
        {
            "factor_name": "turnover_5d",
            "action": "rebalance",
            "old_weight": 0.5,
            "new_weight": 0.75,
        },
    ]


def test_retire_removes_factor_from_config():
    metrics = _metrics([(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)])
    decision = evaluate_lifecycle("momentum_20", metrics)
    updated, adjustments = adjust_strategy_weights(_config(), {"momentum_20": decision})
    assert updated is not None
    assert [factor.name for factor in updated.factors] == ["turnover_5d"]
    assert updated.factors[0].weight == pytest.approx(1.0)
    assert [item["action"] for item in adjustments] == ["remove", "rebalance"]
    assert adjustments[0]["new_weight"] == 0.0
    assert adjustments[1]["new_weight"] == pytest.approx(1.0)


def test_retire_last_factor_returns_none():
    config = StrategyConfig(name="单因子", factors=[FactorWeight(name="momentum_20", weight=1.0)])
    metrics = _metrics([(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)])
    decision = evaluate_lifecycle("momentum_20", metrics)
    updated, adjustments = adjust_strategy_weights(config, {"momentum_20": decision})
    assert updated is None
    assert adjustments[0]["action"] == "remove"


def test_retired_factor_hard_filter_is_dropped():
    """主链路对 retired 因子停止计算，留着硬过滤等于用旧分区出榜。"""
    config = StrategyConfig(
        name="过滤引用",
        factors=[FactorWeight(name="momentum_20", weight=1.0)],
        filters={"factor_min": {"limit_shakeout": 1.0}, "factor_max": {"pe_ttm": 30.0}},
    )
    metrics = _metrics([(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)])
    decision = evaluate_lifecycle("limit_shakeout", metrics)

    updated, adjustments = adjust_strategy_weights(config, {"limit_shakeout": decision})

    assert updated is not None
    assert updated.filters.factor_min == {}
    assert updated.filters.factor_max == {"pe_ttm": 30.0}, "未退休的约束不受影响"
    assert adjustments == [
        {
            "factor_name": "limit_shakeout",
            "action": "remove_filter:factor_min",
            "old_weight": None,
            "new_weight": None,
            "threshold": 1.0,
        }
    ]


def test_review_keeps_hard_filter_but_flags_it():
    """review 只降权：放宽准入是策略作者的决定，任务不能代劳，但要报出来。"""
    config = StrategyConfig(
        name="过滤引用",
        factors=[FactorWeight(name="momentum_20", weight=1.0)],
        filters={"factor_min": {"limit_down_reversal": 1.0}},
    )
    metrics = _metrics([(f"2026-0{month}", 0.01, 0.3) for month in range(1, 4)])
    decision = evaluate_lifecycle("limit_down_reversal", metrics)

    updated, adjustments = adjust_strategy_weights(config, {"limit_down_reversal": decision})

    assert decision.action == "review"
    assert updated is None and adjustments == []
    assert config.filters.factor_min == {"limit_down_reversal": 1.0}


def test_run_lifecycle_saves_filter_removal():
    shakeout = StrategyConfig(
        name="涨停洗盘",
        factors=[FactorWeight(name="rps_120", weight=1.0)],
        filters={"factor_min": {"limit_shakeout": 1.0}},
    )
    conn = _Conn(
        registry=[("limit_shakeout", "active", False, None)],
        strategy_rows=[_strategy_row(24, shakeout)],
    )

    run_lifecycle(
        conn,
        as_of=date(2026, 7, 31),
        series={"limit_shakeout": _failing(6, 0.0, 0.1)},
    )

    assert len(conn.inserted) == 1
    assert json.loads(conn.inserted[0][2])["filters"]["factor_min"] == {}
    assert any(params[4] == "remove_filter:factor_min" for _, params in conn.logs)


def test_run_lifecycle_flags_review_filter_ref_without_new_version():
    reversal = StrategyConfig(
        name="趋势跌停反包",
        factors=[FactorWeight(name="momentum_20", weight=1.0)],
        filters={"factor_min": {"limit_down_reversal": 1.0}},
    )
    conn = _Conn(
        registry=[("limit_down_reversal", "active", False, None)],
        strategy_rows=[_strategy_row(23, reversal)],
    )

    result = run_lifecycle(
        conn,
        as_of=date(2026, 7, 31),
        series={"limit_down_reversal": _failing(3, 0.01, 0.3)},
    )

    assert conn.inserted == [], "review 不改动配置，不该生成新版本"
    assert [
        change for change in result["strategy_changes"] if change["action"] == "stale_filter_ref"
    ] == [
        {
            "strategy_id": 23,
            "strategy_name": "趋势跌停反包",
            "factor_name": "limit_down_reversal",
            "action": "stale_filter_ref",
            "refs": ["limit_down_reversal(factor_min)"],
        }
    ]


# ---- 落库：循环任务 ----


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self._result: list[tuple] = []
        self.rowcount = 0

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple | None = None) -> None:
        text = " ".join(sql.split())
        self._result = []
        self.rowcount = 0
        if "FROM factor_registry" in text and "SELECT name, status" in text:
            self._result = list(self.conn.registry)
        elif "SELECT name, category, version" in text:
            self._result = list(self.conn.factor_rows)
        elif "FROM factor_lifecycle_log" in text:
            self._result = list(self.conn.log_rows)
        elif "FROM strategy_config WHERE status" in text:
            self._result = list(self.conn.strategy_rows)
        elif "SELECT strategy_id, version, config FROM strategy_config" in text:
            self._result = []
        elif "INSERT INTO strategy_config" in text:
            self.conn.inserted.append(params)
            self._result = [(77,)]
        elif "UPDATE factor_registry SET status" in text:
            self.conn.status_updates.append(params)
            self.rowcount = 1
        elif "UPDATE factor_registry" in text and "SET pinned" in text:
            self.conn.pin_updates.append(params)
            self.rowcount = 1
        elif "INSERT INTO factor_lifecycle_log" in text:
            self.conn.logs.append((text, params))

    def fetchall(self) -> list[tuple]:
        return self._result

    def fetchone(self) -> tuple | None:
        return self._result[0] if self._result else None


class _Conn:
    def __init__(
        self,
        *,
        registry: list[tuple] | None = None,
        strategy_rows: list[tuple] | None = None,
    ) -> None:
        self.registry = registry or []
        self.strategy_rows = strategy_rows or []
        self.factor_rows: list[tuple] = []
        self.log_rows: list[tuple] = []
        self.logs: list[tuple] = []
        self.status_updates: list[tuple] = []
        self.pin_updates: list[tuple] = []
        self.inserted: list[tuple] = []
        self.commits = 0

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def commit(self) -> None:
        self.commits += 1


def _strategy_row(strategy_id: int, config: StrategyConfig) -> tuple:
    lineage = json.dumps({"data_snapshot_date": "2026-01-01"})
    return (
        strategy_id,
        config.name,
        1,
        json.dumps(config.to_dict(), ensure_ascii=False),
        lineage,
        "active",
    )


def test_run_lifecycle_updates_status_and_config():
    config = _config()
    conn = _Conn(
        registry=[("momentum_20", "active", False, None)],
        strategy_rows=[_strategy_row(11, config)],
    )
    metrics = [MonthlyMetric(f"2026-0{month}", 0.01, 0.3) for month in range(1, 4)]

    result = run_lifecycle(conn, as_of=date(2026, 4, 30), series={"momentum_20": metrics})

    assert result["decisions"][0]["action"] == "review"
    assert conn.status_updates == [("review", "momentum_20")]
    assert conn.commits == 1
    assert conn.inserted, "应生成新版本策略配置"
    saved_config = json.loads(conn.inserted[0][2])
    weights = {item["name"]: item["weight"] for item in saved_config["factors"]}
    assert weights["momentum_20"] == pytest.approx(0.25)
    assert weights["turnover_5d"] == pytest.approx(0.75)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert any(params[4] == "downweight" for _, params in conn.logs)
    assert result["strategy_changes"][0]["strategy_id"] == 77


def test_run_lifecycle_pinned_writes_skip_log():
    conn = _Conn(registry=[("momentum_20", "active", True, "熊市保护")])
    metrics = [MonthlyMetric(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)]

    result = run_lifecycle(conn, as_of=date(2026, 7, 31), series={"momentum_20": metrics})

    assert result["decisions"][0]["action"] == "skip"
    assert conn.status_updates == []
    assert conn.inserted == []
    assert conn.logs
    params = conn.logs[0][1]
    assert params[4] == "skip"
    assert "熊市保护" in params[6]


def test_run_lifecycle_dry_run_does_not_write():
    conn = _Conn(registry=[("momentum_20", "active", False, None)])
    metrics = [MonthlyMetric(f"2026-0{month}", 0.0, 0.1) for month in range(1, 7)]

    result = run_lifecycle(
        conn,
        as_of=date(2026, 7, 31),
        series={"momentum_20": metrics},
        dry_run=True,
    )

    assert result["dry_run"] is True
    assert conn.status_updates == []
    assert conn.logs == []
    assert conn.commits == 0


def test_run_lifecycle_ignores_unknown_factor():
    conn = _Conn()
    result = run_lifecycle(conn, as_of=date(2026, 7, 31), series={"ghost": []})
    assert result["skipped_unknown"] == ["ghost"]


def test_pin_requires_reason_and_writes_log():
    conn = _Conn(registry=[("alpha", "active", False, None)])
    with pytest.raises(ValueError):
        pin_factor(conn, "alpha", "  ")

    result = pin_factor(conn, "alpha", "熊市保护", as_of=date(2026, 7, 31))
    assert result["pinned"] is True
    assert conn.pin_updates == [(True, "熊市保护", "alpha")]
    assert conn.logs and conn.logs[-1][1][4] == "pin"
    assert conn.logs[-1][1][5] == "熊市保护"


def test_lifecycle_payload_shape():
    conn = _Conn(registry=[("alpha", "active", False, None)])
    conn.factor_rows = [("alpha", "tech", 1, "review", True, "人工保护")]
    conn.log_rows = [
        (
            "alpha",
            date(2026, 6, 30),
            "active",
            "review",
            "review",
            None,
            None,
            None,
            {"consecutive_fail_months": 3},
            "连续 3 个月不达标",
            False,
        )
    ]
    payload = lifecycle_payload(conn)
    assert payload["factors"][0]["status"] == "review"
    assert payload["factors"][0]["pin_reason"] == "人工保护"
    assert payload["log"][0]["action"] == "review"
    assert payload["log"][0]["metrics"]["consecutive_fail_months"] == 3


# ---- API ----


class _Repo:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, int]] = []

    def factor_lifecycle(self, factor_name: str | None = None, limit: int = 50) -> dict:
        self.calls.append((factor_name, limit))
        return {
            "factors": [
                {
                    "factor_name": "alpha",
                    "category": "tech",
                    "version": 1,
                    "status": "review",
                    "pinned": True,
                    "pin_reason": "人工保护",
                }
            ],
            "log": [
                {
                    "factor_name": "alpha",
                    "as_of": "2026-06-30",
                    "from_status": "active",
                    "to_status": "review",
                    "action": "review",
                    "strategy_id": None,
                    "old_weight": None,
                    "new_weight": None,
                    "metrics": {"consecutive_fail_months": 3},
                    "reason": "连续 3 个月不达标",
                    "pinned": False,
                }
            ],
        }


def test_factor_lifecycle_api_returns_payload():
    repo = _Repo()
    with TestClient(create_app(repo)) as client:
        response = client.get(
            "/api/factor-lifecycle",
            params={"factor_name": "alpha", "limit": 10},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["factors"][0]["status"] == "review"
    assert body["log"][0]["action"] == "review"
    assert repo.calls == [("alpha", 10)]


# ---- 演练与前瞻收益 ----


def test_forward_returns_from_close():
    close = pd.DataFrame(
        {"S0": [10.0, 11.0, 12.1]},
        index=pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
    )
    forward = forward_returns_from_close(close)
    assert forward.iloc[0, 0] == pytest.approx(0.1)
    assert pd.isna(forward.iloc[-1, 0])


def test_drill_sequence_review_then_retire():
    report = run_drill(LifecycleRules())
    first, second = report["sequence"]
    assert first["decision"]["action"] == "review"
    assert first["status_after"] == "review"
    weights = {item["name"]: item["weight"] for item in first["factors_after"]}
    assert weights["rsi_14"] == pytest.approx(0.25)
    assert second["decision"]["action"] == "retire"
    assert second["status_after"] == "retired"
    assert [item["name"] for item in second["factors_after"]] == ["momentum_20"]
