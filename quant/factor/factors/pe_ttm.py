"""PE_TTM 因子：EP 口径 = -1/pe_ttm。

公式：详细设计 §6.2
- EP (Earnings-to-Price) = -1 / PE_TTM
- 负号：PE 越低越便宜，EP 越高越便宜
- PE <= 0 或 NaN 时输出 NaN
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="pe_ttm",
    display_name="市盈率倒数（负向）",
    description=(
        "定义：当前实现使用带负号的滚动市盈率倒数-1/PE_TTM，不是通常为正数的盈利收益率1/PE。"
        "计算：仅保留PE_TTM大于0的记录，逐格计算-1/PE_TTM；PE为0、负数或NaN均输出NaN，"
        "所以有效值均为负数，PE越低结果越接近0、在排序中越高。"
        "数据：FactorData.pe_ttm滚动市盈率面板，上游来自daily_valuation估值表。"
        "判断意义：在既定负向编码下，较大的值对应较低的正PE估值，可用于价值比较；解释时必须保留负号语义。"
    ),
    category="fund",
    params={},
    preprocess=["winsorize", "zscore", "neutralize_size"],
    metadata={
        "coverage_class": "width_cap",
        "coverage_note": "宽度受 daily_valuation 当日上限（实测 383 只）",
    },
)
def pe_ttm(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """EP = -1 / PE_TTM。"""
    pe = data.pe_ttm
    if pe.empty:
        return pd.DataFrame()

    ep = -1.0 / pe.replace(0, np.nan)
    ep[pe <= 0] = np.nan
    return ep  # type: ignore[return-value]
