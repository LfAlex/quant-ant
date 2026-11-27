"""动量因子：momentum_20（20 日收益率）。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="momentum_20",
    display_name="20日动量",
    description=(
        "定义：衡量个股过去20个交易日的前复权收盘价累计涨跌幅，输出收益率而非截面排名。"
        "计算：对收盘价逐股计算pct_change(window, fill_method=None)，window默认20，"
        "即close_t/close_{t-20}-1，不用停牌前价格填充当日。"
        "数据：FactorData.qfq_close前复权日线收盘价面板。"
        "判断意义：高值或正值代表中期价格趋势较强，负值代表走弱，可用于横截面动量比较。"
    ),
    category="tech",
    params={"window": 20},
    preprocess=["winsorize", "zscore", "neutralize_industry"],
)
def momentum_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """20 日动量 = close.pct_change(window)。

    显式关闭 pad：默认 `fill_method="pad"` 会拿停牌前的价格冒充今日，让停牌日也出值。
    输出：date × symbol 截面 DataFrame。
    """
    window = params.get("window", 20)
    close = data.qfq_close
    if close.empty:
        return pd.DataFrame()
    return close.pct_change(window, fill_method=None)  # type: ignore[return-value]
