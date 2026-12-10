"""涨停情绪因子：limit_up_state / break_rate / seal_quality / emotion_cycle。

数据源优先级：
- 涨停池/炸板池 `limit_pool`（有当日记录时权威）；
- 行情兜底：按板块涨跌停比例从原始收盘价复现涨停/跌停，
  用于 limit_pool 未覆盖的历史日期。

情绪五段：冰点(0) / 启动(1) / 发酵(2) / 高潮(3) / 退潮(4)。
`emotion_series()` 输出连续的历史序列（涨停家数、连板高度、炸板率、
热度分位、离散状态），供报表和人工抽验使用。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator

STATE_LABELS = {
    0: "冰点",
    1: "启动",
    2: "发酵",
    3: "高潮",
    4: "退潮",
}

_GROWTH_PREFIXES = ("300", "301", "688", "689")


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    out.index = pd.DatetimeIndex(pd.to_datetime(out.index)).normalize()
    out.columns = out.columns.astype(str)
    return out.sort_index()


def _limit_ratio_frame(prices: pd.DataFrame, is_st: pd.DataFrame) -> pd.DataFrame:
    columns = prices.columns
    suffix = np.array([str(col).partition(".")[2].upper() for col in columns])
    code = np.array([str(col).partition(".")[0] for col in columns])
    growth = np.array([str(item).startswith(_GROWTH_PREFIXES) for item in code])
    base = np.where(suffix == "BJ", 0.30, np.where(growth, 0.20, 0.10))
    ratios = pd.DataFrame(
        np.repeat(base[None, :], len(prices), axis=0),
        index=prices.index,
        columns=columns,
    )
    if not is_st.empty:
        st = is_st.reindex(index=prices.index, columns=columns).fillna(False).astype(bool)
        main_board = ~growth & (suffix != "BJ")
        ratios = ratios.mask(st & pd.Series(main_board, index=columns), 0.05)
    return ratios


def limit_flags(
    data: FactorData,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """返回 (涨停标记, 跌停标记, 连板高度)。

    `limit_pool` 覆盖的日期以池内记录为准（zt 的高度取 consec_boards，
    zb 记为 -consec_boards）；其余日期用原始收盘价按板块涨跌停比例判定。
    """
    prices = data.raw_close if not data.raw_close.empty else data.qfq_close
    if prices is None or prices.empty:
        empty = pd.DataFrame()
        return empty, empty, empty
    panel = _normalize(prices)
    is_st = _normalize(data.is_st) if not data.is_st.empty else pd.DataFrame()
    ratios = _limit_ratio_frame(panel, is_st)

    pre_close = panel.shift(1)
    up_price = (pre_close * (1 + ratios)).round(2) - 0.001
    down_price = (pre_close * (1 - ratios)).round(2) + 0.001
    up = panel >= up_price
    down = panel <= down_price
    invalid = pre_close.isna()
    up = up.mask(invalid, False).fillna(False).astype(bool)
    down = down.mask(invalid, False).fillna(False).astype(bool)

    flags = up.to_numpy()
    heights = np.zeros(flags.shape, dtype=float)
    streak = np.zeros(flags.shape[1], dtype=float)
    for row in range(flags.shape[0]):
        streak = np.where(flags[row], streak + 1.0, 0.0)
        heights[row] = streak
    height = pd.DataFrame(heights, index=panel.index, columns=panel.columns)
    height = height.where(up, 0.0)

    pool = data.limit_pool
    if pool is not None and not pool.empty:
        pool = pool.copy()
        pool["trade_date"] = pd.DatetimeIndex(pd.to_datetime(pool["trade_date"])).normalize()
        pool["symbol"] = pool["symbol"].astype(str)
        for dt, rows in pool.groupby("trade_date"):
            if dt not in height.index:
                continue
            height.loc[dt, :] = 0.0
            up.loc[dt, :] = False
            for _, row in rows.iterrows():
                symbol = str(row["symbol"])
                if symbol not in height.columns:
                    continue
                boards = float(row.get("consec_boards") or 1)
                if row.get("pool_type") == "zt":
                    height.at[dt, symbol] = boards
                    up.at[dt, symbol] = True
                elif row.get("pool_type") == "zb":
                    height.at[dt, symbol] = -boards
    return up, down, height


def _state(heights: pd.DataFrame) -> pd.DataFrame:
    state = heights.clip(upper=3.0).where(heights >= 1.0)
    return state


def _pool_break_rate(data: FactorData, index: pd.DatetimeIndex) -> pd.Series:
    pool = data.limit_pool
    if pool is None or pool.empty:
        return pd.Series(np.nan, index=index, dtype=float)
    frame = pool.copy()
    frame["trade_date"] = pd.DatetimeIndex(pd.to_datetime(frame["trade_date"])).normalize()
    counts = frame.groupby(["trade_date", "pool_type"]).size().unstack(fill_value=0)
    zt = counts.get("zt", pd.Series(0, index=counts.index, dtype=float))
    zb = counts.get("zb", pd.Series(0, index=counts.index, dtype=float))
    total = zt + zb
    rate = (zb / total.replace(0, np.nan)).reindex(index)
    return rate.astype(float)


def market_break_rate(data: FactorData) -> pd.Series:
    """炸板率：limit_pool 优先，缺失日用最高价触及涨停但收盘未封测算。"""
    prices = data.raw_close if not data.raw_close.empty else data.qfq_close
    if prices is None or prices.empty:
        return pd.Series(dtype=float)
    panel = _normalize(prices)
    pool_rate = _pool_break_rate(data, panel.index)
    highs = data.raw_high if not data.raw_close.empty else data.qfq_high
    if highs is None or highs.empty:
        return pool_rate
    highs = _normalize(highs).reindex(index=panel.index, columns=panel.columns)
    is_st = _normalize(data.is_st) if not data.is_st.empty else pd.DataFrame()
    ratios = _limit_ratio_frame(panel, is_st)
    up_price = (panel.shift(1) * (1 + ratios)).round(2) - 0.001
    touched = highs >= up_price
    sealed = panel >= up_price
    broken = touched & ~sealed
    touched_count = touched.sum(axis=1).astype(float)
    fallback = broken.sum(axis=1).astype(float) / touched_count.replace(0, np.nan)
    return pool_rate.combine_first(fallback)


def emotion_series(data: FactorData) -> pd.DataFrame:
    """连续情绪序列：涨停家数/连板高度/炸板率/热度分位/五段状态。"""
    up, _, heights = limit_flags(data)
    if up.empty:
        return pd.DataFrame()
    index = heights.index
    zt_count = (heights >= 1.0).sum(axis=1).astype(float)
    max_height = heights.clip(lower=0.0).max(axis=1).astype(float)
    zb_count = pd.Series(0.0, index=index)
    break_rate = _pool_break_rate(data, index)

    pool = data.limit_pool
    if pool is not None and not pool.empty:
        frame = pool.copy()
        frame["trade_date"] = pd.DatetimeIndex(pd.to_datetime(frame["trade_date"])).normalize()
        for dt, rows in frame.groupby("trade_date"):
            if dt not in index:
                continue
            zt_rows = rows[rows["pool_type"] == "zt"]
            zb_rows = rows[rows["pool_type"] == "zb"]
            zt_count.loc[dt] = float(len(zt_rows))
            zb_count.loc[dt] = float(len(zb_rows))
            if not zt_rows.empty:
                max_height.loc[dt] = float(
                    pd.to_numeric(zt_rows["consec_boards"], errors="coerce").max()
                )

    def _pct_rank(values: pd.Series) -> pd.Series:
        def rank(window: np.ndarray) -> float:
            last = window[-1]
            return float((window < last).mean() + 0.5 * (window == last).mean())

        return values.rolling(250, min_periods=1).apply(rank, raw=True)

    count_pct = _pct_rank(zt_count)
    height_pct = _pct_rank(max_height)
    heat = (0.7 * count_pct + 0.3 * height_pct).clip(0.0, 1.0)
    trend = (heat - heat.shift(5)).fillna(0.0)

    state = np.select(
        [
            trend < -0.10,
            heat >= 0.80,
            heat >= 0.50,
            trend > 0.10,
        ],
        [4, 3, 2, 1],
        default=0,
    )
    # 退潮 = 从活跃期（前 5 日涨停 >= 8）快速萎缩到 <= 2 只；
    # 零涨停只有在近期确实活跃过时才算退潮，否则是冰点。
    prior_max5 = zt_count.rolling(5, min_periods=1).max().shift(1).fillna(0.0)
    collapse = (prior_max5 >= 8.0) & (zt_count <= 2.0)
    state = np.where(collapse, 4, state)
    no_limit = (zt_count.to_numpy() <= 0) & (max_height.to_numpy() <= 0)
    active_recent = (state == 4) & (prior_max5.to_numpy() >= 5.0)
    state = np.where(no_limit & ~active_recent, 0, state)
    return pd.DataFrame(
        {
            "zt_count": zt_count,
            "zb_count": zb_count,
            "max_height": max_height,
            "break_rate": break_rate,
            "heat": heat,
            "state": state.astype(int),
            "state_label": [STATE_LABELS[int(item)] for item in state],
        },
        index=index,
    )


@register_factor_decorator(
    name="limit_up_state",
    display_name="涨停情绪状态",
    description=(
        "定义：将个股涨停连板高度压缩为首板、二板、三板及以上三档情绪状态。"
        "计算：有效连板高度在1及以上时，输出min(height,3)，即首板=1、二板=2、三板及以上=3；"
        "未涨停、炸板和无法判定的位置均为NaN。池记录覆盖日优先采用zt/consec_boards，"
        "历史缺口按昨收和板块涨停比例复现涨停并累计连续高度。"
        "数据：FactorData.limit_pool，以及raw_close（缺失回退qfq_close）和is_st；"
        "复现比例为主板10%、创业板/科创板20%、北交所30%、ST主板5%。"
        "判断意义：高档状态代表更强的短线连板赚钱效应，可与首板区分，用于刻画个股情绪强度而非连续数值收益。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={
        "source": "limit_pool+raw_close",
        "buckets": {"1": "首板", "2": "2板", "3": "3板+"},
        "height_fallback": "按板块涨跌停比例从原始收盘价复现",
        "coverage_class": "structural",
        "coverage_note": "上游 limit_pool 仅留 15 个交易日，厚度逐夜累积",
    },
)
def limit_up_state(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """涨停状态：首板=1、2 板=2、3 板及以上=3；未涨停为 NaN。"""
    _, _, heights = limit_flags(data)
    if heights.empty:
        return pd.DataFrame()
    state = _state(heights)
    if not state.notna().any().any():
        return pd.DataFrame()
    return state


@register_factor_decorator(
    name="break_rate",
    display_name="炸板率",
    description=(
        "定义：衡量全市场当日触及涨停后未能封住的股票占比，是日期级市场指标。"
        "计算：按trade_date分别统计pool_type为zb和zt的记录数，输出zb/(zt+zb)；"
        "分母为0或无涨停池记录的日期为NaN，有效比率按列重复广播到所有股票。"
        "数据：FactorData.limit_pool的trade_date和pool_type字段；价格面板仅用于确定输出日期与股票列。"
        "判断意义：比率越高表示封板失败越多、短线分歧与追高风险越大，较低比率代表涨停封住的比例更高。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={
        "source": "limit_pool",
        "definition": "炸板家数 / (涨停家数 + 炸板家数)",
        "missing_policy": "无涨停池记录的日期输出 NaN",
        "coverage_class": "structural",
        "coverage_note": "上游 limit_pool 仅留 15 个交易日，厚度逐夜累积",
    },
)
def break_rate(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """全市场炸板率，按日期广播到全部股票。"""
    up, _, _ = limit_flags(data)
    if up.empty:
        return pd.DataFrame()
    rate = _pool_break_rate(data, up.index)
    if rate.notna().sum() == 0:
        return pd.DataFrame(np.nan, index=up.index, columns=up.columns)
    return pd.DataFrame(
        np.repeat(rate.to_numpy()[:, None], up.shape[1], axis=1),
        index=up.index,
        columns=up.columns,
    )


@register_factor_decorator(
    name="seal_quality",
    display_name="封板质量",
    description=(
        "定义：以涨停股封单率或封单资金相对流通市值的比例衡量封板支撑强弱。"
        "计算：仅处理pool_type=zt的记录，优先直接输出seal_rate；该值缺失且seal_amount、circ_mv有效且后者大于0时，"
        "改算seal_amount/circ_mv；其余为NaN。若全部涨停记录的seal_rate与seal_amount均缺失，则整表返回NaN并标记降级。"
        "数据：FactorData.limit_pool中的trade_date、symbol、pool_type、seal_rate、seal_amount和circ_mv，"
        "输出矩阵维度由raw_close/qfq_close等价格面板确定。"
        "判断意义：同一数据口径下较高值代表封单支撑相对更强，可辅助区分涨停的承接质量与封板脆弱性。"
    ),
    category="alt",
    params={},
    preprocess=[],
    metadata={
        "source": "limit_pool",
        "fields": ["seal_rate", "seal_amount", "circ_mv"],
        "fallback": "seal_amount / circ_mv",
        "degraded_when_missing": True,
        "missing_policy": "字段缺失输出 NaN，不猜测",
        "coverage_class": "structural",
        "coverage_note": "上游 limit_pool 仅留 15 个交易日，厚度逐夜累积",
    },
)
def seal_quality(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """封板质量：优先封单率，缺失时用封单金额/流通市值，仍缺失则 NaN。"""
    up, _, _ = limit_flags(data)
    if up.empty:
        return pd.DataFrame()
    pool = data.limit_pool
    result = pd.DataFrame(np.nan, index=up.index, columns=up.columns)
    if pool is None or pool.empty:
        data.extra["seal_quality_degraded"] = True
        return result

    frame = pool[pool["pool_type"] == "zt"].copy()
    frame["trade_date"] = pd.DatetimeIndex(pd.to_datetime(frame["trade_date"])).normalize()
    for column in ("seal_rate", "seal_amount", "circ_mv"):
        if column not in frame.columns:
            frame[column] = np.nan
    degraded = frame["seal_rate"].isna().all() and frame["seal_amount"].isna().all()
    for _, row in frame.iterrows():
        dt = row["trade_date"]
        symbol = str(row["symbol"])
        if dt not in result.index or symbol not in result.columns:
            continue
        seal_rate = row.get("seal_rate")
        if seal_rate is not None and not pd.isna(seal_rate):
            result.at[dt, symbol] = float(seal_rate)
            continue
        seal_amount = row.get("seal_amount")
        circ_mv = row.get("circ_mv")
        if (
            seal_amount is not None
            and circ_mv is not None
            and not pd.isna(seal_amount)
            and not pd.isna(circ_mv)
            and float(circ_mv) > 0
        ):
            result.at[dt, symbol] = float(seal_amount) / float(circ_mv)
    data.extra["seal_quality_degraded"] = bool(degraded)
    if degraded:
        return pd.DataFrame(np.nan, index=up.index, columns=up.columns)
    return result


@register_factor_decorator(
    name="emotion_cycle",
    display_name="情绪周期",
    description=(
        "定义：把市场涨停数量与连板高度转换为冰点、启动、发酵、高潮、退潮五段状态，并广播到全部股票。"
        "计算：当前函数内部固定以250日滚动百分位合成heat=0.7*涨停家数分位+0.3*最高连板分位，"
        "并取heat与5日前之差为trend；依次将trend<-0.10记4退潮、heat>=0.80记3高潮、heat>=0.50记2发酵、"
        "trend>0.10记1启动，其余记0冰点；前5日涨停曾>=8且当日<=2也强制退潮，近期未活跃的无涨停日回到冰点。"
        "数据：FactorData.limit_pool优先提供涨停家数与高度，raw_close/qfq_close和is_st用于历史复现。"
        "判断意义：状态0至4标识情绪所在阶段而非收益大小，可区分冷启动、热度扩张、亢奋与快速退潮风险。"
    ),
    category="alt",
    params={"window": 250, "trend_lag": 5},
    preprocess=[],
    metadata={
        "source": "limit_pool+raw_close",
        # jsonb 键只能是字符串；写成 int 键会让每次 bootstrap 都误判为「定义变更」
        "states": {str(k): v for k, v in STATE_LABELS.items()},
        "definition": "涨停家数/连板高度热度分位 + 5 日趋势的五段状态",
        "history_days": 400,
        "coverage_class": "structural",
        "coverage_note": "上游 limit_pool 仅留 15 个交易日，250 日窗口填不满",
    },
)
def emotion_cycle(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    """情绪周期离散状态（0冰点~4退潮），按日期广播到全部股票。"""
    series = emotion_series(data)
    if series.empty:
        return pd.DataFrame()
    up, _, _ = limit_flags(data)
    state = series["state"]
    return pd.DataFrame(
        np.repeat(state.to_numpy()[:, None], up.shape[1], axis=1),
        index=up.index,
        columns=up.columns,
    )
