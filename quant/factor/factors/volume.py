"""量能类因子（手册 §7）：前5日量能放大倍数、VWAP 偏离。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="kv_prev5",
    display_name="量能放大倍数(前5日)",
    description=(
        "定义：手册 k_v，当日成交量相对此前5个交易日平均成交量的倍数。"
        "计算：V_t / mean(V_{t-5..t-1})，窗口不含当日；前5日不足或均量为0输出NaN。"
        "数据：FactorData.volume日线成交量面板（单位手，比值不受单位影响）。"
        "判断意义：>1.5有效放量、<0.7缩量回踩；含当日的均量口径会让同一根K线出现不同数值。"
    ),
    category="tech",
    params={"window": 5},
    preprocess=[],
    metadata={"definition": "k_v", "family": "volume", "history_days": 20},
)
def kv_prev5(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 5))
    volume = data.volume
    if volume.empty:
        return pd.DataFrame()
    base = volume.shift(1).rolling(window, min_periods=window).mean()
    return volume / base.replace(0, float("nan"))  # type: ignore[return-value]


@register_factor_decorator(
    name="vwap_dev_pct",
    display_name="VWAP偏离率",
    description=(
        "定义：未复权收盘价相对当日成交额加权均价(VWAP)的偏离百分比。"
        "计算：VWAP=amount/(volume×100)，volume单位为手需×100换股；"
        "输出(C/VWAP-1)×100，volume或amount缺失/为0时输出NaN。"
        "数据：FactorData.raw_close/amount/volume未复权日线面板。"
        "判断意义：正值代表收盘高于当日平均成本，负值代表低于平均成本，用于判断多空成本位置。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={"definition": "C/VWAP-1", "family": "volume", "history_days": 5},
)
def vwap_dev_pct(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    raw_close, amount, volume = data.raw_close, data.amount, data.volume
    if raw_close.empty or amount.empty or volume.empty:
        return pd.DataFrame()
    shares = volume * 100
    vwap = amount / shares.replace(0, float("nan"))
    return (raw_close / vwap.replace(0, float("nan")) - 1) * 100  # type: ignore[return-value]
