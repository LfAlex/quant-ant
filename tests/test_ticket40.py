"""票 40 测试：组合优化器约束、三种方法、A/B 报告与配置默认值。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from quant.backtest.strategy_runner import StrategyRunSettings
from quant.portfolio import optimizer as optimizer_module
from quant.portfolio.ab import format_ab_table, optimizer_ab, period_label
from quant.portfolio.optimizer import (
    METHODS,
    OptimizerError,
    PortfolioConstraints,
    solve_portfolio,
)
from quant.strategy.config import PortfolioConfig, StrategyConfig
from quant.strategy.engine import ConfigurableStrategy

DATES = [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
SYMBOLS = ["600001.SH", "600002.SH", "600003.SH", "600004.SH"]
INDUSTRIES = {
    "600001.SH": "电子",
    "600002.SH": "电子",
    "600003.SH": "银行",
    "600004.SH": "医药",
}


def make_returns(seed: int = 40, n: int = 80, symbols: list[str] | None = None) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    names = symbols or SYMBOLS
    index = pd.bdate_range("2023-09-01", periods=n)
    return pd.DataFrame(
        rng.normal(0.0005, 0.015, size=(n, len(names))),
        index=index,
        columns=names,
    )


def assert_constraints(
    weights: dict[str, float],
    *,
    max_weight: float,
    industries: dict[str, str] | None = None,
    industry_max: float | None = None,
    previous: dict[str, float] | None = None,
    turnover_cap: float | None = None,
) -> None:
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-6)
    assert all(weight >= 0 for weight in weights.values())
    assert max(weights.values()) <= max_weight + 1e-6
    if industries and industry_max is not None:
        totals: dict[str, float] = {}
        for symbol, weight in weights.items():
            totals[industries.get(symbol, "未知")] = (
                totals.get(industries.get(symbol, "未知"), 0.0) + weight
            )
        assert max(totals.values()) <= industry_max + 1e-6
    if previous and turnover_cap is not None:
        names = set(weights) | set(previous)
        distance = sum(
            abs(weights.get(symbol, 0.0) - previous.get(symbol, 0.0)) for symbol in names
        )
        assert distance <= 2 * turnover_cap + 1e-6


# ---- 配置与约束校验 ----


def test_portfolio_config_defaults_to_ic_weight():
    config = StrategyConfig.from_dict(
        {
            "name": "默认组合",
            "factors": [{"name": "momentum_20", "weight": 1.0}],
            "filters": {},
        }
    )
    assert config.portfolio.optimizer == "ic_weight"
    assert config.portfolio.max_weight is None
    assert PortfolioConfig().optimizer in METHODS


def test_portfolio_config_rejects_unknown_optimizer():
    with pytest.raises(ValidationError):
        PortfolioConfig(optimizer="black_litterman")


def test_constraints_reject_illegal_values():
    with pytest.raises(OptimizerError, match="单票上限"):
        PortfolioConstraints(max_weight=1.2).validate(5)
    with pytest.raises(OptimizerError, match="单票上限"):
        PortfolioConstraints(max_weight=0.0).validate(5)
    with pytest.raises(OptimizerError, match="行业权重上限"):
        PortfolioConstraints(industry_max_weight=1.5).validate(5)
    with pytest.raises(OptimizerError, match="换手上限"):
        PortfolioConstraints(turnover_cap=1.5).validate(5)
    with pytest.raises(OptimizerError, match="风险厌恶"):
        PortfolioConstraints(risk_aversion=0).validate(5)


def test_infeasible_max_weight_for_full_investment():
    constraints = PortfolioConstraints(max_weight=0.2)
    # ic_weight 只做最小二乘投影，不强制满仓
    constraints.validate(3, require_full_investment=False)
    with pytest.raises(OptimizerError, match="满仓"):
        constraints.validate(3, require_full_investment=True)
    with pytest.raises(OptimizerError, match="满仓"):
        solve_portfolio(
            "mean_variance",
            ["A", "B", "C"],
            scores={"A": 1.0},
            returns=make_returns(symbols=["A", "B", "C"]),
            constraints=constraints,
        )


# ---- 三种优化器 ----


def test_ic_weight_matches_legacy_equal_weights():
    solution = solve_portfolio("ic_weight", SYMBOLS)
    assert solution.fallback is None
    expected = 1.0 / len(SYMBOLS)
    assert solution.weights == pytest.approx({symbol: expected for symbol in SYMBOLS})


def test_ic_weight_turnover_blend_matches_legacy():
    previous = {"600001.SH": 1.0}
    constraints = PortfolioConstraints(turnover_cap=0.2)
    solution = solve_portfolio(
        "ic_weight", SYMBOLS, previous_weights=previous, constraints=constraints
    )
    assert_constraints(
        solution.weights,
        max_weight=1.0,
        previous=previous,
        turnover_cap=0.2,
    )
    assert solution.weights["600001.SH"] == pytest.approx(0.8)
    assert solution.weights["600002.SH"] == pytest.approx(1.0 / 15.0)


def test_mean_variance_respects_caps_and_industry():
    returns = make_returns()
    constraints = PortfolioConstraints(max_weight=0.4, industry_max_weight=0.5)
    solution = solve_portfolio(
        "mean_variance",
        SYMBOLS,
        scores={"600001.SH": 3.0, "600002.SH": 2.0, "600003.SH": 0.0, "600004.SH": -1.0},
        returns=returns,
        industries=INDUSTRIES,
        constraints=constraints,
    )
    assert solution.fallback is None
    assert_constraints(
        solution.weights,
        max_weight=0.4,
        industries=INDUSTRIES,
        industry_max=0.5,
    )
    assert solution.weights.get("600001.SH", 0.0) > 0
    assert "portfolio_risk" in solution.diagnostics


def test_mean_variance_respects_turnover():
    constraints = PortfolioConstraints(max_weight=0.9, turnover_cap=0.2)
    previous = {"600001.SH": 1.0}
    solution = solve_portfolio(
        "mean_variance",
        SYMBOLS,
        scores={"600001.SH": 1.0, "600002.SH": 2.0, "600003.SH": 3.0, "600004.SH": 4.0},
        returns=make_returns(),
        previous_weights=previous,
        constraints=constraints,
    )
    assert_constraints(
        solution.weights,
        max_weight=0.9,
        previous=previous,
        turnover_cap=0.2,
    )


def test_risk_parity_equalizes_risk_contributions():
    solution = solve_portfolio("risk_parity", SYMBOLS, returns=make_returns())
    assert solution.fallback is None
    assert_constraints(solution.weights, max_weight=1.0)
    shares = solution.diagnostics["risk_contributions"]
    assert shares == pytest.approx({symbol: 0.25 for symbol in SYMBOLS}, abs=0.03)


def test_risk_parity_projects_onto_max_weight():
    constraints = PortfolioConstraints(max_weight=0.3)
    solution = solve_portfolio(
        "risk_parity", SYMBOLS, returns=make_returns(), constraints=constraints
    )
    assert solution.diagnostics["projected_to_constraints"] is True
    assert_constraints(solution.weights, max_weight=0.3)


def test_risk_parity_respects_industry_cap():
    constraints = PortfolioConstraints(max_weight=0.5, industry_max_weight=0.45)
    solution = solve_portfolio(
        "risk_parity",
        SYMBOLS,
        returns=make_returns(),
        industries=INDUSTRIES,
        constraints=constraints,
    )
    assert_constraints(
        solution.weights,
        max_weight=0.5,
        industries=INDUSTRIES,
        industry_max=0.45,
    )


def test_ic_weight_industry_constraint_uses_projection():
    constraints = PortfolioConstraints(industry_max_weight=0.45)
    solution = solve_portfolio(
        "ic_weight",
        SYMBOLS,
        industries=INDUSTRIES,
        constraints=constraints,
    )
    assert solution.diagnostics.get("projected_to_constraints") is True
    assert_constraints(
        solution.weights,
        max_weight=1.0,
        industries=INDUSTRIES,
        industry_max=0.45,
    )


# ---- cvxpy 缺失与数据缺失回退 ----


def test_ic_weight_works_without_cvxpy(monkeypatch):
    monkeypatch.setattr(optimizer_module, "cvxpy_available", lambda: False)
    solution = solve_portfolio("ic_weight", SYMBOLS)
    assert solution.fallback is None
    assert solution.weights == pytest.approx({symbol: 0.25 for symbol in SYMBOLS})


def test_ic_weight_industry_constraints_fall_back_without_cvxpy(monkeypatch):
    monkeypatch.setattr(optimizer_module, "cvxpy_available", lambda: False)
    solution = solve_portfolio(
        "ic_weight",
        SYMBOLS,
        industries=INDUSTRIES,
        constraints=PortfolioConstraints(industry_max_weight=0.45),
    )
    assert solution.fallback == "cvxpy_missing_industry_constraints_skipped"
    assert solution.weights == pytest.approx({symbol: 0.25 for symbol in SYMBOLS})


def test_advanced_optimizers_fall_back_without_cvxpy(monkeypatch):
    monkeypatch.setattr(optimizer_module, "cvxpy_available", lambda: False)
    for method in ("mean_variance", "risk_parity"):
        solution = solve_portfolio(method, SYMBOLS, returns=make_returns())
        assert solution.fallback == "cvxpy_missing"
        assert solution.weights == pytest.approx({symbol: 0.25 for symbol in SYMBOLS})


def test_mean_variance_falls_back_without_returns():
    solution = solve_portfolio("mean_variance", SYMBOLS, scores={"600001.SH": 1.0})
    assert solution.fallback == "no_return_panel"
    assert sum(solution.weights.values()) == pytest.approx(1.0)


def test_unknown_method_rejected():
    with pytest.raises(OptimizerError, match="未知优化器"):
        solve_portfolio("max_sharpe", SYMBOLS)


# ---- 引擎集成：优化器接入信号权重 ----


def _engine_market() -> tuple[dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame]:
    dates = pd.bdate_range("2024-01-02", periods=30)
    symbols = [f"6000{index:02d}.SH" for index in range(6)]
    rng = np.random.default_rng(7)
    panels = {
        name: pd.DataFrame(
            rng.normal(size=(len(dates), len(symbols))), index=dates, columns=symbols
        )
        for name in ("momentum_20", "roe_ttm")
    }
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": [(50.0 + 10 * index) for index in range(len(symbols))] * len(dates),
            "industry": ["科技" if index % 2 == 0 else "制造" for index in range(len(symbols))]
            * len(dates),
            "roe": 0.15,
            "debt_ratio": 0.3,
        },
        index=pd.MultiIndex.from_product([dates.date, symbols], names=["trade_date", "symbol"]),
    )
    returns = pd.DataFrame(
        rng.normal(0.0004, 0.012, size=(len(dates), len(symbols))),
        index=dates,
        columns=symbols,
    )
    return panels, meta, returns


def _engine_config(optimizer: str, **portfolio_overrides) -> StrategyConfig:
    return StrategyConfig.from_dict(
        {
            "name": f"优化器-{optimizer}",
            "factors": [
                {"name": "momentum_20", "weight": 0.6, "pre": ["zscore"]},
                {"name": "roe_ttm", "weight": 0.4, "pre": ["zscore"]},
            ],
            "filters": {},
            "selection": {"top_n": 4, "max_weight": 0.4, "weighting": "fixed"},
            "portfolio": {"optimizer": optimizer, **portfolio_overrides},
        }
    )


@pytest.mark.parametrize("optimizer", METHODS)
def test_engine_signals_use_optimizer_weights(optimizer):
    panels, meta, returns = _engine_market()
    engine = ConfigurableStrategy(
        _engine_config(optimizer),
        factor_panels=panels,
        meta=meta,
        return_panel=returns,
    )
    signals = engine.generate_signals(date(2024, 1, 25))
    assert signals
    weights = {signal.symbol: signal.weight for signal in signals}
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-6)
    assert max(weights.values()) <= 0.4 + 1e-6


def test_engine_ic_weight_default_unchanged_by_return_panel():
    panels, meta, returns = _engine_market()
    config = _engine_config("ic_weight")
    without = ConfigurableStrategy(config, panels, meta).generate_signals(date(2024, 1, 25))
    with_returns = ConfigurableStrategy(
        config, panels, meta, return_panel=returns
    ).generate_signals(date(2024, 1, 25))
    assert [(s.symbol, s.weight) for s in without] == [(s.symbol, s.weight) for s in with_returns]


# ---- A/B 报告 ----


def _ab_market() -> tuple[dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame, pd.Series]:
    dates = pd.bdate_range("2024-01-02", periods=70)
    symbols = [f"6000{index:02d}.SH" for index in range(6)]
    rng = np.random.default_rng(11)
    panels = {
        name: pd.DataFrame(
            rng.normal(size=(len(dates), len(symbols))), index=dates, columns=symbols
        )
        for name in ("momentum_20", "roe_ttm")
    }
    meta = pd.DataFrame(
        {
            "board": "主板",
            "is_st": False,
            "tradestatus": 1,
            "limit_up": False,
            "limit_down": False,
            "circ_mv": [(60.0 + 10 * index) for index in range(len(symbols))] * len(dates),
            "industry": ["科技" if index % 2 == 0 else "制造" for index in range(len(symbols))]
            * len(dates),
            "roe": 0.15,
            "debt_ratio": 0.3,
        },
        index=pd.MultiIndex.from_product([dates.date, symbols], names=["trade_date", "symbol"]),
    )
    returns = 0.0004 + rng.normal(0, 0.01, size=(len(dates), len(symbols)))
    close = pd.DataFrame(12 * np.exp(np.cumsum(returns, axis=0)), index=dates, columns=symbols)
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbol,
                "open": float(close.at[day, symbol]) * 0.999,
                "close": float(close.at[day, symbol]),
                "volume": 2_000_000.0,
            }
            for day in dates
            for symbol in symbols
        ]
    )
    benchmark = pd.Series(close.mean(axis=1).to_numpy(), index=dates, name="benchmark")
    return panels, meta, bars, benchmark


def test_optimizer_ab_report_structure():
    panels, meta, bars, benchmark = _ab_market()
    config = _engine_config("ic_weight")
    settings = StrategyRunSettings(
        start=date(2024, 1, 2), end=date(2024, 3, 29), initial_cash=1_000_000
    )
    report = optimizer_ab(config, panels, meta, bars, benchmark, settings, rebalance="monthly")

    assert report["strategy"] == config.name
    assert report["baseline"] == "ic_weight"
    assert [row["optimizer"] for row in report["rows"]] == list(METHODS)
    for row in report["rows"]:
        for key in (
            "total_return",
            "annualized_return",
            "volatility",
            "max_drawdown",
            "sharpe_ratio",
            "turnover",
            "total_cost",
            "cost_ratio",
            "n_trades",
            "delta_total_return",
            "delta_turnover",
            "delta_cost",
        ):
            assert key in row
        assert row["total_cost"] >= 0
    assert report["rows"][0]["delta_total_return"] == 0.0
    assert "不会自动切换" in report["note"]

    table = format_ab_table(report)
    for method in METHODS:
        assert method in table
    assert "成本(万)" in table
    assert period_label(settings.start, settings.end) == "2024-01-02 ~ 2024-03-29"
