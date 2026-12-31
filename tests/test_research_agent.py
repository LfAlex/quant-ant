"""合成模型和独立数据库 schema 覆盖研究自动调度。"""

import json

import pandas as pd
import pytest

from quant.factor.storage import factor_path
from quant.research_ai.actions import ActionName
from quant.research_ai.agent import proposal, validate_protocol
from quant.research_ai.evidence import attribution, compare, factor_snapshot
from quant.research_ai.experimental import candidate_factor, evaluate_factor, trial_config
from quant.strategy.config import StrategyConfig


def envelope(action, payload):
    return json.dumps(
        {
            "schema_version": "research-action-v1",
            "action": action,
            "payload": payload,
            "reason": "test",
        }
    )


BASE = StrategyConfig.from_dict(
    {"name": "test", "factors": [{"name": "momentum_20", "weight": 1.0}]}
)
PROTOCOL = {
    "agent": True,
    "research_window": ["2021-01-01", "2021-03-31"],
    "select_window": ["2021-04-01", "2021-06-30"],
    "shadow_window": ["2021-07-01", "2021-09-30"],
    "min_coverage": 0.8,
    "max_correlation": 0.9,
    "seed": 42,
    "fee_multiplier_stress": [1.0],
    "rebalance": "daily",
}


def test_research_guardrails():
    validate_protocol(PROTOCOL)
    with pytest.raises(ValueError):
        validate_protocol({**PROTOCOL, "shadow_window": PROTOCOL["research_window"]})
    assert not proposal(envelope("publish", {}), BASE).accepted
    assert not proposal(
        envelope("patch_config", {"ops": [{"op": "set", "path": "backtest.fee", "value": 0}]}), BASE
    ).accepted
    assert not compare({}, {})["improved"]
    assert (
        attribution([{"exit_reason": "stop", "pnl": -3, "fee": 2}])["realized_by_exit"]["stop"][
            "pnl"
        ]
        == -3
    )


def test_factor_snapshot_uses_only_requested_day(tmp_path):
    day = pd.Timestamp("2021-01-04").date()
    path = factor_path(tmp_path, "momentum_20", day)
    path.parent.mkdir(parents=True)
    pd.DataFrame({"symbol": ["A", "B", "C"], "value": [1.0, 3.0, float("inf")]}).to_parquet(path)
    summary = factor_snapshot(tmp_path, ["momentum_20"], day, ["B"])
    assert summary["momentum_20"] == {"count": 2, "median": 2.0, "values": {"B": 3.0}}


def test_isolated_factor():
    dsl = {"op": "rank", "args": [{"field": "volume"}]}
    receipt = proposal(
        envelope(
            "propose_factor",
            {"name": "test", "dsl": dsl, "hypothesis": "volume", "falsify_if": "negative IC"},
        ),
        BASE,
    )
    assert receipt.accepted
    candidate = candidate_factor(None, 1, ActionName.PROPOSE_FACTOR, receipt.payload, BASE)
    config = trial_config({"resolved_config": candidate.config.to_dict(), "dsl": dsl})
    panels = {}
    bars = pd.DataFrame(
        {
            "trade_date": pd.date_range("2021-01-01", periods=3).repeat(3),
            "symbol": ["A", "B", "C"] * 3,
            "volume": [1, 2, 3] * 3,
            "close": [1, 2, 3, 1, 3, 5, 1, 4, 8],
        }
    )
    review = evaluate_factor(dsl, bars, panels, PROTOCOL)
    assert review["coverage"] == 1 and review["ic_days"] == 2
    assert review["name"] in config.factor_names and review["name"] in panels
    assert review["name"] not in BASE.factor_names
    with pytest.raises(ValueError, match="相关性"):
        evaluate_factor(dsl, bars, panels, PROTOCOL)
