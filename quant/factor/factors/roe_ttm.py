"""ROE_TTM 因子：最新可用 TTM ROE（PIT 口径）。

公式：详细设计 §6.2
- 直接使用 PIT 视角下的最新 ROE_TTM
- FactorData.roe 已由引擎按 PIT 规则组装
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="roe_ttm",
    display_name="滚动净资产收益率",
    description=(
        "定义：以PIT口径呈现各交易日最新可用的滚动净资产收益率，衡量股东资本回报能力。"
        "计算：本函数不再做季度差分、滚动求和或前向填充，直接复制输入的最新ROE_TTM面板。"
        "数据：FactorData.roe，由上游依据财报可见时点按PIT规则组装，避免使用尚未披露的财务数据。"
        "判断意义：较高且为正的ROE通常代表更强的净资产盈利能力，可用于公司质量与持续经营能力比较。"
    ),
    category="fund",
    params={},
    preprocess=["winsorize", "zscore", "neutralize_size"],
)
def roe_ttm(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """ROE_TTM（PIT）。"""
    roe = data.roe
    if roe.empty:
        return pd.DataFrame()
    return roe.copy()  # type: ignore[return-value]
