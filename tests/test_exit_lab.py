from datetime import date

import pytest

from quant.backtest.cost_budget import cost_budget
from quant.backtest.market_rules import default_rule_book
from quant.backtest.strategy_runner import StrategyRunSettings
from quant.strategy.factory import get_factory_config
from scripts.run_exit_lab import STYLES, decision, variant


def test_two_style_gate_requires_all_tiers_and_valid_runs():
    rows = [
        dict(
            name=name,
            tier=tier,
            arm=arm,
            valid=True,
            n_trades=2,
            total_return=0.2 if arm == "committee" and style in {"趋势", "箱体"} else 0.1,
            max_drawdown=-0.1 if arm == "committee" else -0.2,
        )
        for name, style in STYLES.items()
        for tier in ("low", "mid", "high")
        for arm in ("factory", "committee")
    ]
    assert set(decision(rows)) == {"趋势", "箱体"}
    rows[0]["valid"] = False
    assert not decision(rows)


@pytest.mark.parametrize("name", STYLES)
def test_arm_preserves_presets(name):
    base = get_factory_config(name)
    before = base.model_dump()
    scale = variant(base, "scale_out").exit_rules
    committee = variant(base, "committee").exit_rules
    assert scale and scale.take_profit_r == 2
    assert committee and committee.exit_stack
    assert variant(base, "factory").model_dump() == before == base.model_dump()


def test_cost_limit_warn_reject_and_pass():
    settings = StrategyRunSettings(date(2024, 1, 1), date(2025, 1, 1))
    rules = default_rule_book()
    assert cost_budget(settings, rules, 10, "daily", 0.2)["exceeded"]
    with pytest.raises(ValueError, match="超出预算"):
        cost_budget(settings, rules, 10, "daily", 0.2, strict=True)
    assert not cost_budget(settings, rules, 10, "monthly", 0.2, strict=True)["exceeded"]
    assert (
        cost_budget(settings, rules, 200, "monthly", 0.2)["estimate"]
        > cost_budget(settings, rules, 10, "monthly", 0.2)["estimate"]
    )
