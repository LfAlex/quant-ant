"""量比因子：volume_ratio_5 = V5 / mean(V20)。

公式：详细设计 §6.2
- V5 = 5 日成交量均值
- mean(V20) = 20 日成交量均值
- 输出 = V5 / mean(V20)
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="volume_ratio_5",
    display_name="5日成交量比",
    description=(
        "定义：比较短窗口成交量与较长窗口成交量，衡量近期成交是否放大。"
        "计算：分别计算成交量5日和20日滚动均值，输出V5/V20；两个窗口均包含当日，"
        "默认short_window=5、long_window=20，V20为0时输出NaN。"
        "数据：FactorData.volume日线成交量面板。"
        "判断意义：大于1表示近5日均量高于近20日均量，数值越高代表近期放量越明显，可辅助验证价格异动。"
    ),
    category="tech",
    params={"short_window": 5, "long_window": 20},
    preprocess=["winsorize", "zscore"],
)
def volume_ratio_5(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """量比 = V5 / mean(V20)。"""
    short_w = params.get("short_window", 5)
    long_w = params.get("long_window", 20)
    volume = data.volume
    if volume.empty:
        return pd.DataFrame()

    v_short = volume.rolling(window=short_w).mean()  # type: ignore[union-attr]
    v_long = volume.rolling(window=long_w).mean()  # type: ignore[union-attr]
    return v_short / v_long.replace(0, float("nan"))  # type: ignore[return-value]
