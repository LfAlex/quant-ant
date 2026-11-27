"""margin_change_5d 因子：两融余额 5 日变化率。

公式：详细设计 §6.2
- margin_bal.pct_change(5)
- 数据起始：2010-03（两融业务启动）
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="margin_change_5d",
    display_name="5日两融余额变化率",
    description=(
        "定义：衡量两融明细所记录融资余额在5个交易日内的相对增减。"
        "计算：对margin_bal逐股计算pct_change(window, fill_method=None)，window默认5，"
        "即当日融资余额除以5个交易日前融资余额再减1，缺失值不做前向填充。"
        "数据：FactorData.margin_bal，上游为margin_trading_detail表的margin_bal融资余额字段。"
        "判断意义：正值表示杠杆资金余额扩张，负值表示收缩，可观察融资资金风险偏好的边际变化。"
    ),
    category="capital",
    params={"window": 5},
    preprocess=["zscore"],
    metadata={
        "coverage_class": "structural",
        "coverage_note": "上游 margin_trading_detail 仅留 20 个交易日",
    },
)
def margin_change_5d(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """两融余额 5 日变化率。"""
    window = params.get("window", 5)
    margin_bal = data.margin_bal
    if margin_bal.empty:
        return pd.DataFrame()
    return margin_bal.pct_change(window, fill_method=None)  # type: ignore[return-value]
