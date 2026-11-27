"""均线交叉因子：ma_cross（短期均线上穿长期均线）。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="ma_cross",
    display_name="均线交叉",
    description=(
        "定义：刻画短期均线相对长期均线的位置与偏离幅度，并非只在交叉当日取值的离散事件。"
        "计算：分别对收盘价做5日和20日滚动均值，输出(MA5-MA20)/MA20；"
        "窗口默认short_window=5、long_window=20，需完整窗口才有值。"
        "数据：FactorData.qfq_close前复权日线收盘价面板。"
        "判断意义：正值表示短期均线位于长期均线上方，数值越大代表短期趋势相对越强，负值则相反。"
    ),
    category="tech",
    params={"short_window": 5, "long_window": 20},
    preprocess=["zscore"],
)
def ma_cross(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """MA5/MA20 - 1。

    正值表示短均线在长均线上方（多头排列）。
    """
    short_w = params.get("short_window", 5)
    long_w = params.get("long_window", 20)
    close = data.qfq_close
    if close.empty:
        return pd.DataFrame()

    ma_short = close.rolling(window=short_w).mean()  # type: ignore[union-attr]
    ma_long = close.rolling(window=long_w).mean()  # type: ignore[union-attr]
    return (ma_short - ma_long) / ma_long  # type: ignore[return-value]
