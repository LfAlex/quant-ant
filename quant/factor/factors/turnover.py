"""换手率因子：turnover_5d（5 日均换手率）。

公式：详细设计 §6.2
- 5 日均换手率 = mean(turnover_rate, 5)
- 自由流通口径 = 东财换手率
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="turnover_5d",
    display_name="5日平均换手率",
    description=(
        "定义：衡量最近5个交易日平均的股本换手活跃程度。"
        "计算：对换手率逐股做window日滚动算术平均，window默认5，需完整5日窗口，不做额外缩放。"
        "数据：FactorData.turnover_rate换手率面板，采用东财自由流通口径。"
        "判断意义：高值表示近期交易活跃、筹码交换充分，低值表示交易清淡，可识别流动性与交易拥挤度差异。"
    ),
    category="tech",
    params={"window": 5},
    preprocess=["winsorize", "zscore"],
)
def turnover_5d(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """5 日均换手率。"""
    window = params.get("window", 5)
    turnover = data.turnover_rate
    if turnover.empty:
        return pd.DataFrame()

    return turnover.rolling(window=window).mean()  # type: ignore[return-value]
