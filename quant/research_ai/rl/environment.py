"""Offline position evaluations through the ordinary strategy matching engine."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date

import numpy as np
import pandas as pd

from quant.backtest.strategy_runner import StrategyRunSettings, run_strategy_backtest
from quant.research_ai.rl.position import reward
from quant.strategy.config import StrategyConfig
from quant.strategy.engine import ConfigurableStrategy, Signal


def _day(value: date | pd.Timestamp | str) -> date:
    return date.fromisoformat(str(pd.Timestamp(value))[:10])


class PositionStrategy(ConfigurableStrategy):
    exposure: dict[date, float]

    def generate_signals(
        self,
        trade_date: date | pd.Timestamp | str,
        previous_weights: Mapping[str, float] | None = None,
    ) -> list[Signal]:
        ratio = self.exposure[_day(trade_date)]
        signals = super().generate_signals(trade_date, previous_weights)
        return [replace(item, weight=item.weight * ratio) for item in signals]


@dataclass
class MatchingEnvironment:
    config: StrategyConfig
    panels: dict[str, pd.DataFrame]
    meta: pd.DataFrame
    bars: pd.DataFrame
    benchmark: pd.Series

    def __call__(self, positions: pd.Series) -> float:
        if not isinstance(positions.index, pd.DatetimeIndex) or len(positions) < 2:
            raise ValueError("需要按交易日索引的仓位")
        days = [_day(item) for item in positions.index]
        values = positions.to_numpy(dtype=float)
        if (
            days != sorted(set(days))
            or not np.isfinite(values).all()
            or (values < 0).any()
            or (values > 1).any()
            or np.abs(np.diff(values, prepend=0)).max() > 0.10000001
        ):
            raise ValueError("仓位超限或时间顺序无效")
        settings = StrategyRunSettings.from_config(self.config, start=days[0], end=days[-1])
        if settings.deal == "current_bar":
            raise ValueError("影子训练需要次日成交")
        strategy = PositionStrategy(self.config, self.panels, self.meta)
        if [d for d in strategy.trade_dates if days[0] <= d <= days[-1]] != days:
            raise ValueError("仓位日期和信号交易日不一致")
        strategy.exposure = dict(zip(days, values.tolist(), strict=True))
        result = run_strategy_backtest(
            strategy, self.bars, self.benchmark, settings, rebalance="daily"
        )
        if result.degraded or result.data_missing_flags or result.n_signal_days != len(days):
            raise ValueError("回测降级或交易日缺失")
        metrics = result.metrics_dict()
        return reward(
            metrics["total_return"],
            metrics["turnover"],
            metrics["max_drawdown"],
            float((1 + result.benchmark_returns).prod() - 1),
        )
