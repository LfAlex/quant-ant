"""组合权重优化（票 40）：IC 等权、均值方差、风险平价。

cvxpy 为可选依赖：`ic_weight` 无 cvxpy 也能给出等权结果；均值方差/风险平价
在 cvxpy 缺失时回退等权并记录 fallback 原因，保证回测链路不中断。

所有方法输出 `symbol -> weight`，权重和尽量为 1；约束包括单票上限、行业
权重上限/偏离、换手上限。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
import pandas as pd

from quant.core.logger import logger
from quant.risk.model import RiskEstimate

METHODS = ("ic_weight", "mean_variance", "risk_parity")
Optimizer = Literal["ic_weight", "mean_variance", "risk_parity"]

WEIGHT_EPS = 1e-9
DAILY_ALPHA_SCALE = 0.002


class OptimizerError(ValueError):
    """优化器参数或求解失败。"""


@dataclass(frozen=True)
class PortfolioConstraints:
    """组合约束（全部为可选，缺省不启用）。"""

    max_weight: float = 1.0
    turnover_cap: float | None = None
    industry_max_weight: float | None = None
    industry_max_deviation: float | None = None
    risk_aversion: float | None = None
    covariance_lookback_days: int = 60

    def validate(self, n_assets: int, *, require_full_investment: bool = False) -> None:
        if n_assets < 1:
            raise OptimizerError("组合至少需要 1 只标的")
        if not 0 < self.max_weight <= 1:
            raise OptimizerError(f"单票上限必须在 (0, 1] 内，当前 {self.max_weight}")
        if require_full_investment and self.max_weight * n_assets < 1 - 1e-9:
            raise OptimizerError(
                f"单票上限 {self.max_weight} × {n_assets} 只 < 1，无法满足满仓约束"
            )
        if self.turnover_cap is not None and not 0 < self.turnover_cap <= 1:
            raise OptimizerError(f"换手上限必须在 (0, 1] 内，当前 {self.turnover_cap}")
        if self.industry_max_weight is not None and not 0 < self.industry_max_weight <= 1:
            raise OptimizerError(f"行业权重上限必须在 (0, 1] 内，当前 {self.industry_max_weight}")
        if self.industry_max_deviation is not None and not 0 <= self.industry_max_deviation <= 1:
            raise OptimizerError(
                f"行业偏离上限必须在 [0, 1] 内，当前 {self.industry_max_deviation}"
            )
        if self.risk_aversion is not None and (
            self.risk_aversion <= 0 or not np.isfinite(self.risk_aversion)
        ):
            raise OptimizerError("风险厌恶系数必须为正")


@dataclass
class PortfolioSolution:
    """一次组合优化的结果与诊断。"""

    method: str
    weights: dict[str, float]
    diagnostics: dict[str, Any] = field(default_factory=dict)
    fallback: str | None = None

    @property
    def total_weight(self) -> float:
        return sum(self.weights.values())


def cvxpy_available() -> bool:
    try:
        import cvxpy  # noqa: F401
    except ImportError:
        return False
    return True


def solve_portfolio(
    method: str,
    symbols: Sequence[str],
    *,
    scores: Mapping[str, float] | None = None,
    returns: pd.DataFrame | None = None,
    industries: Mapping[str, str] | None = None,
    benchmark_industry_weights: Mapping[str, float] | None = None,
    previous_weights: Mapping[str, float] | None = None,
    constraints: PortfolioConstraints | None = None,
    risk_model: RiskEstimate | None = None,
    sigma_target: float | None = None,
    exposure_limits: Mapping[str, float] | None = None,
) -> PortfolioSolution:
    """按指定方法求解目标权重。

    - ic_weight：等权基线；有行业约束时用最小二乘投影到可行域（需 cvxpy）
    - mean_variance：max μᵀw − λ/2·wᵀΣw，μ 由截面分数标准化得到
    - risk_parity：等风险贡献（对数障碍凸形式）
    """
    names = [str(symbol) for symbol in symbols]
    if method not in METHODS:
        raise OptimizerError(f"未知优化器 {method!r}，可选：{list(METHODS)}")
    cons = constraints or PortfolioConstraints()
    if sigma_target is not None and (sigma_target <= 0 or not np.isfinite(sigma_target)):
        raise OptimizerError("sigma_target 必须为正")
    if sigma_target is not None and cons.risk_aversion is not None:
        raise OptimizerError("sigma_target 与显式 risk_aversion 不能同时使用")
    if (sigma_target is not None or exposure_limits) and risk_model is None:
        raise OptimizerError("风险约束需要指定模型版本")
    if risk_model is not None:
        if risk_model.degraded:
            raise OptimizerError("RISK_MODEL_DEGRADED")
        if method != "mean_variance" or not cvxpy_available():
            raise OptimizerError("风险约束要求 mean_variance 和 cvxpy")
        for style, limit in (exposure_limits or {}).items():
            if style not in risk_model.design.columns or not np.isfinite(limit) or limit < 0:
                raise OptimizerError("无效的风格暴露上限")
    cons.validate(len(names), require_full_investment=method != "ic_weight")
    if not names:
        return PortfolioSolution(method=method, weights={})

    industries = {str(k): str(v) for k, v in (industries or {}).items()}
    previous = {str(k): float(v) for k, v in (previous_weights or {}).items()}
    has_industry_constraints = (
        cons.industry_max_weight is not None or cons.industry_max_deviation is not None
    )

    if method == "ic_weight" and not has_industry_constraints:
        weights = _legacy_equal_weights(names, previous, cons)
        return PortfolioSolution(method=method, weights=weights)

    if method == "ic_weight":
        if not cvxpy_available():
            logger.warning("cvxpy 缺失：ic_weight 跳过行业约束，使用等权")
            return PortfolioSolution(
                method=method,
                weights=_legacy_equal_weights(names, previous, cons),
                fallback="cvxpy_missing_industry_constraints_skipped",
            )
        return _solve_ic_projection(
            names,
            industries,
            benchmark_industry_weights,
            previous,
            cons,
        )

    cov = (
        risk_model.asset_covariance(names)
        if risk_model is not None
        else _covariance(names, returns, cons.covariance_lookback_days)
    )
    if not cvxpy_available():
        logger.warning("cvxpy 缺失：{} 回退等权", method)
        return PortfolioSolution(
            method=method,
            weights=_legacy_equal_weights(names, previous, cons),
            fallback="cvxpy_missing",
        )
    if cov is None:
        logger.warning("{} 缺少收益序列：回退等权", method)
        return PortfolioSolution(
            method=method,
            weights=_legacy_equal_weights(names, previous, cons),
            fallback="no_return_panel",
        )

    if method == "mean_variance":
        return _solve_mean_variance(
            names,
            scores or {},
            cov,
            industries,
            benchmark_industry_weights,
            previous,
            cons,
            risk_model,
            sigma_target,
            exposure_limits,
        )
    return _solve_risk_parity(
        names,
        cov,
        industries,
        benchmark_industry_weights,
        previous,
        cons,
    )


def _legacy_equal_weights(
    names: Sequence[str],
    previous: Mapping[str, float],
    cons: PortfolioConstraints,
) -> dict[str, float]:
    """与 ConfigurableStrategy 原有等权逻辑一致（含换手混合）。"""
    n = len(names)
    base = min(1.0 / n, cons.max_weight)
    target = {symbol: base for symbol in names}
    if not previous or cons.turnover_cap is None:
        return target

    symbols = set(target) | set(previous)
    delta = {s: target.get(s, 0.0) - previous.get(s, 0.0) for s in symbols}
    turnover = 0.5 * sum(abs(value) for value in delta.values())
    if turnover <= cons.turnover_cap or turnover == 0:
        return target
    alpha = cons.turnover_cap / turnover
    blended = {symbol: previous.get(symbol, 0.0) + alpha * delta[symbol] for symbol in symbols}
    return {symbol: weight for symbol, weight in blended.items() if weight > WEIGHT_EPS}


def _covariance(
    names: Sequence[str],
    returns: pd.DataFrame | None,
    lookback: int,
) -> np.ndarray | None:
    if returns is None or returns.empty:
        return None
    frame = returns.copy()
    frame.columns = [str(column) for column in frame.columns]
    frame = frame.reindex(columns=list(names))
    if frame.dropna(how="all").empty:
        return None
    tail = frame.tail(max(lookback, 2))
    cov = tail.cov().to_numpy(dtype=float)
    if not np.isfinite(cov).all():
        cov = np.nan_to_num(cov, nan=0.0, posinf=0.0, neginf=0.0)
    cov = (cov + cov.T) / 2
    return cov + np.eye(len(names)) * 1e-8


def _industry_benchmark(
    names: Sequence[str],
    industries: Mapping[str, str],
    benchmark: Mapping[str, float] | None,
) -> dict[str, float]:
    if benchmark:
        return {str(k): float(v) for k, v in benchmark.items()}
    totals: dict[str, float] = {}
    for symbol in names:
        industry = industries.get(symbol, "未知")
        totals[industry] = totals.get(industry, 0.0) + 1.0 / len(names)
    return totals


def _apply_common_constraints(
    cp: Any,
    w: Any,
    names: Sequence[str],
    industries: Mapping[str, str],
    benchmark: Mapping[str, float],
    previous: Mapping[str, float],
    cons: PortfolioConstraints,
) -> list[Any]:
    constraints = [cp.sum(w) == 1, w >= 0, w <= cons.max_weight]
    if previous:
        prev_vec = np.array([previous.get(symbol, 0.0) for symbol in names], dtype=float)
        if cons.turnover_cap is not None:
            constraints.append(cp.norm1(w - prev_vec) <= 2 * cons.turnover_cap + 1e-9)
    groups: dict[str, list[int]] = {}
    for index, symbol in enumerate(names):
        groups.setdefault(industries.get(symbol, "未知"), []).append(index)
    benchmark = _industry_benchmark(names, industries, benchmark)
    for industry in sorted(set(groups) | set(benchmark)):
        indexes = groups.get(industry)
        if not indexes:
            continue
        expr = cp.sum(w[indexes])
        if cons.industry_max_weight is not None:
            constraints.append(expr <= cons.industry_max_weight + 1e-9)
        if cons.industry_max_deviation is not None:
            center = benchmark.get(industry, 0.0)
            constraints.append(expr <= center + cons.industry_max_deviation + 1e-9)
            constraints.append(expr >= center - cons.industry_max_deviation - 1e-9)
    return constraints


def _solve(cp: Any, problem: Any) -> None:
    for solver in (cp.CLARABEL, cp.SCS):
        try:
            problem.solve(solver=solver)
        except Exception as exc:  # noqa: BLE001 - 求解器异常统一转为业务错误
            logger.warning("优化器 {} 失败：{}", solver, exc)
            continue
        if problem.status in (cp.OPTIMAL, cp.OPTIMAL_INACCURATE):
            return
    raise OptimizerError(f"组合优化无可行解：status={problem.status}")


def _finalize(names: Sequence[str], values: Any) -> dict[str, float]:
    raw = np.asarray(values, dtype=float)
    raw = np.where(np.isfinite(raw) & (raw > WEIGHT_EPS), raw, 0.0)
    total = raw.sum()
    if total <= 0:
        return {symbol: 1.0 / len(names) for symbol in names}
    raw = raw / total
    rounded = {symbol: round(float(weight), 6) for symbol, weight in zip(names, raw, strict=True)}
    residual = round(1.0 - sum(rounded.values()), 6)
    if residual:
        largest = max(rounded, key=lambda item: rounded[item])
        rounded[largest] = round(rounded[largest] + residual, 6)
    return {symbol: weight for symbol, weight in rounded.items() if weight > 0}


def _solve_ic_projection(
    names: Sequence[str],
    industries: Mapping[str, str],
    benchmark: Mapping[str, float] | None,
    previous: Mapping[str, float],
    cons: PortfolioConstraints,
) -> PortfolioSolution:
    import cvxpy as cp

    target = np.array([1.0 / len(names)] * len(names))
    w = cp.Variable(len(names), nonneg=True)
    constraints = _apply_common_constraints(
        cp, w, names, industries, benchmark or {}, previous, cons
    )
    problem = cp.Problem(cp.Minimize(cp.sum_squares(w - target)), constraints)
    _solve(cp, problem)
    return PortfolioSolution(
        method="ic_weight",
        weights=_finalize(names, w.value),
        diagnostics={"projected_to_constraints": True},
    )


def _standardized_scores(names: Sequence[str], scores: Mapping[str, float]) -> np.ndarray:
    values = np.array([float(scores.get(symbol, 0.0) or 0.0) for symbol in names])
    values = np.where(np.isfinite(values), values, 0.0)
    std = float(values.std())
    if std <= 1e-12:
        return np.zeros(len(names))
    return (values - values.mean()) / std * DAILY_ALPHA_SCALE


def _solve_mean_variance(
    names: Sequence[str],
    scores: Mapping[str, float],
    covariance: np.ndarray,
    industries: Mapping[str, str],
    benchmark: Mapping[str, float] | None,
    previous: Mapping[str, float],
    cons: PortfolioConstraints,
    risk_model: RiskEstimate | None,
    sigma_target: float | None,
    exposure_limits: Mapping[str, float] | None,
) -> PortfolioSolution:
    import cvxpy as cp

    mu = _standardized_scores(names, scores)
    w = cp.Variable(len(names), nonneg=True)
    variance = cp.quad_form(w, cp.psd_wrap(covariance))
    objective = cp.Maximize(
        mu @ w if sigma_target is not None else mu @ w - (cons.risk_aversion or 1.0) / 2 * variance
    )
    constraints = _apply_common_constraints(
        cp, w, names, industries, benchmark or {}, previous, cons
    )
    if sigma_target is not None:
        constraints.append(252 * variance <= sigma_target**2)
    if risk_model is not None:
        for style, limit in (exposure_limits or {}).items():
            constraints.append(cp.abs(risk_model.design.loc[names, style].to_numpy() @ w) <= limit)
    problem = cp.Problem(objective, constraints)
    _solve(cp, problem)
    weights = _finalize(names, w.value)
    risk = float(
        np.array([weights.get(s, 0.0) for s in names])
        @ covariance
        @ np.array([weights.get(s, 0.0) for s in names])
    )
    return PortfolioSolution(
        method="mean_variance",
        weights=weights,
        diagnostics={
            "risk_aversion": None if sigma_target is not None else cons.risk_aversion or 1.0,
            "portfolio_risk": risk,
        },
    )


def _solve_risk_parity(
    names: Sequence[str],
    covariance: np.ndarray,
    industries: Mapping[str, str],
    benchmark: Mapping[str, float] | None,
    previous: Mapping[str, float],
    cons: PortfolioConstraints,
) -> PortfolioSolution:
    import cvxpy as cp

    n = len(names)
    budgets = np.full(n, 1.0 / n)
    # 不加 sum=1 约束，KKT 才严格给出等风险贡献；求解后归一化
    w = cp.Variable(n, nonneg=True)
    objective = cp.Minimize(
        0.5 * cp.quad_form(w, cp.psd_wrap(covariance)) - cp.sum(cp.multiply(budgets, cp.log(w)))
    )
    problem = cp.Problem(objective)
    _solve(cp, problem)
    raw = np.asarray(w.value, dtype=float)
    raw = np.where(np.isfinite(raw) & (raw > WEIGHT_EPS), raw, 0.0)
    if raw.sum() <= 0:
        raw = np.full(n, 1.0 / n)
    target = raw / raw.sum()

    needs_projection = (
        float(target.max()) > cons.max_weight + 1e-9
        or cons.industry_max_weight is not None
        or cons.industry_max_deviation is not None
        or (cons.turnover_cap is not None and previous)
    )
    weights = target
    if needs_projection:
        projected = cp.Variable(n, nonneg=True)
        constraints = _apply_common_constraints(
            cp, projected, names, industries, benchmark or {}, previous, cons
        )
        issue = cp.Problem(cp.Minimize(cp.sum_squares(projected - target)), constraints)
        _solve(cp, issue)
        weights = np.asarray(projected.value, dtype=float)

    result = _finalize(names, weights)
    vector = np.array([result.get(symbol, 0.0) for symbol in names])
    contributions = vector * (covariance @ vector)
    total = float(contributions.sum())
    shares = contributions / total if total > 0 else np.zeros(n)
    return PortfolioSolution(
        method="risk_parity",
        weights=result,
        diagnostics={
            "risk_contributions": {
                symbol: round(float(share), 6) for symbol, share in zip(names, shares, strict=True)
            },
            "projected_to_constraints": needs_projection,
        },
    )
