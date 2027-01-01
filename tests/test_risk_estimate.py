from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from quant.research_ai.shadow import REQUIRED, attribute_deltas, promotion
from quant.risk.model import (
    STYLES,
    attribution,
    bias_statistic,
    cross_section,
    estimate,
    exposures,
    residual_ic,
)


def test_shadow_fee_contribution_uses_each_prior_nav():
    rows = [
        {"baseline": {"nav": 100}, "candidate": {"nav": 200}, "delta": None},
        {"baseline": {"fees": 1}, "candidate": {"fees": 4}, "delta": 0.03},
    ]
    assert attribute_deltas(rows, True) == {"above": 1, "within": 0, "below": 0, "unavailable": 1}
    assert rows[1]["fee_contribution"] == pytest.approx(-0.01)
    assert rows[1]["before_fee_delta"] == pytest.approx(0.04)
    assert attribute_deltas(rows, False)["unavailable"] == 2
    assert rows[1]["delta"] is None and rows[1]["fee_contribution"] is None


def test_shadow_gates_are_independent():
    days = [date(2025, 1, 1) + timedelta(days=offset) for offset in range(20)]
    checks = dict.fromkeys(REQUIRED, True)
    assert promotion(days, checks)["process_passed"]
    assert not promotion(days, checks)["eligible"]
    late = date(2025, 4, 1)
    assert promotion([days[0], late], checks)["stage_passed"]
    assert not promotion([days[0], late], checks)["eligible"]
    assert not promotion(days + [late], {})["eligible"]
    assert promotion(days + [late], checks)["eligible"]


def test_target_volatility_accepts_concentration_limits():
    from quant.portfolio.optimizer import OptimizerError, PortfolioConstraints, solve_portfolio
    from quant.risk.model import Corrections, RiskEstimate

    labels = ["A", "B"]
    model = RiskEstimate(
        pd.DataFrame({"size": [-1.0, 1.0]}, index=labels),
        pd.DataFrame({"size": [0.0001]}, index=["size"]),
        pd.Series([0.0001, 0.0001], index=labels),
        pd.DataFrame(),
        True,
        Corrections(),
    )
    with pytest.raises(OptimizerError, match="DEGRADED"):
        solve_portfolio("mean_variance", labels, risk_model=model, sigma_target=0.15)
    model.degraded = False
    with pytest.raises(OptimizerError, match="risk_aversion"):
        solve_portfolio(
            "mean_variance",
            labels,
            constraints=PortfolioConstraints(risk_aversion=1),
            risk_model=model,
            sigma_target=0.15,
        )
    pytest.importorskip("cvxpy")
    result = solve_portfolio(
        "mean_variance",
        labels,
        scores={"A": 1, "B": 0},
        constraints=PortfolioConstraints(max_weight=0.7),
        risk_model=model,
        sigma_target=0.15,
        exposure_limits={"size": 0.2},
    )
    assert result.weights["A"] == pytest.approx(0.6, abs=1e-5)
    assert result.diagnostics["portfolio_risk"] * 252 <= 0.15**2


def test_covariance_imputation_and_attribution():
    rng = np.random.default_rng(42)
    raw = pd.DataFrame(rng.normal(size=(80, 10)), columns=list(STYLES))
    raw["industry"] = ["A", "B"] * 40
    raw["float_cap"] = np.exp(raw["size"])
    raw.loc[0, "beta"] = np.nan
    design, missing = exposures(raw)
    assert missing.loc[0, "beta"]
    dates = pd.bdate_range("2022-01-01", periods=540)
    factors = pd.DataFrame(
        rng.normal(scale=0.003, size=(540, len(design.columns))),
        index=dates,
        columns=design.columns,
    )
    residuals = pd.DataFrame(rng.normal(scale=0.01, size=(540, 80)), index=dates)
    cold = estimate(raw, factors.head(100), residuals.head(100))
    with pytest.raises(ValueError, match="DEGRADED"):
        cold.asset_covariance(list(raw.index))
    model = estimate(raw, factors, residuals)
    assert model.digest() == estimate(raw, factors, residuals).digest()
    covariance = model.asset_covariance(list(raw.index))
    assert np.linalg.eigvalsh(covariance).min() >= 0
    realized = pd.DataFrame(rng.multivariate_normal(np.zeros(80), covariance, size=1000))
    assert 0.90 < bias_statistic(model, realized) < 1.10
    returns = realized.iloc[0]
    fitted, errors = cross_section(design, returns, raw["float_cap"])
    assert np.allclose(design @ fitted + errors, returns)
    weights = pd.Series(1 / 80, index=raw.index)
    parts = attribution(model, weights, fitted, returns)
    assert sum(
        parts[key] for key in ("style_and_country", "industry", "specific")
    ) == pytest.approx(parts["total"])
    assert residual_ic(design["size"], returns, design) is None


def test_frozen_risk_validation():
    from scripts.validate_risk import validate

    rng = np.random.default_rng(17)
    raw = pd.DataFrame(rng.normal(size=(30, 10)), columns=list(STYLES))
    raw["industry"] = ["A", "B"] * 15
    raw["float_cap"] = np.exp(raw["size"])
    raw["portfolio_weight"] = 1 / 30
    raw["benchmark_weight"] = rng.dirichlet(np.ones(30))
    design, _ = exposures(raw)
    days = pd.bdate_range("2022-01-03", periods=540)
    factors = pd.DataFrame(
        rng.normal(scale=0.003, size=(540, len(design.columns))), index=days, columns=design.columns
    )
    residuals = pd.DataFrame(rng.normal(scale=0.01, size=(540, 30)), index=days)
    inputs = raw, factors, residuals
    covariance = estimate(*inputs).asset_covariance(list(raw.index))
    held = pd.DataFrame(
        rng.multivariate_normal(np.zeros(30), covariance, size=270),
        index=pd.bdate_range(days[-1] + timedelta(days=1), periods=270),
    )
    report = validate(inputs, held)
    assert report["within_range"] and report["tracking_error"]["within_range"]
    assert len(report["corrections"]) == 4
    doubled = validate(inputs, held * 2)
    assert doubled["model"] == report["model"]
    assert doubled["bias"] == pytest.approx(report["bias"] * 2)
    assert doubled["tracking_error"]["ratio"] == pytest.approx(
        report["tracking_error"]["ratio"] / 2
    )
    with pytest.raises(ValueError, match="12 个月"):
        validate(inputs, held.iloc[:250])
    with pytest.raises(ValueError, match="样本外"):
        validate(inputs, held.drop(columns=0))
    with pytest.raises(ValueError, match="样本外"):
        validate(inputs, held.rename(index={held.index[0]: days[-1]}))

    calibration = held.iloc[:60].copy() * 1.5
    later = held.copy()
    later.index = pd.bdate_range(calibration.index[-1] + timedelta(days=1), periods=len(held))
    combined = pd.concat([calibration, later])
    calibrated = validate(inputs, combined, calibration_days=60)
    assert calibrated["days"] == len(held)
    assert calibrated["bias"] == pytest.approx(report["bias"])
    adjusted = calibrated["calibration"]
    scale = adjusted["volatility_multiplier"]
    assert adjusted["bias"] == pytest.approx(report["bias"] / scale)
    assert adjusted["tracking_error"]["ratio"] == pytest.approx(
        report["tracking_error"]["ratio"] * scale
    )
    changed = validate(inputs, pd.concat([calibration, later * 2]), calibration_days=60)
    assert changed["calibration"]["model"] == adjusted["model"]
    with pytest.raises(ValueError, match="12 个月"):
        validate(inputs, held, calibration_days=60)
