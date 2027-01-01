"""波动与通道类因子（手册 §4、§6）：ATR%、布林带宽、唐奇安通道突破/跌破。"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


def smma(values: pd.Series, window: int) -> pd.Series:
    """Wilder 平滑：α=1/n，初值取前 n 个有效观测的简单均值。

    与 EMA(2/(n+1)) 不同；ATR/RSI 必须用本口径才能对齐行情软件。
    """
    series = values.astype(float)
    valid = series.dropna()
    if len(valid) < window:
        return pd.Series(np.nan, index=series.index)
    seed_index = valid.index[window - 1]
    seeded = series.copy()
    seeded.loc[:seed_index] = np.nan
    seeded.loc[seed_index] = valid.iloc[:window].mean()
    return cast(pd.Series, seeded.ewm(alpha=1 / window, adjust=False, ignore_na=True).mean())


def atr_panel(
    high: pd.DataFrame, low: pd.DataFrame, close: pd.DataFrame, window: int = 14
) -> pd.DataFrame:
    """逐股票 Wilder ATR 面板；缺口/箱体等结构判定共用。"""
    if high.empty or low.empty or close.empty:
        return pd.DataFrame()
    prev_close = close.shift(1)
    tr = pd.DataFrame(
        np.max(
            np.stack(
                [
                    (high - low).abs().to_numpy(),
                    (high - prev_close).abs().to_numpy(),
                    (low - prev_close).abs().to_numpy(),
                ]
            ),
            axis=0,
        ),
        index=close.index,
        columns=close.columns,
    )
    return cast(pd.DataFrame, tr.apply(lambda col: smma(col, window), axis=0))


@register_factor_decorator(
    name="atr_pct_14",
    display_name="14日ATR占价比",
    description=(
        "定义：Wilder ATR(14) 占收盘价的百分比，跨标的可比的波动率。"
        "计算：TR=max(H-L,|H-PC|,|L-PC|)，ATR 用 α=1/14 的SMMA（初值取前14个有效TR的简单均值），"
        "输出ATR/收盘价×100；数据不足14个TR输出NaN。"
        "数据：FactorData.hfq_high/hfq_low/hfq_close后复权日线面板。"
        "判断意义：用于止损距离、仓位换算与突破有效性过滤（突破需>0.5ATR）。"
    ),
    category="tech",
    params={"window": 14},
    preprocess=[],
    metadata={"definition": "ATRP14", "family": "volatility", "history_days": 40},
)
def atr_pct_14(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 14))
    high, low, close = data.hfq_high, data.hfq_low, data.hfq_close
    atr = atr_panel(high, low, close, window)
    if atr.empty:
        return pd.DataFrame()
    return atr / close.replace(0, float("nan")) * 100  # type: ignore[return-value]


@register_factor_decorator(
    name="boll_bw_20",
    display_name="布林带宽度(20)",
    description=(
        "定义：20日布林带宽度，衡量波动压缩程度。"
        "计算：MID=MA20，σ=20日总体标准差(ddof=0)，UP=MID+2σ、DN=MID-2σ，"
        "输出(UP-DN)/MID；窗口不足或MID为0输出NaN。"
        "数据：FactorData.hfq_close后复权日线收盘价面板。"
        "判断意义：数值越低越压缩，<0.10可作极度压缩候选，突破前一日带宽须仍处于压缩状态。"
    ),
    category="tech",
    params={"window": 20},
    preprocess=[],
    metadata={"definition": "BOLL带宽", "family": "volatility", "history_days": 40},
)
def boll_bw_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 20))
    close = data.hfq_close
    if close.empty:
        return pd.DataFrame()
    mid = close.rolling(window, min_periods=window).mean()
    std = close.rolling(window, min_periods=window).std(ddof=0)
    return 4 * std / mid.replace(0, float("nan"))  # type: ignore[return-value]


@register_factor_decorator(
    name="donchian_breakout_20",
    display_name="20日通道突破",
    description=(
        "定义：收盘价是否突破此前20个交易日的最高价（唐奇安上轨，不含当日）。"
        "计算：HH=max(H_{t-20..t-1})，C>HH 输出1，否则0；通道不足20日输出NaN。"
        "数据：FactorData.hfq_high/hfq_close后复权日线面板。"
        "判断意义：收盘确认的通道突破信号，用于海龟类趋势策略；盘中突破须另定口径。"
    ),
    category="tech",
    params={"window": 20},
    preprocess=[],
    metadata={"definition": "C>HH_prev20", "family": "breakout", "history_days": 40},
)
def donchian_breakout_20(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 20))
    high, close = data.hfq_high, data.hfq_close
    if high.empty or close.empty:
        return pd.DataFrame()
    channel = high.shift(1).rolling(window, min_periods=window).max()
    valid = close.notna() & channel.notna()
    return (close > channel).astype(float).where(valid)  # type: ignore[return-value]


@register_factor_decorator(
    name="donchian_breakdown_10",
    display_name="10日通道跌破",
    description=(
        "定义：收盘价是否跌破此前10个交易日的最低价（唐奇安下轨，不含当日）。"
        "计算：LL=min(L_{t-10..t-1})，C<LL 输出1，否则0；通道不足10日输出NaN。"
        "数据：FactorData.hfq_low/hfq_close后复权日线面板。"
        "判断意义：收盘确认的通道跌破信号，用于海龟类趋势策略的离场判断。"
    ),
    category="tech",
    params={"window": 10},
    preprocess=[],
    metadata={"definition": "C<LL_prev10", "family": "breakout", "history_days": 30},
)
def donchian_breakdown_10(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 10))
    low, close = data.hfq_low, data.hfq_close
    if low.empty or close.empty:
        return pd.DataFrame()
    channel = low.shift(1).rolling(window, min_periods=window).min()
    valid = close.notna() & channel.notna()
    return (close < channel).astype(float).where(valid)  # type: ignore[return-value]
