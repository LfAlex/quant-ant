"""limit_up_status 因子：涨停状态机特征。

公式：详细设计 §6.2
- 首板/连板高度/炸板状态编码
- 正值：连板数（1=首板，2=二板，...）
- 负值：炸板（-1=首板炸板，-2=二板炸板，...）
- 0 或 NaN：未涨停
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="limit_up_status",
    display_name="涨停与炸板状态",
    description=(
        "定义：用正负整数编码个股在涨停池或炸板池中的连板高度，同时保留封板失败方向。"
        "计算：pool_type为zt时输出正的consec_boards，1为首板、2为二板；pool_type为zb时输出其相反数，"
        "即-1为首板炸板、-2为二板炸板；consec_boards缺失默认1，其余位置保持NaN。"
        "数据：FactorData.limit_pool长表中的trade_date、symbol、pool_type和consec_boards字段。"
        "判断意义：正绝对值越大表示连板高度越高，负值标识炸板及此前高度，可区分强势延续与封板失败风险。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={
        "coverage_class": "structural",
        "coverage_note": "上游 limit_pool 仅留 15 个交易日；宽度=涨停家数",
    },
)
def limit_up_status(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """涨停状态机特征。

    data.limit_pool: DataFrame with columns [trade_date, symbol, pool_type, consec_boards, ...]
    输出: date × symbol 截面，值为连板数（正=涨停，负=炸板）
    """
    limit_pool = data.limit_pool
    if limit_pool.empty:
        return pd.DataFrame()

    pool = limit_pool.copy()
    pool["trade_date"] = pd.to_datetime(pool["trade_date"]).dt.normalize()
    all_dates = sorted(pool["trade_date"].unique())
    all_symbols = sorted(pool["symbol"].unique())

    result = pd.DataFrame(
        np.nan,
        index=pd.DatetimeIndex(all_dates),
        columns=pd.Index(all_symbols),
    )

    for _, row in pool.iterrows():
        dt = row["trade_date"]
        sym = row["symbol"]
        pool_type = row.get("pool_type", "")
        consec = row.get("consec_boards", 1)

        if bool(pd.isna(dt)) or bool(pd.isna(sym)) or consec is None:
            continue

        if pool_type == "zt":
            result.loc[dt, sym] = float(consec)
        elif pool_type == "zb":
            result.loc[dt, sym] = -float(consec)

    return result  # type: ignore[return-value]
