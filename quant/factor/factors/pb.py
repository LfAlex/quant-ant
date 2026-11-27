"""PB 因子：BP 口径 = 1/pb（账面市值比）。

公式：详细设计 §6.2 / 票 18（价值低估值配置的 PB 分位）
- PB 越低越便宜，BP 越高越便宜
- PB <= 0 或 NaN 时输出 NaN
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="pb",
    display_name="账面市值比",
    description=(
        "定义：以市净率倒数BP表示账面净资产相对市值的价值暴露。"
        "计算：逐格输出1/PB；PB为0先转为NaN，随后将所有PB小于等于0的值置为NaN，"
        "因此仅正PB产生有效值，且PB越低输出越高。"
        "数据：FactorData.pb市净率面板，上游来自daily_valuation估值表。"
        "判断意义：较高的正BP对应较低的PB估值，可用于比较价值便宜程度，同时排除非正PB造成的误导。"
    ),
    category="fund",
    params={},
    preprocess=["winsorize", "zscore", "neutralize_size"],
    metadata={
        "coverage_class": "width_cap",
        "coverage_note": "宽度受 daily_valuation 当日上限（实测 383 只）",
    },
)
def pb(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """BP = 1 / PB。"""
    book_to_price = data.pb
    if book_to_price.empty:
        return pd.DataFrame()

    bp = 1.0 / book_to_price.replace(0, np.nan)
    bp[book_to_price <= 0] = np.nan
    return bp  # type: ignore[return-value]
