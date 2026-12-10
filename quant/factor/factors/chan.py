"""缠论因子：分型 / 笔 / 中枢 / 背驰 / 一二三类买卖点。

口径说明（简化版缠论，全部只用当日及以前的数据，无未来函数）：
- 包含关系：按方向合并相邻 K 线，取高高/低高或低低/低高，消除包含。
- 分型：合并后中间 K 线高点高于左右两根为顶分型，低点低于左右为底分型；
  右侧 K 线出现时该分型才确认，事件记在确认日。
- 笔：顶底分型交替连接，合并 K 线间距不足 ``min_span``（默认 4）时不成立。
- 中枢：连续三笔价格区间 [低, 高] 的交集非空；第三笔确认时中枢成立。
- 背驰：同向相邻两笔比较，价格创新高/新低但 MACD 同向面积缩小。
- 一买/一卖：底背驰/顶背驰确认的买点/卖点；二买：一买后下一笔低点不破前低；
  三买：中枢上方突破后回踩不回中枢；三类卖点对称。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant.factor.engine import FactorData, register_factor_decorator

EVENT_FACTORS = (
    "chan_bottom_fractal",
    "chan_top_fractal",
    "chan_buy_point",
    "chan_sell_point",
    "chan_third_buy",
    "chan_bottom_divergence",
    "chan_top_divergence",
)
ALL_FACTORS = (
    "chan_bottom_fractal",
    "chan_top_fractal",
    "chan_bi_direction",
    "chan_buy_point",
    "chan_sell_point",
    "chan_third_buy",
    "chan_zhongshu_position",
    "chan_bottom_divergence",
    "chan_top_divergence",
)

DEFAULT_PARAMS: dict[str, Any] = {
    "min_span": 4,
    "min_bars": 30,
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
}


def _price_panel(data: FactorData, field: str) -> pd.DataFrame:
    panel = getattr(data, f"qfq_{field}", pd.DataFrame())
    if isinstance(panel, pd.DataFrame) and not panel.empty:
        return panel
    return getattr(data, f"raw_{field}", pd.DataFrame())


def _merge_bars(highs: np.ndarray, lows: np.ndarray) -> list[list[float]]:
    """包含关系合并；返回 [start_pos, end_pos, high, low] 列表。"""
    merged: list[list[float]] = []
    direction = 1
    for pos, (high, low) in enumerate(zip(highs, lows, strict=False)):
        if not merged:
            merged.append([pos, pos, float(high), float(low)])
            continue
        current = merged[-1]
        contained = (high <= current[2] and low >= current[3]) or (
            high >= current[2] and low <= current[3]
        )
        if contained:
            if direction > 0:
                current[2] = max(current[2], float(high))
                current[3] = max(current[3], float(low))
            else:
                current[2] = min(current[2], float(high))
                current[3] = min(current[3], float(low))
            current[1] = pos
        else:
            direction = 1 if high > current[2] else -1
            merged.append([pos, pos, float(high), float(low)])
    return merged


def _detect_fractals(merged: list[list[float]]) -> list[dict[str, Any]]:
    """顶/底分型；右侧合并K线之后出现新合并K线才最终确认（无未来函数）。"""
    fractals: list[dict[str, Any]] = []
    for index in range(1, len(merged) - 2):
        left, middle, right = merged[index - 1], merged[index], merged[index + 1]
        if middle[2] > left[2] and middle[2] > right[2]:
            fractals.append(
                {
                    "type": 1,
                    "price": middle[2],
                    "m_idx": index,
                    "confirm_pos": int(merged[index + 2][0]),
                }
            )
        elif middle[3] < left[3] and middle[3] < right[3]:
            fractals.append(
                {
                    "type": -1,
                    "price": middle[3],
                    "m_idx": index,
                    "confirm_pos": int(merged[index + 2][0]),
                }
            )
    return fractals


def _build_bis(fractals: list[dict[str, Any]], min_span: int) -> list[dict[str, Any]]:
    picked: list[dict[str, Any]] = []
    for fractal in fractals:
        if not picked:
            picked.append(dict(fractal))
            continue
        last = picked[-1]
        if fractal["type"] == last["type"]:
            extreme = (
                fractal["price"] > last["price"]
                if fractal["type"] == 1
                else (fractal["price"] < last["price"])
            )
            if extreme:
                picked[-1] = dict(fractal)
            continue
        if fractal["m_idx"] - last["m_idx"] >= min_span:
            picked.append(dict(fractal))
    bis: list[dict[str, Any]] = []
    for start, end in zip(picked, picked[1:], strict=False):
        up = end["type"] == 1
        bis.append(
            {
                "dir": 1 if up else -1,
                "start_pos": start["m_idx"],
                "end_pos": end["m_idx"],
                "end_orig": end["confirm_pos"],
                "start_price": start["price"],
                "end_price": end["price"],
                "high": end["price"] if up else start["price"],
                "low": start["price"] if up else end["price"],
            }
        )
    return bis


def _detect_zhongshu(bis: list[dict[str, Any]]) -> list[dict[str, Any]]:
    zones: list[dict[str, Any]] = []
    for index in range(len(bis) - 2):
        window = bis[index : index + 3]
        zone_high = min(item["high"] for item in window)
        zone_low = max(item["low"] for item in window)
        if zone_high <= zone_low:
            continue
        third = window[2]
        zones.append(
            {
                "high": zone_high,
                "low": zone_low,
                "mid": (zone_high + zone_low) / 2,
                "formed_orig": third["end_orig"],
                "start_index": index,
            }
        )
    return zones


def _macd_series(close: np.ndarray, fast: int, slow: int, signal: int) -> np.ndarray:
    series = pd.Series(close, dtype="float64")
    ema_fast = series.ewm(span=fast, adjust=False).mean()
    ema_slow = series.ewm(span=slow, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=signal, adjust=False).mean()
    return (2 * (dif - dea)).to_numpy()


def _macd_areas(hist: np.ndarray, bis: list[dict[str, Any]]) -> list[float]:
    areas: list[float] = []
    for bi in bis:
        start = min(bi["start_pos"], bi["end_pos"])
        end = max(bi["start_pos"], bi["end_pos"])
        segment = hist[start : end + 1]
        segment = segment[np.isfinite(segment)]
        if bi["dir"] == 1:
            areas.append(float(np.clip(segment, 0, None).sum()))
        else:
            areas.append(float(np.clip(-segment, 0, None).sum()))
    return areas


def _detect_divergences(bis: list[dict[str, Any]], areas: list[float]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for index in range(2, len(bis)):
        prior, current = bis[index - 2], bis[index]
        if prior["dir"] != current["dir"]:
            continue
        prior_area, current_area = areas[index - 2], areas[index]
        if not (prior_area > 0 and current_area > 0 and current_area < prior_area):
            continue
        if current["dir"] == 1 and current["end_price"] > prior["end_price"]:
            events.append({"orig": current["end_orig"], "side": "top"})
        elif current["dir"] == -1 and current["end_price"] < prior["end_price"]:
            events.append({"orig": current["end_orig"], "side": "bottom"})
    return events


def _detect_third_points(
    bis: list[dict[str, Any]], zones: list[dict[str, Any]], side: str
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for zone in zones:
        index = zone["start_index"] + 3
        breakout = None
        while index < len(bis):
            bi = bis[index]
            if side == "buy" and bi["dir"] == 1 and bi["end_price"] > zone["high"]:
                breakout = index
                break
            if side == "sell" and bi["dir"] == -1 and bi["end_price"] < zone["low"]:
                breakout = index
                break
            index += 1
        if breakout is None or breakout + 1 >= len(bis):
            continue
        pullback = bis[breakout + 1]
        if side == "buy" and pullback["dir"] == -1 and pullback["low"] > zone["high"]:
            events.append({"orig": pullback["end_orig"], "side": "buy"})
        if side == "sell" and pullback["dir"] == 1 and pullback["high"] < zone["low"]:
            events.append({"orig": pullback["end_orig"], "side": "sell"})
    return events


def _detect_buy_sell_points(
    bis: list[dict[str, Any]],
    divergences: list[dict[str, Any]],
    third_points: list[dict[str, Any]],
) -> dict[int, dict[str, int]]:
    points: dict[int, dict[str, int]] = {}
    bottom_div = {item["orig"] for item in divergences if item["side"] == "bottom"}
    top_div = {item["orig"] for item in divergences if item["side"] == "top"}
    buy1_low: float | None = None
    pending_buy2 = False
    sell1_high: float | None = None
    pending_sell2 = False
    for bi in bis:
        if bi["dir"] == -1:
            if bi["end_orig"] in bottom_div:
                points.setdefault(bi["end_orig"], {})["buy"] = 1
                buy1_low, pending_buy2 = bi["low"], True
            elif pending_buy2 and buy1_low is not None and bi["low"] > buy1_low:
                points.setdefault(bi["end_orig"], {})["buy"] = 2
                pending_buy2, buy1_low = False, None
        else:
            if bi["end_orig"] in top_div:
                points.setdefault(bi["end_orig"], {})["sell"] = 1
                sell1_high, pending_sell2 = bi["high"], True
            elif pending_sell2 and sell1_high is not None and bi["high"] < sell1_high:
                points.setdefault(bi["end_orig"], {})["sell"] = 2
                pending_sell2, sell1_high = False, None
    for event in third_points:
        points.setdefault(event["orig"], {}).setdefault(event["side"], 3)
    return points


def _closure_dates(
    bis: list[dict[str, Any]],
    fractals: list[dict[str, Any]],
    min_span: int,
) -> list[int | None]:
    """每笔的收口日：其终点分型之后首个可用反向分型的确认日。

    只认跨度满足 min_span 的反向分型：跨度不足的分型不会成为下一笔的起点，
    终点分型仍可能被更极端的同向分型替换（笔继续延展），因此不算收口。
    该日期对任意截断长度都是稳定的，可安全用于逐日输出。
    """
    dates: list[int | None] = []
    for bi in bis:
        end_index = bi["end_pos"]
        end_type = 1 if bi["dir"] == 1 else -1
        closure: int | None = None
        for fractal in fractals:
            if fractal["m_idx"] - end_index < min_span:
                continue
            if fractal["type"] != end_type:
                closure = fractal["confirm_pos"]
                break
        dates.append(closure)
    return dates


def analyze_series(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    params: dict[str, Any] | None = None,
) -> dict[str, np.ndarray]:
    """单只股票逐日输出缠论信号，index 与输入 K 线对齐。"""
    settings = {**DEFAULT_PARAMS, **(params or {})}
    length = len(close)
    outputs = {name: np.full(length, np.nan) for name in ALL_FACTORS}
    valid_mask = np.isfinite(high) & np.isfinite(low) & np.isfinite(close)
    valid_positions = np.flatnonzero(valid_mask)
    if len(valid_positions) < int(settings["min_bars"]):
        return outputs

    highs = high[valid_positions]
    lows = low[valid_positions]
    closes = close[valid_positions]
    merged = _merge_bars(highs, lows)
    fractals = _detect_fractals(merged)
    for fractal in fractals:
        fractal["confirm_pos"] = int(valid_positions[fractal["confirm_pos"]])
    bis = _build_bis(fractals, int(settings["min_span"]))
    if len(bis) < 2:
        return outputs

    # 最后一笔随时可能被后续同向分型延展/替换，只输出已收口的笔。
    min_span = int(settings["min_span"])
    closures = _closure_dates(bis, fractals, min_span)
    closed = [
        dict(bi, end_orig=closure)
        for bi, closure in zip(bis, closures, strict=True)
        if closure is not None
    ]
    if not closed:
        return outputs

    hist = _macd_series(
        closes,
        int(settings["macd_fast"]),
        int(settings["macd_slow"]),
        int(settings["macd_signal"]),
    )
    areas = _macd_areas(hist, closed)
    zones = _detect_zhongshu(closed)
    divergences = _detect_divergences(closed, areas)
    third_points = _detect_third_points(closed, zones, "buy") + _detect_third_points(
        closed, zones, "sell"
    )
    points = _detect_buy_sell_points(closed, divergences, third_points)

    first_confirm = closed[0]["end_orig"]
    for name in EVENT_FACTORS:
        outputs[name][first_confirm:] = 0.0
    outputs["chan_bottom_fractal"][int(settings["min_bars"]) - 1 :] = 0.0
    outputs["chan_top_fractal"][int(settings["min_bars"]) - 1 :] = 0.0
    for fractal in fractals:
        target = "chan_top_fractal" if fractal["type"] == 1 else "chan_bottom_fractal"
        outputs[target][fractal["confirm_pos"]] = 1.0
    for event in divergences:
        target = "chan_bottom_divergence" if event["side"] == "bottom" else "chan_top_divergence"
        outputs[target][event["orig"]] = 1.0
    for orig, sides in points.items():
        if "buy" in sides:
            outputs["chan_buy_point"][orig] = float(sides["buy"])
            if sides["buy"] == 3:
                outputs["chan_third_buy"][orig] = 1.0
        if "sell" in sides:
            outputs["chan_sell_point"][orig] = float(sides["sell"])

    direction = np.full(length, np.nan)
    cursor = 0
    current_dir = np.nan
    for position in range(length):
        while cursor < len(closed) and closed[cursor]["end_orig"] <= position:
            current_dir = float(closed[cursor]["dir"])
            cursor += 1
        direction[position] = current_dir
    outputs["chan_bi_direction"] = direction

    zone_position = np.full(length, np.nan)
    cursor = 0
    active_zone = None
    for position in range(length):
        while cursor < len(zones) and zones[cursor]["formed_orig"] <= position:
            active_zone = zones[cursor]
            cursor += 1
        if active_zone is not None and np.isfinite(close[position]):
            zone_position[position] = (close[position] - active_zone["mid"]) / active_zone["mid"]
    outputs["chan_zhongshu_position"] = zone_position
    return outputs


def _chan_panels(data: FactorData, params: dict[str, Any]) -> dict[str, pd.DataFrame]:
    cache_key = "chan:" + repr(sorted(({**DEFAULT_PARAMS, **params}).items()))
    cached = data.extra.get(cache_key)
    if isinstance(cached, dict):
        return cached

    high = _price_panel(data, "high")
    low = _price_panel(data, "low")
    close = _price_panel(data, "close")
    if close.empty or high.empty or low.empty:
        return {}
    high = high.reindex(index=close.index, columns=close.columns)
    low = low.reindex(index=close.index, columns=close.columns)
    panels = {
        name: pd.DataFrame(np.nan, index=close.index, columns=close.columns) for name in ALL_FACTORS
    }
    for symbol in close.columns:
        series = close[symbol].to_numpy(dtype="float64")
        if not np.isfinite(series).any():
            continue
        result = analyze_series(
            high[symbol].to_numpy(dtype="float64"),
            low[symbol].to_numpy(dtype="float64"),
            series,
            params,
        )
        for name in ALL_FACTORS:
            panels[name][symbol] = result[name]
    data.extra[cache_key] = panels
    return panels


def _factor_output(name: str, data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    panels = _chan_panels(data, params)
    if not panels:
        return pd.DataFrame()
    return panels[name]


def _meta(definition: str, **extra: Any) -> dict[str, Any]:
    return {"definition": definition, "source": "缠论", **extra}


_SHARED_PARAMS = dict(DEFAULT_PARAMS)


@register_factor_decorator(
    name="chan_bottom_fractal",
    display_name="缠论底分型",
    description=(
        "定义：缠论K线包含关系处理后的底分型确认事件。"
        "计算：先按方向合并存在包含关系的相邻K线，合并后中间K线低点同时低于左右两根K线低点即形成底分型，"
        "右侧K线出现当日确认并输出1，否则输出0；有效K线不足min_bars时保留NaN。"
        "数据：FactorData.qfq_high/qfq_low（缺失时回退raw_high/raw_low）日线面板。"
        "判断意义：底分型确认代表短线下跌结构出现转折信号，是缠论笔与买点判定的基础事件。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("包含合并后的底分型确认", binary=True, history_days=60),
)
def chan_bottom_fractal(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_bottom_fractal", data, params)


@register_factor_decorator(
    name="chan_top_fractal",
    display_name="缠论顶分型",
    description=(
        "定义：缠论K线包含关系处理后的顶分型确认事件。"
        "计算：先按方向合并存在包含关系的相邻K线，合并后中间K线高点同时高于左右两根K线高点即形成顶分型，"
        "右侧K线出现当日确认并输出1，否则输出0；有效K线不足min_bars时保留NaN。"
        "数据：FactorData.qfq_high/qfq_low（缺失时回退raw_high/raw_low）日线面板。"
        "判断意义：顶分型确认代表短线上升结构出现转折信号，是缠论笔与卖点判定的基础事件。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("包含合并后的顶分型确认", binary=True, history_days=60),
)
def chan_top_fractal(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_top_fractal", data, params)


@register_factor_decorator(
    name="chan_bi_direction",
    display_name="缠论笔方向",
    description=(
        "定义：最近一笔已完成缠论笔的方向编码。"
        "计算：顶分型与底分型交替连接成笔，合并K线间距不足min_span=4时不成立；"
        "输出最近一笔确认后的方向，向上笔为1、向下笔为-1，尚无成笔时为NaN。"
        "数据：FactorData.qfq_high/qfq_low（缺失时回退raw_high/raw_low）日线面板。"
        "判断意义：方向为1表示当前处于向上笔，为-1表示向下笔，用于过滤顺/逆笔交易。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("最近已确认笔的方向", unit="-1/1", history_days=60),
)
def chan_bi_direction(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_bi_direction", data, params)


@register_factor_decorator(
    name="chan_buy_point",
    display_name="缠论买点类型",
    description=(
        "定义：当天确认的缠论一类、二类、三类买点类型编码。"
        "计算：向下笔出现MACD底背驰记为一买=1；一买后下一笔低点不破前低记为二买=2；"
        "中枢向上突破后回踩不回中枢上沿记为三买=3；当天无买点时为0，结构不足为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：数值越大并非越好，1/2/3分别对应背驰反转、回踩确认、强势突破后的三类介入位置。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("一二三类买点编码", unit="0/1/2/3", history_days=120),
)
def chan_buy_point(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_buy_point", data, params)


@register_factor_decorator(
    name="chan_sell_point",
    display_name="缠论卖点类型",
    description=(
        "定义：当天确认的缠论一类、二类、三类卖点类型编码。"
        "计算：向上笔出现MACD顶背驰记为一卖=1；一卖后下一笔高点不创新高记为二卖=2；"
        "中枢向下突破后反抽不回中枢下沿记为三卖=3；当天无卖点时为0，结构不足为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：1/2/3分别对应背驰见顶、反抽确认、破位反抽三类离场位置，用于风控与持仓处置。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("一二三类卖点编码", unit="0/1/2/3", history_days=120),
)
def chan_sell_point(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_sell_point", data, params)


@register_factor_decorator(
    name="chan_third_buy",
    display_name="缠论三买信号",
    description=(
        "定义：缠论三类买点的独立0/1事件因子，便于直接作为策略入场过滤条件。"
        "计算：最近中枢形成后出现向上笔突破中枢上沿，随后向下笔低点仍高于中枢上沿时，"
        "在该回踩笔确认日输出1，否则输出0；无中枢或无确认结构时为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：三买代表突破中枢后回踩不破的强势结构，常用于趋势跟随策略的入场筛选。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("中枢突破后回踩不回中枢的三买事件", binary=True, history_days=120),
)
def chan_third_buy(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_third_buy", data, params)


@register_factor_decorator(
    name="chan_zhongshu_position",
    display_name="缠论中枢位置",
    description=(
        "定义：收盘价相对最近一个已成立中枢中心的偏离程度。"
        "计算：连续三笔价格区间交集非空即中枢成立，中心取上下沿均值；"
        "输出(收盘价-中枢中心)/中枢中心，中枢成立前为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：正值表示价格位于中枢上方偏强、负值位于下方偏弱，绝对值可衡量离开中枢的幅度。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("收盘价相对最近中枢中心的偏离率", unit="比率", history_days=120),
)
def chan_zhongshu_position(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_zhongshu_position", data, params)


@register_factor_decorator(
    name="chan_bottom_divergence",
    display_name="缠论底背驰",
    description=(
        "定义：向下笔价格创新低但MACD绿柱面积缩小的底背驰确认事件。"
        "计算：比较相隔一笔的同向两段向下笔，后一笔低点更低且阴向MACD柱面积小于前一笔时，"
        "在后一笔确认日输出1，否则输出0；不足两段同向笔时为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：底背驰表明下跌动能衰减，是缠论一类买点的核心前置条件。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("价格新低但下跌MACD面积缩小", binary=True, history_days=120),
)
def chan_bottom_divergence(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_bottom_divergence", data, params)


@register_factor_decorator(
    name="chan_top_divergence",
    display_name="缠论顶背驰",
    description=(
        "定义：向上笔价格创新高但MACD红柱面积缩小的顶背驰确认事件。"
        "计算：比较相隔一笔的同向两段向上笔，后一笔高点更高且红向MACD柱面积小于前一笔时，"
        "在后一笔确认日输出1，否则输出0；不足两段同向笔时为NaN。"
        "数据：FactorData.qfq_high/qfq_low/qfq_close（缺失时回退raw系列）日线面板。"
        "判断意义：顶背驰表明上涨动能衰减，是缠论一类卖点与减仓的核心前置条件。"
    ),
    category="tech",
    params=_SHARED_PARAMS,
    preprocess=[],
    metadata=_meta("价格新高但上涨MACD面积缩小", binary=True, history_days=120),
)
def chan_top_divergence(data: FactorData, params: dict[str, Any]) -> pd.DataFrame:
    return _factor_output("chan_top_divergence", data, params)
