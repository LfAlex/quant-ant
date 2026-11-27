"""profit_yoy 因子：净利润同比增速（PIT 口径）。

公式：详细设计 §6.2
- 直接使用 PIT 视角下的最新 yoy_profit
- FactorData.profit_yoy 已由引擎按 PIT 规则组装
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="profit_yoy",
    display_name="净利润同比增长率",
    description=(
        "定义：以PIT口径呈现最近已披露净利润相对上年同期的增长速度。"
        "计算：函数直接复制最新可用的净利润同比增速面板，不在本地重算同比、不做平滑或填充。"
        "数据：FactorData.profit_yoy，由上游财报yoy_profit字段按披露可见时点进行PIT组装。"
        "判断意义：正值表示净利润同比增长，较高值代表增长更快，负值则提示盈利收缩，可衡量基本面成长方向。"
    ),
    category="fund",
    params={},
    preprocess=["winsorize", "zscore"],
)
def profit_yoy(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """净利润同比（PIT）。"""
    yoy = data.profit_yoy
    if yoy.empty:
        return pd.DataFrame()
    return yoy.copy()  # type: ignore[return-value]
