"""RSI 因子：Wilder 口径 RSI(14)，输出 (RSI-50)/50。

公式：详细设计 §6.2
- Wilder 平滑：avg_gain = EMA(gain, 14), avg_loss = EMA(loss, 14)
- RS = avg_gain / avg_loss
- RSI = 100 - 100/(1+RS)
- 输出 = (RSI - 50) / 50，范围 [-1, 1]
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.indicators import wilder_rsi


@register_factor_decorator(
    name="rsi_14",
    display_name="14日相对强弱",
    description=(
        "定义：以Wilder RSI衡量近期上涨与下跌力量的相对强弱，并将中性水平50平移为0。"
        "计算：对收盘价差分的上涨额和下跌额分别做alpha=1/window、adjust=False的指数平滑，"
        "默认window=14且至少14个观测；RSI=100-100/(1+avg_gain/avg_loss)，"
        "平均亏损为0且平均上涨大于0时RSI记100，最终输出(RSI-50)/50。"
        "数据：FactorData.qfq_close前复权日线收盘价面板。"
        "判断意义：输出高于0表示RSI强于中性水平，接近1表示上涨动能占优，低于0表示下跌力量占优。"
    ),
    category="tech",
    params={"window": 14},
    preprocess=["zscore"],
)
def rsi_14(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """Wilder RSI(14) → (RSI-50)/50。"""
    window = params.get("window", 14)
    close = data.qfq_close
    if close.empty:
        return pd.DataFrame()

    rsi = close.apply(wilder_rsi, window=window)
    return (rsi - 50) / 50
