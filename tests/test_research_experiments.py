import numpy as np
import pandas as pd
import pytest

from quant.research_ai.autotune import (
    Search,
    SearchMonitor,
    SearchPruned,
    exp3,
    objective_score,
    suggest,
)
from quant.research_ai.rl.position import actions, check_state, rolling_state, split
from scripts.validate_factory import grade, regimes


def test_default_research_switches_are_closed(monkeypatch):
    from quant.core.config import Settings

    switches = (
        "research_ai_enabled",
        "research_shadow_enabled",
        "research_publish_enabled",
        "research_model_enabled",
        "rollout_enabled",
        "rollout_include_cross_owner",
        "rollout_allow_atomic",
    )
    for name in switches:
        monkeypatch.delenv(f"QUANT_{name.upper()}", raising=False)
    settings = Settings(_env_file=None, database_url="postgresql://localhost/test")
    assert all(getattr(settings, name) is False for name in switches)


def test_rollout_quantitative_checks():
    from quant.research_ai.rollout_review import verdict

    base = dict(n_trades=5, fees=100, max_drawdown=-0.2, total_return=0.12, sharpe_ratio=1)
    better = {**base, "total_return": 0.15}
    assert verdict(base, better, {"other": 0.4}) is None
    assert verdict(base, better, {"other": -0.95}) == "DUPLICATE_FACTOR"
    assert verdict(base, {**better, "fees": 101}, {}) == "ROLLOUT_COST_INCREASED"
    assert verdict(base, {**better, "max_drawdown": -0.3}, {}) == "ROLLOUT_RISK_INCREASED"
    assert verdict(base, {**better, "degraded": True}, {}) == "ROLLOUT_DEGRADED"


def test_search_pruning_and_objective():
    pytest.importorskip("optuna")
    monitor = SearchMonitor([{"20": 0.1, "40": 0.1, "60": 0.1}] * 5)
    for step in range(1, 60):
        monitor.observe(step, 1.0)
    with pytest.raises(SearchPruned):
        monitor.observe(60, 0.9)
    assert monitor.path["60"] == pytest.approx(-0.2)
    assert (
        objective_score(
            {"n_trades": 1, "total_return": 0.5, "max_drawdown": -0.2, "sharpe_ratio": 2}
        )
        == 0.5
    )
    assert objective_score({"n_trades": 0}) is None


def test_search_is_reproducible_and_stops():
    pytest.importorskip("optuna")
    search = Search.model_validate(
        {
            "campaign_id": 1,
            "snapshot_id": 1,
            "limit": 30,
            "space": {"selection.top_n": {"kind": "int", "low": 3, "high": 40}},
        }
    )
    assert suggest(search, []) == suggest(search, [])
    assert suggest(search, [], suggest(search, [])) != suggest(search, [])
    assert suggest(search, [{"score": 1}] * 21) is None


def test_bandit_is_normalized_and_bounded():
    base = {"a": 0.5, "b": 0.5}
    updated = exp3(base, "a", 1, 0)
    assert updated["a"] > 0.5
    assert sum(updated.values()) == pytest.approx(1)
    with pytest.raises(ValueError, match="WEIGHT_CHANGE_LIMIT"):
        exp3(base, "a", 1, 0, cap=0.0001)


def test_state_uses_only_past_observations_and_embargo():
    raw = pd.DataFrame(np.random.default_rng(1).normal(size=(200, 20)))
    check_state(raw, rolling_state(raw))
    with pytest.raises(ValueError, match="STATE_LEAKAGE"):
        check_state(raw, (raw - raw.mean()) / raw.std())
    left, middle, right = split(200, 4, 5)
    assert left.stop + 9 == middle.start and middle.stop + 9 == right.start
    positions = actions(raw.to_numpy(), np.ones(20))
    assert positions.min() >= 0 and positions.max() <= 1
    assert np.max(np.abs(np.diff(positions))) <= 0.100001


def test_regime_is_lagged_and_incomplete_evidence_is_never_trusted():
    benchmark = pd.Series([0.002] * 60 + [-0.8])
    assert regimes(benchmark, benchmark)["牛"]["days"] == 1
    assert grade(0.01, "pass", False) == "存疑"
    assert grade(0.6, "pass", True) == "过拟合"
    assert grade(0.05, "pass", True) == "可信"
