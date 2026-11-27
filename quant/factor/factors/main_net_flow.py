"""main_net_flow_5d 因子：主力净流入 5 日累计 / 流通市值。

规格：详细设计 §6.2（F4 资金因子降权决策）
- 东财口径仅近 100 日可用
- 历史区间输出 NaN，不进历史回测
- 元数据标注数据窗口限制
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator

DATA_WINDOW_DAYS = 100


@register_factor_decorator(
    name="main_net_flow_5d",
    display_name="5日主力资金净流入",
    description=(
        "定义：衡量最近5日累计主力净流入相对流通市值的规模，并限制在供应商可用历史窗口内。"
        "计算：对主力净流入做5交易日滚动求和，再除以circ_mv，流通市值为0时输出NaN；"
        "以结果最大日期为基准，将早于其100个自然日 cutoff 的所有行置为NaN。"
        "数据：FactorData.main_net_flow与circ_mv，上游fund_flow.main_net_amount采用东财主力资金口径。"
        "判断意义：正值表示近5日主力资金累计净流入，标准化后的高值代表资金介入相对市值更强；早期历史不可用于回测。"
    ),
    category="capital",
    params={"window": 5},
    preprocess=[],
    metadata={
        "data_window": f"近 {DATA_WINDOW_DAYS} 日（东财口径）",
        "backtest_excluded": True,
        "coverage_class": "structural",
        "coverage_note": "厚度受 fund_flow 快照数（实测 1 个）约束，重算补不回来",
    },
)
def main_net_flow_5d(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """主力净流入 5 日 / 流通市值。

    历史区间输出 NaN；仅近 DATA_WINDOW_DAYS 日有值。
    """
    window = params.get("window", 5)
    flow = data.main_net_flow
    circ_mv = data.circ_mv

    if flow.empty or circ_mv.empty:
        return pd.DataFrame()

    cum_flow = flow.rolling(window=window).sum()  # type: ignore[union-attr]
    result = cum_flow / circ_mv.replace(0, np.nan)

    cutoff = result.index.max() - timedelta(days=DATA_WINDOW_DAYS)
    result.loc[result.index < cutoff] = np.nan

    return result  # type: ignore[return-value]
