"""lhb_net 因子：龙虎榜净买额 / 流通市值。

公式：详细设计 §6.2
- 净买额 = buy_amount - sell_amount（或直接使用 net_amount）
- 除以流通市值标准化
- 无榜日为 NaN（非 0）
- 数据起始：2015（龙虎榜连续可查起点）
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="lhb_net",
    display_name="龙虎榜净买入强度",
    description=(
        "定义：以流通市值标准化龙虎榜净买额，刻画上榜交易日主动资金净买入的相对规模。"
        "计算：通常输出lhb_net/circ_mv，circ_mv为0时该格为NaN；若整个流通市值面板为空，"
        "则直接返回原始lhb_net而不做除法，未上榜位置保持NaN而非填0。"
        "数据：FactorData.lhb_net龙虎榜净买额与FactorData.circ_mv流通市值面板。"
        "判断意义：正值代表净买入、负值代表净卖出，标准化后更便于比较不同市值股票的上榜资金影响。"
    ),
    category="alt",
    params={},
    preprocess=["winsorize", "zscore"],
    metadata={
        "coverage_class": "event",
        "coverage_note": "宽度=当日上榜标的（实测 58~83 只/日），事件类窄为正确语义",
    },
)
def lhb_net(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """龙虎榜净买额 / 流通市值。"""
    lhb = data.lhb_net
    circ_mv = data.circ_mv

    if lhb.empty:
        return pd.DataFrame()

    if circ_mv.empty:
        return lhb.copy()  # type: ignore[return-value]

    result = lhb / circ_mv.replace(0, np.nan)
    return result  # type: ignore[return-value]
