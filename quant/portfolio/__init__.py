"""组合优化（票 40）。

A/B 对比见 `quant.portfolio.ab`，避免 engine 与 backtest 的循环导入。
"""

from quant.portfolio.optimizer import (
    METHODS,
    OptimizerError,
    PortfolioConstraints,
    PortfolioSolution,
    cvxpy_available,
    solve_portfolio,
)

__all__ = [
    "METHODS",
    "OptimizerError",
    "PortfolioConstraints",
    "PortfolioSolution",
    "cvxpy_available",
    "solve_portfolio",
]
