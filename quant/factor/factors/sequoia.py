"""Sequoia-X 内置量价策略的因子翻译。

来源：https://github.com/sngyai/Sequoia-X/tree/master/sequoia_x/strategy
事件因子输出 1/0，窗口不足或输入不可判定时保留 NaN。
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator


def _price(data: FactorData, field: str) -> pd.DataFrame:
    return getattr(data, f"hfq_{field}")


def _event(condition: pd.DataFrame, *required: pd.DataFrame) -> pd.DataFrame:
    result = condition.astype(float)
    valid = pd.DataFrame(True, index=result.index, columns=result.columns)
    for frame in required:
        valid &= frame.reindex(index=result.index, columns=result.columns).notna()
    return result.where(valid)


def _binary_metadata(definition: str, history_days: int) -> dict[str, Any]:
    return {
        "definition": definition,
        "binary": True,
        "source": "https://github.com/sngyai/Sequoia-X",
        "history_days": history_days,
    }


@register_factor_decorator(
    name="circ_mv",
    display_name="流通市值",
    description=(
        "定义：直接提供股票流通市值原始值，用于截面规模排序，不是经过反向编码的小市值因子。"
        "计算：函数仅复制输入面板，不取对数、倒数、分位或任何窗口变换，也不额外处理缺失值。"
        "数据：FactorData.circ_mv日频流通市值面板。"
        "判断意义：数值越大代表流通市值规模越大，可用于规模分组、流动性与策略容量分析；方向须按原始值解释。"
    ),
    category="tech",
    params={},
    preprocess=[],
    metadata={"definition": "流通市值原始值，用于截面排序"},
)
def circ_mv(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return data.circ_mv.copy()


@register_factor_decorator(
    name="sequoia_turtle_breakout",
    display_name="红杉海龟突破",
    description=(
        "定义：红杉量价规则中的20日价格突破事件，同时要求成交额与当日K线强度确认。"
        "计算：要求close严格高于不含今日的前20日最高价、amount>1亿元、close>open且close>昨收；"
        "全部满足输出1，否则输出0，前高或其他必要输入不足时保留NaN。"
        "数据：FactorData.hfq_close、hfq_open、hfq_high后复权日线及amount成交额。"
        "判断意义：输出1代表价格突破得到足够交易规模和当日上涨配合，可筛选有量能支持的趋势启动候选。"
    ),
    category="tech",
    params={"window": 20, "amount_min": 100_000_000},
    preprocess=[],
    metadata=_binary_metadata("20日新高 + 成交额过亿 + 阳线且高于昨收", 60),
)
def sequoia_turtle_breakout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = _price(data, "close")
    open_ = _price(data, "open")
    high = _price(data, "high")
    amount = data.amount
    if close.empty or open_.empty or high.empty or amount.empty:
        return pd.DataFrame()
    window = int(params.get("window", 20))
    previous_high = cast(pd.DataFrame, high.shift(1).rolling(window, min_periods=window).max())
    previous_close = close.shift(1)
    condition = (
        (close > previous_high)
        & (amount > float(params.get("amount_min", 100_000_000)))
        & (close > open_)
        & (close > previous_close)
    )
    return _event(condition, previous_high, amount, open_, previous_close)


@register_factor_decorator(
    name="sequoia_ma_volume",
    display_name="红杉均线量价",
    description=(
        "定义：识别红杉规则中短期均线金叉长期均线并伴随显著放量的事件。"
        "计算：要求昨日MA5<昨日MA20且今日MA5>MA20，同时今日volume>20日滚动均量*1.5；"
        "均线和均量均需完整窗口，均量包含当日。条件成立输出1、不成立输出0，必要输入不足为NaN。"
        "数据：FactorData.hfq_close后复权收盘价与volume成交量。"
        "判断意义：输出1表示趋势由空转多的均线信号获得成交量确认，较单独金叉更强调资金参与。"
    ),
    category="tech",
    params={"short_window": 5, "long_window": 20, "volume_ratio": 1.5},
    preprocess=[],
    metadata=_binary_metadata("MA5上穿MA20 + 当日量大于20日均量1.5倍", 60),
)
def sequoia_ma_volume(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = _price(data, "close")
    volume = data.volume
    if close.empty or volume.empty:
        return pd.DataFrame()
    short_window = int(params.get("short_window", 5))
    long_window = int(params.get("long_window", 20))
    short_ma = cast(pd.DataFrame, close.rolling(short_window, min_periods=short_window).mean())
    long_ma = cast(pd.DataFrame, close.rolling(long_window, min_periods=long_window).mean())
    volume_ma = cast(pd.DataFrame, volume.rolling(long_window, min_periods=long_window).mean())
    golden_cross = (short_ma.shift(1) < long_ma.shift(1)) & (short_ma > long_ma)
    condition = golden_cross & (volume > volume_ma * float(params.get("volume_ratio", 1.5)))
    return _event(condition, short_ma.shift(1), long_ma.shift(1), short_ma, long_ma, volume_ma)


@register_factor_decorator(
    name="sequoia_high_tight_flag",
    display_name="红杉高位紧旗形",
    description=(
        "定义：识别40日价格区间跨度较大后，在高位窄幅整理且当日明显缩量的紧旗形事件。"
        "计算：要求40日最高价/最低价>1.6、10日最高价/最低价<1.15、10日最低价>=40日最高价*0.8，"
        "且今日volume<此前20日均量*0.6；均量shift(1)不含今日。满足输出1、否则0，必要输入不足为NaN。"
        "数据：FactorData.hfq_high、hfq_low后复权最高最低价及volume成交量。"
        "判断意义：输出1代表大区间波动后的高位价格收敛与成交收缩同时出现，可用于观察高位整理和后续突破候选。"
    ),
    category="tech",
    params={"momentum_window": 40, "consolidation_window": 10, "volume_window": 20},
    preprocess=[],
    metadata=_binary_metadata("40日强动量 + 10日高位收敛 + 前20日均量缩量", 100),
)
def sequoia_high_tight_flag(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    high = _price(data, "high")
    low = _price(data, "low")
    volume = data.volume
    if high.empty or low.empty or volume.empty:
        return pd.DataFrame()
    momentum_window = int(params.get("momentum_window", 40))
    consolidation_window = int(params.get("consolidation_window", 10))
    volume_window = int(params.get("volume_window", 20))
    high40 = cast(pd.DataFrame, high.rolling(momentum_window, min_periods=momentum_window).max())
    low40 = cast(pd.DataFrame, low.rolling(momentum_window, min_periods=momentum_window).min())
    high10 = cast(
        pd.DataFrame, high.rolling(consolidation_window, min_periods=consolidation_window).max()
    )
    low10 = cast(
        pd.DataFrame, low.rolling(consolidation_window, min_periods=consolidation_window).min()
    )
    volume_ma = cast(
        pd.DataFrame, volume.shift(1).rolling(volume_window, min_periods=volume_window).mean()
    )
    condition = (
        (high40 / low40.replace(0, float("nan")) > 1.6)
        & (high10 / low10.replace(0, float("nan")) < 1.15)
        & (low10 >= high40 * 0.8)
        & (volume < volume_ma * 0.6)
    )
    return _event(condition, high40, low40, high10, low10, volume_ma)


@register_factor_decorator(
    name="sequoia_limit_up_shakeout",
    display_name="红杉涨停洗盘",
    description=(
        "定义：按红杉简化价格规则识别昨日近似涨停后，今日倍量收阴但最低价守住昨收的洗盘候选。"
        "计算：要求昨收>=前两日收盘*1.095、close<open、volume>昨日成交量*2且low>=昨收；"
        "这里涨停仅由9.5%价格阈值近似，倍量相对昨日单日而非均量。满足输出1、否则0，必要输入不足为NaN。"
        "数据：FactorData.hfq_close、hfq_open、hfq_low与volume，不读取涨停池。"
        "判断意义：输出1表示涨停后的放量分歧尚未跌破昨收支撑，可作为强势整理观察信号而非次日确认结果。"
    ),
    category="tech",
    params={"limit_ratio": 1.095, "volume_ratio": 2.0},
    preprocess=[],
    metadata=_binary_metadata("昨日涨停 + 今日两倍量收阴 + 今低不破昨收", 30),
)
def sequoia_limit_up_shakeout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = _price(data, "close")
    open_ = _price(data, "open")
    low = _price(data, "low")
    volume = data.volume
    if close.empty or open_.empty or low.empty or volume.empty:
        return pd.DataFrame()
    previous_close = close.shift(1)
    condition = (
        (previous_close >= close.shift(2) * float(params.get("limit_ratio", 1.095)))
        & (close < open_)
        & (volume > volume.shift(1) * float(params.get("volume_ratio", 2.0)))
        & (low >= previous_close)
    )
    return _event(condition, close.shift(2), open_, volume.shift(1), low, previous_close)


@register_factor_decorator(
    name="sequoia_uptrend_limit_down",
    display_name="红杉上升趋势跌停",
    description=(
        "定义：标记红杉规则中均线仍处上升趋势时出现的放量近似跌停事件，并非已经反转的买入确认。"
        "计算：要求昨日MA20>昨日MA60、今日close<=昨收*0.905，且volume>20日滚动均量*2；"
        "均线需完整20/60日窗口，均量包含当日。满足输出1、否则0，必要输入不足为NaN。"
        "数据：FactorData.hfq_close后复权收盘价与volume成交量，不读取跌停池。"
        "判断意义：输出1突出原上升趋势中的异常放量下跌，可用于后续反转观察或风险预警，不能单独视为看多信号。"
    ),
    category="tech",
    params={"fast_window": 20, "slow_window": 60, "volume_window": 20},
    preprocess=[],
    metadata=_binary_metadata("昨日MA20高于MA60 + 今日放量跌停", 120),
)
def sequoia_uptrend_limit_down(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = _price(data, "close")
    volume = data.volume
    if close.empty or volume.empty:
        return pd.DataFrame()
    fast_window = int(params.get("fast_window", 20))
    slow_window = int(params.get("slow_window", 60))
    volume_window = int(params.get("volume_window", 20))
    fast_ma = cast(pd.DataFrame, close.rolling(fast_window, min_periods=fast_window).mean())
    slow_ma = cast(pd.DataFrame, close.rolling(slow_window, min_periods=slow_window).mean())
    volume_ma = cast(pd.DataFrame, volume.rolling(volume_window, min_periods=volume_window).mean())
    condition = (
        (fast_ma.shift(1) > slow_ma.shift(1))
        & (close <= close.shift(1) * 0.905)
        & (volume > volume_ma * 2.0)
    )
    return _event(condition, fast_ma.shift(1), slow_ma.shift(1), close.shift(1), volume_ma)


@register_factor_decorator(
    name="sequoia_rps_breakout",
    display_name="红杉RPS突破",
    description=(
        "定义：按红杉规则筛选120日相对强度居前且收盘价接近120日最高价的动量突破事件。"
        "计算：将120日收盘涨幅做当日截面rank(pct=True)，要求RPS>=0.90，"
        "且close>=120日滚动最高价*0.90；滚动最高价最少允许60个观测。满足输出1、否则0，必要输入不足为NaN。"
        "数据：FactorData.hfq_close与hfq_high后复权收盘价、最高价面板。"
        "判断意义：输出1表示相对强度与接近高点两项动量条件共振，可筛选强势突破候选；其阈值比普通RPS突破更宽松。"
    ),
    category="tech",
    params={"window": 120, "rps_min": 0.90, "high_ratio": 0.90},
    preprocess=[],
    metadata=_binary_metadata("120日RPS不低于90 + 收盘价接近120日新高", 200),
)
def sequoia_rps_breakout(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    close = _price(data, "close")
    high = _price(data, "high")
    if close.empty or high.empty:
        return pd.DataFrame()
    window = int(params.get("window", 120))
    returns = close.pct_change(window, fill_method=None)
    rps = returns.rank(axis=1, pct=True)
    rolling_high = cast(pd.DataFrame, high.rolling(window, min_periods=window // 2).max())
    condition = (rps >= float(params.get("rps_min", 0.90))) & (
        close >= rolling_high * float(params.get("high_ratio", 0.90))
    )
    return _event(condition, returns, rps, rolling_high)
