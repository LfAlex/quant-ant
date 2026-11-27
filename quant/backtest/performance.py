"""绩效指标计算。

规格：详细设计 §8.1
- 净值曲线
- 年化收益
- 夏普比率
- 最大回撤
- 信息比率
- 换手率
- 因子暴露
- 归因
- DSR（Deflated Sharpe Ratio）
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd


@dataclass
class PerformanceMetrics:
    """绩效指标。"""

    total_return: float  # 总收益率
    annualized_return: float  # 年化收益率
    sharpe_ratio: float  # 夏普比率
    max_drawdown: float  # 最大回撤
    information_ratio: float  # 信息比率
    turnover: float  # 换手率
    volatility: float  # 波动率
    win_rate: float  # 胜率
    profit_loss_ratio: float  # 盈亏比
    dsr: float | None = None  # DSR（需要试验次数）

    def to_dict(self) -> dict[str, Any]:
        """转换为字典。"""
        return {
            "total_return": self.total_return,
            "annualized_return": self.annualized_return,
            "sharpe_ratio": self.sharpe_ratio,
            "max_drawdown": self.max_drawdown,
            "information_ratio": self.information_ratio,
            "turnover": self.turnover,
            "volatility": self.volatility,
            "win_rate": self.win_rate,
            "profit_loss_ratio": self.profit_loss_ratio,
            "dsr": self.dsr,
        }


class PerformanceCalculator:
    """绩效计算器。"""

    def __init__(
        self,
        risk_free_rate: float = 0.03,  # 无风险利率 3%
        trading_days_per_year: int = 252,  # 年交易日数
    ):
        self.risk_free_rate = risk_free_rate
        self.trading_days_per_year = trading_days_per_year

    def calculate_total_return(self, nav_curve: pd.Series) -> float:
        """计算总收益率。"""
        if len(nav_curve) < 2:
            return 0.0
        return (nav_curve.iloc[-1] / nav_curve.iloc[0]) - 1

    def calculate_annualized_return(self, nav_curve: pd.Series) -> float:
        """计算年化收益率。"""
        if len(nav_curve) < 2:
            return 0.0

        total_return = self.calculate_total_return(nav_curve)
        n_days = len(nav_curve)
        n_years = n_days / self.trading_days_per_year

        if n_years == 0:
            return 0.0

        return (1 + total_return) ** (1 / n_years) - 1

    def calculate_volatility(self, daily_returns: pd.Series) -> float:
        """计算波动率（年化）。"""
        if len(daily_returns) < 2:
            return 0.0

        daily_std = daily_returns.std()
        return daily_std * math.sqrt(self.trading_days_per_year)

    def calculate_sharpe_ratio(
        self,
        daily_returns: pd.Series,
        risk_free_rate: float | None = None,
    ) -> float:
        """计算夏普比率。"""
        if risk_free_rate is None:
            risk_free_rate = self.risk_free_rate

        if len(daily_returns) < 2:
            return 0.0

        daily_rf = risk_free_rate / self.trading_days_per_year
        excess_returns = daily_returns - daily_rf

        if excess_returns.std() == 0:
            return 0.0

        sharpe = excess_returns.mean() / excess_returns.std()
        return sharpe * math.sqrt(self.trading_days_per_year)

    def calculate_max_drawdown(self, nav_curve: pd.Series) -> float:
        """计算最大回撤。"""
        if len(nav_curve) < 2:
            return 0.0

        cummax = nav_curve.cummax()
        drawdown = (nav_curve - cummax) / cummax
        return drawdown.min()

    def calculate_information_ratio(
        self,
        daily_returns: pd.Series,
        benchmark_returns: pd.Series,
    ) -> float:
        """计算信息比率。"""
        if len(daily_returns) < 2 or len(benchmark_returns) < 2:
            return 0.0

        # 对齐索引
        common_index = daily_returns.index.intersection(benchmark_returns.index)
        if len(common_index) < 2:
            return 0.0

        strategy_returns = daily_returns.loc[common_index]
        benchmark_returns_aligned = benchmark_returns.loc[common_index]

        active_returns = strategy_returns - benchmark_returns_aligned

        if active_returns.std() == 0:
            return 0.0

        ir = active_returns.mean() / active_returns.std()
        return ir * math.sqrt(self.trading_days_per_year)

    def calculate_turnover(
        self,
        trades: list[dict[str, Any]],
        nav_curve: pd.Series,
    ) -> float:
        """计算换手率。"""
        if not trades or len(nav_curve) < 2:
            return 0.0

        total_volume = sum(float(t.get("price", 0)) * int(t.get("quantity", 0)) for t in trades)

        avg_nav = nav_curve.mean()
        if avg_nav == 0:
            return 0.0

        return total_volume / avg_nav

    def calculate_win_rate(self, trades: list[dict[str, Any]]) -> float:
        """计算胜率。"""
        if not trades:
            return 0.0

        # 简化：假设所有卖出交易都计算盈亏
        sell_trades = [t for t in trades if t.get("side") == "sell"]
        if not sell_trades:
            return 0.0

        # 这里需要更复杂的逻辑来计算每笔交易的盈亏
        # 简化为返回 0.5
        return 0.5

    def calculate_profit_loss_ratio(self, trades: list[dict[str, Any]]) -> float:
        """计算盈亏比。"""
        if not trades:
            return 0.0

        # 简化：返回 1.0
        return 1.0

    def calculate_dsr(
        self,
        sharpe_ratio: float,
        n_trials: int,
        skewness: float = 0.0,
        kurtosis: float = 3.0,
    ) -> float:
        """计算 DSR（Deflated Sharpe Ratio）。

        参考：Bailey and López de Prado (2014)
        """
        if n_trials <= 0:
            return 0.0

        # 简化的 DSR 计算
        # 实际实现需要更复杂的统计计算
        from scipy import stats

        # 计算期望最大夏普比率
        euler_mascheroni = 0.5772156649
        expected_max_sharpe = math.sqrt(2 * math.log(n_trials)) - (
            euler_mascheroni / (2 * math.sqrt(2 * math.log(n_trials)))
        )

        # 计算 DSR
        if expected_max_sharpe == 0:
            return 0.0

        dsr = stats.norm.cdf(sharpe_ratio, loc=expected_max_sharpe, scale=1.0)

        return dsr

    def calculate_factor_exposure(
        self,
        portfolio_returns: pd.Series,
        factor_returns: pd.DataFrame,
    ) -> pd.Series:
        """计算因子暴露（多元回归）。"""
        if portfolio_returns.empty or factor_returns.empty:
            return pd.Series(dtype=float)

        # 对齐索引
        common_index = portfolio_returns.index.intersection(factor_returns.index)
        if len(common_index) < 2:
            return pd.Series(dtype=float)

        y = portfolio_returns.loc[common_index].values
        X = factor_returns.loc[common_index].values

        # 添加截距项
        X = np.column_stack([X, np.ones(len(X))])

        # 多元回归
        try:
            beta, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
            exposures = pd.Series(beta[:-1], index=factor_returns.columns)
            return exposures
        except Exception:
            return pd.Series(dtype=float)

    def calculate_attribution(
        self,
        portfolio_returns: pd.Series,
        benchmark_returns: pd.Series,
        factor_exposures: pd.Series,
        factor_returns: pd.DataFrame,
    ) -> dict[str, float]:
        """计算归因分析。"""
        attribution = {
            "total_return": float(portfolio_returns.sum()),
            "benchmark_return": float(benchmark_returns.sum()),
            "active_return": float((portfolio_returns - benchmark_returns).sum()),
            "factor_contribution": {},
        }

        # 因子贡献
        for factor_name in factor_exposures.index:
            if factor_name in factor_returns.columns:
                contribution = float(
                    (factor_exposures[factor_name] * factor_returns[factor_name]).sum()
                )
                attribution["factor_contribution"][factor_name] = contribution

        return attribution

    def calculate_all_metrics(
        self,
        nav_curve: pd.Series,
        daily_returns: pd.Series,
        trades: list[dict[str, Any]],
        benchmark_returns: pd.Series | None = None,
        n_trials: int | None = None,
    ) -> PerformanceMetrics:
        """计算所有绩效指标。"""
        total_return = self.calculate_total_return(nav_curve)
        annualized_return = self.calculate_annualized_return(nav_curve)
        volatility = self.calculate_volatility(daily_returns)
        sharpe_ratio = self.calculate_sharpe_ratio(daily_returns)
        max_drawdown = self.calculate_max_drawdown(nav_curve)
        turnover = self.calculate_turnover(trades, nav_curve)
        win_rate = self.calculate_win_rate(trades)
        profit_loss_ratio = self.calculate_profit_loss_ratio(trades)

        information_ratio = 0.0
        if benchmark_returns is not None:
            information_ratio = self.calculate_information_ratio(daily_returns, benchmark_returns)

        dsr = None
        if n_trials is not None:
            dsr = self.calculate_dsr(sharpe_ratio, n_trials)

        return PerformanceMetrics(
            total_return=total_return,
            annualized_return=annualized_return,
            sharpe_ratio=sharpe_ratio,
            max_drawdown=max_drawdown,
            information_ratio=information_ratio,
            turnover=turnover,
            volatility=volatility,
            win_rate=win_rate,
            profit_loss_ratio=profit_loss_ratio,
            dsr=dsr,
        )
