"""Full-replacement stress estimate for backtest submission."""

from typing import Any

from quant.backtest.market_rules import RuleBook
from quant.backtest.strategy_runner import StrategyRunSettings


def cost_budget(
    settings: StrategyRunSettings,
    rules: RuleBook,
    top_n: int,
    rebalance: str,
    limit: float,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    periods = {"daily": 252, "weekly": 52, "monthly": 12}
    if rebalance not in periods or top_n <= 0 or limit <= 0:
        raise ValueError("无效的成本预算参数")
    rule = rules.resolve("sh_main", settings.start)
    commission = max(
        float(rule.commission_rate) * settings.fee,
        float(rule.min_commission) * top_n / settings.initial_cash,
    )
    one_way = commission + settings.slippage + float(rule.stamp_tax_rate) / 2
    turnover = 2 * periods[rebalance]
    estimate = turnover * one_way
    if strict and estimate > limit:
        raise ValueError(f"全换仓年化成本预估 {estimate:.2%} 超出预算 {limit:.2%}")
    return {
        "estimate": estimate,
        "limit": limit,
        "exceeded": estimate > limit,
        "turnover": turnover,
        "one_way": one_way,
        "top_n": top_n,
    }
