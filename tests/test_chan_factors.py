"""缠论因子：包含合并、分型/笔、中枢、背驰、买卖点与无未来函数校验。"""

from __future__ import annotations

import numpy as np

from quant.factor.bootstrap import discover_factor_specs
from quant.factor.factors.chan import (
    ALL_FACTORS,
    _build_bis,
    _detect_buy_sell_points,
    _detect_divergences,
    _detect_fractals,
    _detect_third_points,
    _detect_zhongshu,
    _merge_bars,
    analyze_series,
)

PARAMS = {"min_span": 2, "min_bars": 5}


def _zigzag_bars() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    high = np.array([10.0, 11.0, 9.5, 12.0, 13.0, 11.5, 10.0, 12.0, 14.0, 13.0, 15.5])
    low = np.array([9.0, 9.5, 8.0, 10.0, 11.0, 9.5, 8.5, 10.5, 12.0, 11.0, 13.0])
    close = (high + low) / 2
    return high, low, close


def test_merge_bars_eliminates_containment_and_keeps_extremes() -> None:
    # 第 2 根被第 1 根包含；向上方向合并后取高高、低高
    merged = _merge_bars(np.array([10.0, 9.8, 15.0]), np.array([9.0, 9.2, 12.0]))
    assert len(merged) == 2
    assert merged[0][2] == 10.0
    assert merged[0][3] == 9.2


def test_fractals_become_confirmed_after_right_bar_is_final() -> None:
    high, low, _ = _zigzag_bars()
    fractals = _detect_fractals(_merge_bars(high, low))
    assert [(item["type"], item["confirm_pos"]) for item in fractals] == [
        (1, 3),
        (-1, 4),
        (1, 6),
        (-1, 8),
        (1, 10),
    ]


def test_bi_alternates_and_respects_min_span() -> None:
    high, low, _ = _zigzag_bars()
    bis = _build_bis(_detect_fractals(_merge_bars(high, low)), min_span=2)
    assert [bi["dir"] for bi in bis] == [-1, 1]
    assert bis[0]["end_orig"] == 8  # 底分型在第 8 根确认
    assert bis[1]["end_orig"] == 10


def test_zhongshu_requires_overlap_of_three_bis() -> None:
    bis = [
        {"dir": 1, "high": 12.0, "low": 9.0, "end_orig": 10, "end_price": 12.0},
        {"dir": -1, "high": 12.0, "low": 10.0, "end_orig": 20, "end_price": 10.0},
        {"dir": 1, "high": 11.5, "low": 10.5, "end_orig": 30, "end_price": 11.5},
        {"dir": -1, "high": 14.0, "low": 13.0, "end_orig": 40, "end_price": 13.0},
    ]
    zones = _detect_zhongshu(bis)
    assert len(zones) == 1
    assert zones[0]["high"] == 11.5
    assert zones[0]["low"] == 10.5
    assert zones[0]["formed_orig"] == 30


def test_third_buy_requires_pullback_above_zone() -> None:
    zone = {"high": 11.0, "low": 9.0, "mid": 10.0, "formed_orig": 20, "start_index": -3}
    breaking = [
        {"dir": 1, "high": 13.0, "low": 11.5, "end_orig": 30, "end_price": 13.0},
        {"dir": -1, "high": 13.0, "low": 11.6, "end_orig": 40, "end_price": 11.6},
    ]
    assert _detect_third_points(breaking, [zone], "buy") == [{"orig": 40, "side": "buy"}]

    falling_back = [
        {"dir": 1, "high": 13.0, "low": 11.5, "end_orig": 30, "end_price": 13.0},
        {"dir": -1, "high": 13.0, "low": 9.5, "end_orig": 40, "end_price": 9.5},
    ]
    assert _detect_third_points(falling_back, [zone], "buy") == []


def test_divergence_requires_new_extreme_with_smaller_area() -> None:
    bis = [
        {"dir": -1, "high": 12.0, "low": 10.0, "end_orig": 10, "end_price": 10.0},
        {"dir": 1, "high": 12.5, "low": 10.5, "end_orig": 20, "end_price": 12.5},
        {"dir": -1, "high": 12.5, "low": 9.0, "end_orig": 30, "end_price": 9.0},
    ]
    events = _detect_divergences(bis, [5.0, 4.0, 2.0])
    assert events == [{"orig": 30, "side": "bottom"}]
    assert _detect_divergences(bis, [2.0, 4.0, 5.0]) == []


def test_buy_points_sequence_buy1_then_buy2() -> None:
    bis = [
        {"dir": -1, "high": 12.0, "low": 10.0, "end_orig": 10, "end_price": 10.0},
        {"dir": 1, "high": 12.0, "low": 10.0, "end_orig": 20, "end_price": 12.0},
        {"dir": -1, "high": 12.0, "low": 9.0, "end_orig": 30, "end_price": 9.0},
        {"dir": 1, "high": 11.0, "low": 9.0, "end_orig": 40, "end_price": 11.0},
        {"dir": -1, "high": 11.0, "low": 9.5, "end_orig": 50, "end_price": 9.5},
    ]
    divergences = [{"orig": 30, "side": "bottom"}]
    points = _detect_buy_sell_points(bis, divergences, [])
    assert points[30]["buy"] == 1
    assert points[50]["buy"] == 2


def test_analyze_series_outputs_events_and_direction() -> None:
    high, low, close = _zigzag_bars()
    result = analyze_series(high, low, close, PARAMS)
    assert result["chan_top_fractal"][3] == 1.0
    assert result["chan_bottom_fractal"][4] == 1.0
    assert result["chan_top_fractal"][6] == 1.0
    assert result["chan_bottom_fractal"][8] == 1.0
    # 最后一笔尚未收口，方向要到下一个反向分型确认（第 10 根）才可知
    assert np.isnan(result["chan_bi_direction"][9])
    assert result["chan_bi_direction"][10] == -1.0


def test_analyze_series_has_no_lookahead() -> None:
    rng = np.random.default_rng(7)
    steps = rng.choice([-1.0, 0.0, 1.0], size=120)
    close = 10.0 + np.cumsum(steps)
    high = close + 0.6
    low = close - 0.6
    full = analyze_series(high, low, close, {"min_span": 2, "min_bars": 20})
    for day in range(25, len(close), 7):
        truncated = analyze_series(
            high[: day + 1], low[: day + 1], close[: day + 1], {"min_span": 2, "min_bars": 20}
        )
        for name in ALL_FACTORS:
            a, b = full[name][day], truncated[name][day]
            assert (np.isnan(a) and np.isnan(b)) or a == b, (name, day, a, b)


def test_factor_specs_are_discoverable_with_descriptions() -> None:
    specs = {spec.name: spec for spec in discover_factor_specs()}
    for name in ALL_FACTORS:
        assert name in specs
        spec = specs[name]
        assert spec.category == "tech"
        assert spec.display_name
        assert len(spec.description) > 60
        assert spec.func_name.startswith("quant.factor.factors.chan.")
