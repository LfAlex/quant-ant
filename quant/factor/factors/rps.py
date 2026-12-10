"""RPS 因子：rps_120（120 日涨幅截面百分位）。

公式：详细设计 §6.2 / 需求 v1 §2.4
- RPS = rank(close.pct_change(window))，截面百分位 0~1
- 与 momentum_20 同族不同窗口：一个看绝对涨幅，一个看截面相对强弱
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="rps_120",
    display_name="120日相对强度",
    description=(
        "定义：衡量个股120日涨幅在当日全样本中的相对位置，输出截面百分位而非绝对收益率。"
        "计算：先以fill_method=None计算120交易日收盘价涨跌幅，再按交易日做rank(axis=1, pct=True)；"
        "window默认120，结果位于0到1之间，停牌价格不参与填充。"
        "数据：FactorData.qfq_close前复权日线收盘价面板。"
        "判断意义：越接近1代表中期涨幅越领先于其他股票，适合筛选市场相对强势标的。"
    ),
    category="tech",
    params={"window": 120},
    preprocess=["zscore"],
    metadata={
        "definition": "N 日涨幅截面百分位",
        "family": "momentum",
        "history_days": 200,
    },
)
def rps_120(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """RPS = 窗口涨幅的截面 rank(pct=True)。"""
    window = int(params.get("window", 120))
    close = data.qfq_close
    if close is None or close.empty:
        return pd.DataFrame()
    ret = close.pct_change(window, fill_method=None)
    return ret.rank(axis=1, pct=True)  # type: ignore[return-value]


@register_factor_decorator(
    name="rps_20",
    display_name="20日相对强度",
    description=(
        "定义：个股20日涨幅在当日样本中的相对位置，输出0—1的截面百分位。"
        "计算：先以fill_method=None计算20交易日收盘价涨跌幅，再按交易日rank(axis=1, pct=True)；"
        "与rps_120同族不同窗口，输出为小数（手册RPS 80对应0.80）。"
        "数据：FactorData.qfq_close前复权日线收盘价面板。"
        "判断意义：越接近1代表短期涨幅越领先，用于趋势回踩类战法的相对强度过滤。"
    ),
    category="tech",
    params={"window": 20},
    preprocess=["zscore"],
    metadata={
        "definition": "20 日涨幅截面百分位",
        "family": "momentum",
        "history_days": 60,
    },
)
def rps_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """RPS20 = 20 日涨幅的截面 rank(pct=True)。"""
    window = int(params.get("window", 20))
    close = data.qfq_close
    if close is None or close.empty:
        return pd.DataFrame()
    ret = close.pct_change(window, fill_method=None)
    return ret.rank(axis=1, pct=True)  # type: ignore[return-value]
