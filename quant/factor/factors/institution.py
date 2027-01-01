"""机构抱团因子：roe_stable_8q / pe_pct_3y / turnover_low。

三个因子均为"越大越好"口径：
- roe_stable_8q：连续 8 个季度 ROE > 阈值（默认 15%）记 1，否则 0；
- pe_pct_3y：PE_TTM 三年滚动分位的反向（1 - 分位，越便宜越高）；
- turnover_low：换手率截面分位（换手越低越高）。
历史不足窗口时输出 NaN，不做外推。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.factor.concept_agg import date_index
from quant.factor.engine import FactorData, register_factor_decorator


@register_factor_decorator(
    name="roe_stable_8q",
    display_name="八季度ROE稳定性",
    description=(
        "定义：判断滚动四季度ROE是否连续8个季度严格高于15%，输出1/0的质量持续性标记。"
        "计算：将PIT日频ROE前向填充至季度末，Q1直接取累计值、其余季度差分还原单季值，"
        "再以4季求和得到TTM；TTM大于roe_threshold（默认0.15）记为达标，连续quarters（默认8）季均达标输出1，"
        "有完整历史但未持续达标输出0，历史不足输出NaN，季度结果再前向映射到交易日。"
        "数据：FactorData.roe，为按PIT规则组装的财报累计ROE面板。"
        "判断意义：输出1代表盈利能力经历完整两年仍持续超过门槛，可筛选稳定高质量公司而非单季高ROE。"
    ),
    category="fund",
    params={"quarters": 8, "roe_threshold": 0.15},
    preprocess=[],
    metadata={
        "definition": "连续 N 个季度 TTM ROE > 阈值",
        "pit": True,
        "unit": "0/1",
        "history_days": 800,
    },
)
def roe_stable_8q(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """连续 8 季 TTM ROE > 15%：满足记 1，否则 0；历史不足为 NaN。

    财报 `roe` 为年初至今累计值，先按季度差分还原单季 ROE，
    再滚动 4 季求和得到 TTM ROE，避免 Q1 累计值被误判为低 ROE。
    """
    roe = data.roe
    if roe is None or roe.empty:
        return pd.DataFrame()

    quarters = int(params.get("quarters", 8))
    threshold = float(params.get("roe_threshold", 0.15))
    panel = roe.copy()
    panel.index = date_index(panel.index)
    panel.columns = panel.columns.astype(str)
    daily_index = pd.DatetimeIndex(panel.index)
    if len(daily_index) == 0:
        return pd.DataFrame()

    quarter_ends = pd.date_range(daily_index.min(), daily_index.max(), freq="QE")
    if len(quarter_ends) == 0:
        return pd.DataFrame()
    union = daily_index.union(quarter_ends)
    sampled = panel.reindex(union).sort_index().ffill().reindex(quarter_ends)

    single_quarter = sampled.diff()
    q1 = quarter_ends.to_series().dt.month.to_numpy() == 3
    single_quarter.loc[q1] = sampled.loc[q1]
    ttm = cast(pd.DataFrame, single_quarter.rolling(4, min_periods=4).sum())

    above = (ttm > threshold).astype(float)
    stable = above.rolling(quarters, min_periods=quarters).sum().eq(quarters)
    has_history = cast(
        pd.DataFrame, ttm.notna().astype(float).rolling(quarters, min_periods=quarters).sum()
    ).eq(quarters)
    quarterly = stable.where(has_history).astype("float64")

    mapped = quarterly.reindex(daily_index.union(quarterly.index)).sort_index().ffill()
    result = mapped.reindex(daily_index)
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result.astype(float)


@register_factor_decorator(
    name="pe_pct_3y",
    display_name="三年市盈率分位",
    description=(
        "定义：衡量当前正PE_TTM在自身近三年历史中的便宜程度，输出反向分位而非原始分位。"
        "计算：先将PE_TTM小于等于0的值置为NaN，再按股票做756日滚动rank(pct=True)，"
        "至少需252个有效观测，结果为1-PE历史分位并截断到0至1。"
        "数据：FactorData.pe_ttm，上游为daily_valuation估值表的滚动市盈率。"
        "判断意义：值越接近1表示当前PE在自身历史中越低、相对越便宜，可减少不同股票绝对PE水平不可直接比较的问题。"
    ),
    category="fund",
    params={"window": 756, "min_periods": 252},
    preprocess=[],
    metadata={
        "definition": "1 - PE_TTM 三年滚动分位",
        "unit": "0~1",
        "history_days": 1150,
        "coverage_class": "width_cap",
        "coverage_note": "3 年分位窗口需 674 天爬坡；宽度受 daily_valuation 上限",
    },
)
def pe_pct_3y(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """估值分位：PE 越低分位越低，取反后越大越便宜。"""
    pe = data.pe_ttm
    if pe is None or pe.empty:
        return pd.DataFrame()

    window = int(params.get("window", 756))
    min_periods = int(params.get("min_periods", 252))
    panel = pe.copy()
    panel.index = date_index(panel.index)
    panel.columns = panel.columns.astype(str)
    panel = panel.where(panel > 0)

    percentile = panel.rolling(window, min_periods=min_periods).rank(pct=True)
    result = (1.0 - percentile).clip(lower=0.0, upper=1.0)
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result


@register_factor_decorator(
    name="turnover_low",
    display_name="低换手率",
    description=(
        "定义：将近期平均换手率转换为低换手优先的当日截面百分位。"
        "计算：先计算20日滚动平均换手率，至少需5个观测，并在排名前掩掉当日换手率缺失的位置；"
        "再按交易日做rank(axis=1, pct=True, ascending=False)，因此平均换手越低，输出越接近1。"
        "数据：FactorData.turnover_rate日频换手率面板。"
        "判断意义：高值标识相对低换手、低交易拥挤的股票，可提供与活跃交易因子相反的截面暴露。"
    ),
    category="tech",
    params={"window": 20, "min_periods": 5},
    preprocess=[],
    metadata={"definition": "换手率截面分位（低换手为高值）", "unit": "0~1"},
)
def turnover_low(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """低换手：窗口均换手的截面分位，换手越低值越大。"""
    turnover = data.turnover_rate
    if turnover is None or turnover.empty:
        return pd.DataFrame()

    window = int(params.get("window", 20))
    min_periods = int(params.get("min_periods", 5))
    panel = turnover.copy()
    panel.index = date_index(panel.index)
    panel.columns = panel.columns.astype(str)
    averaged = cast(pd.DataFrame, panel.rolling(window, min_periods=min_periods).mean())
    # 掩码必须在截面分位之前：min_periods=5 让停牌日拿到窗口陈旧均值，
    # 若只靠引擎事后置 NaN，这一格已经把所有其他标的的分位推偏了（票 54）。
    averaged = averaged.where(panel.notna())
    result = averaged.rank(axis=1, pct=True, ascending=False)
    if not result.notna().to_numpy().any():
        return pd.DataFrame()
    return result
