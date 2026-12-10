"""票 85：配置卫生建议与批量修正的纯函数行为。"""

from __future__ import annotations

from scripts.audit_strategy_configs import apply_suggestions, suggestions


def _legacy_config() -> dict:
    return {
        "style": "short_term",
        "filters": {"st": True, "suspend": True, "mktcap": None},
        "selection": {"turnover_cap": None, "max_weight": 1.0},
        "portfolio": {"max_weight": None, "turnover_cap": None},
        "backtest": {"deal": "current_bar"},
    }


def test_suggestions_cover_hard_filters_and_portfolio_limits():
    rec = suggestions("测试策略", _legacy_config())

    assert rec["filters.suspend"] is False
    assert rec["filters.st"] is False
    assert rec["filters.mktcap"] == [30, 3000]
    assert rec["backtest.deal"] == "T1_open"
    assert rec["selection.turnover_cap"] == 0.5
    assert rec["selection.max_weight"] == 0.1
    assert rec["portfolio.max_weight"] == 0.1
    assert rec["portfolio.turnover_cap"] == 0.5


def test_suggestions_are_empty_for_a_clean_config():
    clean = {
        "filters": {"st": False, "suspend": False, "mktcap": [30, 3000]},
        "selection": {"turnover_cap": 0.4, "max_weight": 0.1},
        "portfolio": {"max_weight": 0.1, "turnover_cap": 0.4},
        "backtest": {"deal": "T1_open"},
    }

    assert suggestions("测试策略", clean) == {}


def test_apply_suggestions_is_nested_and_does_not_mutate_input():
    original = _legacy_config()
    rec = suggestions("测试策略", original)

    updated = apply_suggestions(original, rec)

    assert original["filters"]["suspend"] is True
    assert updated["filters"]["suspend"] is False
    assert updated["filters"]["mktcap"] == [30, 3000]
    assert updated["portfolio"]["max_weight"] == 0.1
    assert updated["backtest"]["deal"] == "T1_open"
