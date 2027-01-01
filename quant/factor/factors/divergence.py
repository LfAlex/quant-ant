"""背离因子（手册 §3）：MACD 同号柱面积背离、价跌量缩。

走势段用 DIF 零轴穿越划分：负 DIF 段对应下跌段、正 DIF 段对应上涨段。
面积只累计同号柱，避免正负抵消；信号记在零轴穿越的确认日，不回填极值日。
"""

from __future__ import annotations

from typing import Any, cast

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator
from quant.factor.indicators import seeded_ema


def macd_panels(close: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """日线 MACD：DIF/DEA 使用 SMA 初值，HIST=2×(DIF-DEA)。"""
    ema12 = close.apply(lambda col: seeded_ema(col, 12))
    ema26 = close.apply(lambda col: seeded_ema(col, 26))
    dif = ema12 - ema26
    dea = dif.apply(lambda col: seeded_ema(col, 9))
    return dif, 2 * (dif - dea)


def _segment_divergence(
    dif: pd.DataFrame,
    hist: pd.DataFrame,
    price: pd.DataFrame,
    *,
    bottom: bool,
    area_ratio: float,
) -> pd.DataFrame:
    """按零轴分段比较最近两段的方向、极值与同号柱面积。"""
    flags = pd.DataFrame(np.nan, index=dif.index, columns=dif.columns)
    dif_values = dif.to_numpy(dtype=float)
    hist_values = hist.to_numpy(dtype=float)
    price_values = price.to_numpy(dtype=float)
    for col in range(dif.shape[1]):
        previous: dict[str, float] | None = None
        current: dict[str, float] | None = None
        for row in range(dif.shape[0]):
            level = dif_values[row, col]
            bar = hist_values[row, col]
            value = price_values[row, col]
            if np.isnan(level) or np.isnan(bar) or np.isnan(value):
                current = None
                continue
            active = level < 0 if bottom else level > 0
            if active:
                area = max(-bar, 0.0) if bottom else max(bar, 0.0)
                if current is None:
                    current = {"price": value, "dif": level, "area": area}
                else:
                    current["price"] = (
                        min(current["price"], value) if bottom else max(current["price"], value)
                    )
                    current["dif"] = (
                        min(current["dif"], level) if bottom else max(current["dif"], level)
                    )
                    current["area"] += area
                flags.iat[row, col] = 0.0
                continue

            flags.iat[row, col] = 0.0
            if current is None:
                continue
            if previous is not None:
                lower_price = (
                    current["price"] < previous["price"]
                    if bottom
                    else current["price"] > previous["price"]
                )
                stronger_dif = (
                    current["dif"] > previous["dif"] if bottom else current["dif"] < previous["dif"]
                )
                weaker_area = (
                    previous["area"] > 0 and current["area"] < area_ratio * previous["area"]
                )
                if lower_price and stronger_dif and weaker_area:
                    flags.iat[row, col] = 1.0
            previous = current
            current = None
    return flags


@register_factor_decorator(
    name="macd_bottom_divergence",
    display_name="MACD底背离确认",
    description=(
        "定义：最近两个负DIF下跌段出现价格新低、DIF抬高且绿柱面积缩小。"
        "计算：以DIF零轴穿越划分下跌段，分别累计max(-HIST,0)面积；"
        "当前段价格低点更低、DIF低点更高、面积<前段0.7倍时，在零轴收复日输出1，否则0。"
        "数据：FactorData.hfq_close/hfq_low后复权日线面板，MACD使用12/26/9且SMA初值。"
        "判断意义：1代表下跌动能衰竭的底背离确认日，用于反转类战法，不把极值日当信号日。"
        "口径：与缠论背驰不同，不做K线包含合并，仅按MACD零轴划分走势段。"
    ),
    category="tech",
    params={"area_ratio": 0.7},
    preprocess=[],
    metadata={"definition": "MACD 底背离（面积法）", "family": "momentum", "history_days": 120},
)
def macd_bottom_divergence(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    area_ratio = float(params.get("area_ratio", 0.7))
    close, low = data.hfq_close, data.hfq_low
    if close.empty or low.empty:
        return pd.DataFrame()
    dif, hist = macd_panels(close)
    flags = _segment_divergence(dif, hist, low, bottom=True, area_ratio=area_ratio)
    return flags.where(close.notna() & low.notna())  # type: ignore[return-value]


@register_factor_decorator(
    name="macd_top_divergence",
    display_name="MACD顶背离确认",
    description=(
        "定义：最近两个正DIF上涨段出现价格新高、DIF走低且红柱面积缩小。"
        "计算：以DIF零轴穿越划分上涨段，分别累计max(HIST,0)面积；"
        "当前段价格高点更高、DIF高点更低、面积<前段0.8倍时，在零轴失守日输出1，否则0。"
        "数据：FactorData.hfq_close/hfq_high后复权日线面板，MACD使用12/26/9且SMA初值。"
        "判断意义：1代表上涨动能衰竭的顶背离确认日，用于减仓或离场，不把极值日当信号日。"
        "口径：与缠论背驰不同，不做K线包含合并，仅按MACD零轴划分走势段。"
    ),
    category="tech",
    params={"area_ratio": 0.8},
    preprocess=[],
    metadata={"definition": "MACD 顶背离（面积法）", "family": "momentum", "history_days": 120},
)
def macd_top_divergence(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    area_ratio = float(params.get("area_ratio", 0.8))
    close, high = data.hfq_close, data.hfq_high
    if close.empty or high.empty:
        return pd.DataFrame()
    dif, hist = macd_panels(close)
    flags = _segment_divergence(dif, hist, high, bottom=False, area_ratio=area_ratio)
    return flags.where(close.notna() & high.notna())  # type: ignore[return-value]


@register_factor_decorator(
    name="price_low_volume_shrink",
    display_name="价跌量缩",
    description=(
        "定义：收盘创60日新低，且近5日均量较此前60日最高5日均量缩小超过40%。"
        "计算：C_t≤min(C_{t-60..t})、MA5(V_t)<0.6×max(MA5(V)_{t-60..t-1}) 时输出1，否则0；"
        "窗口不足输出NaN。"
        "数据：FactorData.hfq_close与volume日线面板。"
        "判断意义：1代表价格创新低但抛压明显衰减，是底部量价背离的候选信号。"
    ),
    category="tech",
    params={"window": 60, "volume_window": 5, "shrink": 0.4, "min_history": 20},
    preprocess=[],
    metadata={"definition": "价新低 + 量缩40%", "family": "volume", "history_days": 100},
)
def price_low_volume_shrink(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    window = int(params.get("window", 60))
    volume_window = int(params.get("volume_window", 5))
    shrink = float(params.get("shrink", 0.4))
    min_history = int(params.get("min_history", 20))
    close, volume = data.hfq_close, data.volume
    if close.empty or volume.empty:
        return pd.DataFrame()
    low_floor = cast(pd.DataFrame, close.rolling(window, min_periods=window).min())
    new_low = close <= low_floor
    recent = cast(pd.DataFrame, volume.rolling(volume_window, min_periods=volume_window).mean())
    prior_peak = cast(pd.DataFrame, recent.shift(1).rolling(window, min_periods=min_history).max())
    shrunk = recent < (1 - shrink) * prior_peak
    valid = low_floor.notna() & recent.notna() & prior_peak.notna()
    return (new_low & shrunk).astype(float).where(valid)  # type: ignore[return-value]
