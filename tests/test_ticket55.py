"""票 55 测试：锚点权重口径对照组 + 复权启发式降级。

覆盖：
- `weighting="snapshot"` 用成分权重下单（自带权重 / 外部权重 / 最近期错期）
- 权重覆盖率门禁失败关闭、完全无权重失败关闭
- 无权的可交易成分目标权重为 0 且计入 `n_unweighted`
- 流通市值权重代理：快照内归一、无权成分只进体检、换手率跨源量纲不一致时标记不可比
- 「个股-指数日收益中位相关性」不再进入复权嫌疑评分，只作提示
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from quant.backtest.anchor import AnchorBacktest, AnchorConfig, _prepare_weights, run_anchor
from quant.data.index_weights import derive_float_cap_weights, mixed_unit_snapshots

SYMBOLS = [f"60000{i}.SH" for i in range(1, 7)]


def _trading_days() -> pd.DatetimeIndex:
    return pd.bdate_range("2024-01-01", "2024-06-28")


def _make_benchmark(days: pd.DatetimeIndex, seed: int = 7) -> pd.Series:
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.0004, 0.008, len(days))
    return pd.Series(3000.0 * np.cumprod(1.0 + returns), index=days, name="000300.SH")


def _make_bars(
    symbols: list[str], benchmark: pd.Series, *, noise: float = 0.0005, seed: int = 11
) -> pd.DataFrame:
    """个股收益 = 基准收益 + 独立噪声；noise 越大，个股与基准的相关性越低。"""
    days = benchmark.index
    bench_ret = benchmark.pct_change(fill_method=None).fillna(0.0).to_numpy()
    rng = np.random.default_rng(seed)
    records = []
    for offset, symbol in enumerate(symbols):
        returns = bench_ret + rng.normal(0.0, noise, len(days))
        close = (20.0 + offset) * np.cumprod(1.0 + returns)
        prev = np.concatenate([[close[0] / (1.0 + returns[0])], close[:-1]])
        open_ = prev * (1.0 + returns * 0.4)
        for i, day in enumerate(days):
            records.append(
                {
                    "trade_date": day,
                    "symbol": symbol,
                    "open": float(open_[i]),
                    "close": float(close[i]),
                    "pre_close": float(prev[i]),
                    "volume": 1_000_000,
                    "is_suspended": False,
                }
            )
    return pd.DataFrame(records)


def _month_first_days(days: pd.DatetimeIndex) -> list[pd.Timestamp]:
    series = days.to_series()
    return list(series.groupby(days.to_period("M")).min())


def _make_members(
    days: pd.DatetimeIndex,
    symbols: list[str],
    *,
    weights: dict[str, float] | None = None,
    lag_days: int = 1,
) -> pd.DataFrame:
    rows = []
    for first in _month_first_days(days):
        for symbol in symbols:
            rows.append(
                {
                    "index_code": "000300.SH",
                    "snap_date": first - timedelta(days=lag_days),
                    "symbol": symbol,
                    "name": symbol,
                    "weight": None if weights is None else weights.get(symbol),
                    "source": "test",
                    "fetched_at": pd.Timestamp("2024-01-01", tz="UTC"),
                }
            )
    return pd.DataFrame(rows)


def _make_weights(
    days: pd.DatetimeIndex, weights: dict[str, float], *, lag_days: int = 1
) -> pd.DataFrame:
    rows = []
    for first in _month_first_days(days):
        for symbol, weight in weights.items():
            rows.append(
                {
                    "snap_date": first - timedelta(days=lag_days),
                    "symbol": symbol,
                    "weight": weight,
                }
            )
    return pd.DataFrame(rows)


def _config(**overrides) -> AnchorConfig:
    params = {
        "start": date(2024, 1, 1),
        "end": date(2024, 6, 28),
        "expected_size": None,
        "initial_cash": 1_000_000.0,
    }
    params.update(overrides)
    return AnchorConfig(**params)


def _first_fill_trades(result) -> list:
    fill = result.rebalances[0].fill_date
    return [t for t in result.trades if t.fill_date == fill]


# ---- 权重口径对照组 ----


def test_snapshot_weighting_uses_snapshot_own_weights():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    weights = {
        "600001.SH": 30.0,
        "600002.SH": 25.0,
        "600003.SH": 15.0,
        "600004.SH": 10.0,
        "600005.SH": 10.0,
        "600006.SH": 10.0,
    }
    members = _make_members(days, SYMBOLS, weights=weights)

    result = AnchorBacktest(_config(weighting="snapshot")).run(bars, members, benchmark)

    trades = _first_fill_trades(result)
    by_symbol = {t.symbol: t.target_weight for t in trades}
    assert by_symbol["600001.SH"] == pytest.approx(0.3)
    assert by_symbol["600002.SH"] == pytest.approx(0.25)
    assert by_symbol["600006.SH"] == pytest.approx(0.1)
    assert result.rebalances[0].n_unweighted == 0
    assert sum(t.notional for t in trades) == pytest.approx(1_000_000.0, rel=1e-6)


def test_equal_weighting_is_unaffected_by_supplied_weights():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)
    weights = {symbol: (1.0 if index == 0 else 0.0) for index, symbol in enumerate(SYMBOLS)}

    result = run_anchor(
        bars,
        members,
        benchmark,
        start=date(2024, 1, 1),
        end=date(2024, 6, 28),
        weighting="equal",
        weights=_make_weights(days, weights),
    )

    trades = _first_fill_trades(result)
    assert len(trades) == len(SYMBOLS)
    assert all(t.target_weight == pytest.approx(1.0 / len(SYMBOLS)) for t in trades)


def test_snapshot_weighting_falls_back_to_external_weights():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)
    external = {symbol: 1.0 for symbol in SYMBOLS}
    external["600001.SH"] = 5.0

    result = run_anchor(
        bars,
        members,
        benchmark,
        start=date(2024, 1, 1),
        end=date(2024, 6, 28),
        weighting="snapshot",
        weights=_make_weights(days, external),
    )

    trades = _first_fill_trades(result)
    assert {t.symbol for t in trades} == set(SYMBOLS)
    by_symbol = {t.symbol: t.target_weight for t in trades}
    assert by_symbol["600001.SH"] == pytest.approx(5.0 / 10.0)
    assert by_symbol["600002.SH"] == pytest.approx(1.0 / 10.0)
    assert any("权重口径 snapshot" in note for note in result.diagnostics.notes)


def test_snapshot_weighting_uses_nearest_external_period_and_reports_staleness():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)
    firsts = _month_first_days(days)
    # 只给最新一期权重，历史快照必须靠「最近可得」近似，并把错期天数报出来
    latest = firsts[-1] - timedelta(days=1)
    weights = pd.DataFrame(
        [{"snap_date": latest, "symbol": s, "weight": 1.0 / len(SYMBOLS)} for s in SYMBOLS]
    )

    result = run_anchor(
        bars,
        members,
        benchmark,
        start=date(2024, 1, 1),
        end=date(2024, 6, 28),
        weighting="snapshot",
        weights=weights,
    )

    stale = [note for note in result.diagnostics.notes if "最大错期" in note]
    assert stale, result.diagnostics.notes
    assert "0 天" not in stale[0]


def test_snapshot_weighting_without_any_weight_fails_closed():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)

    with pytest.raises(ValueError, match="需要成分权重"):
        AnchorBacktest(_config(weighting="snapshot")).run(bars, members, benchmark)


def test_snapshot_weighting_below_coverage_gate_fails_closed():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)

    with pytest.raises(ValueError, match="权重覆盖"):
        AnchorBacktest(_config(weighting="snapshot", min_weight_coverage=0.99)).run(
            bars, members, benchmark, weights=_make_weights(days, {SYMBOLS[0]: 1.0})
        )


def test_snapshot_weighting_drops_members_without_weight_when_coverage_ok():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)
    firsts = _month_first_days(days)
    covered = {symbol: 1.0 for symbol in SYMBOLS[:5]}
    weight_rows = pd.concat(
        [
            _make_weights(pd.DatetimeIndex([firsts[0]]), {symbol: 1.0 for symbol in SYMBOLS}),
            _make_weights(pd.DatetimeIndex(firsts[1:]), covered),
        ],
        ignore_index=True,
    )

    result = AnchorBacktest(_config(weighting="snapshot", min_weight_coverage=0.8)).run(
        bars, members, benchmark, weights=weight_rows
    )

    first_trades = {t.symbol: t.target_weight for t in _first_fill_trades(result)}
    assert set(first_trades) == set(SYMBOLS)
    second = result.rebalances[1]
    assert second.n_unweighted == 1
    second_trades = {
        t.symbol: (t.side, t.target_weight)
        for t in result.trades
        if t.fill_date == second.fill_date
    }
    assert second_trades[SYMBOLS[-1]][0] == "sell"
    assert second_trades[SYMBOLS[-1]][1] == pytest.approx(0.0)
    assert second_trades[SYMBOLS[0]][1] == pytest.approx(0.2)


def test_prepare_weights_accepts_date_column_and_drops_non_positive():
    frame = pd.DataFrame(
        [
            {"date": date(2024, 1, 31), "symbol": "600001.SH", "weight": 0.5},
            {"date": date(2024, 1, 31), "symbol": "600002.SH", "weight": 0.0},
            {"date": date(2024, 1, 31), "symbol": "600003.SH", "weight": np.nan},
        ]
    )
    out = _prepare_weights(frame)
    assert list(out.columns) == ["snap_date", "symbol", "weight"]
    assert list(out["symbol"]) == ["600001.SH"]
    assert out["snap_date"].dtype.kind == "M"


def test_prepare_weights_rejects_missing_columns():
    with pytest.raises(ValueError, match="缺少列"):
        _prepare_weights(pd.DataFrame([{"symbol": "600001.SH", "weight": 1.0}]))


# ---- 复权启发式降级（票 55 验收 4）----


def test_low_symbol_benchmark_correlation_is_note_not_adjust_suspect():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"6000{i}.SH" for i in range(1, 11)]
    bars = _make_bars(symbols, benchmark, noise=0.015)
    members = _make_members(days, symbols)

    result = AnchorBacktest(_config()).run(bars, members, benchmark)

    adjust = result.diagnostics.components["adjust"]
    median_corr = adjust.metrics["median_symbol_benchmark_corr"]
    assert median_corr is not None and median_corr < 0.7
    assert adjust.score == pytest.approx(0.0)
    assert not any("中位相关性" in finding for finding in adjust.findings)
    assert any("中位相关性" in note for note in result.diagnostics.notes)


def test_real_adjustment_break_still_scores_as_adjust():
    """降级后仍要能抓到真复权缺陷：越过涨跌停硬边界的跳变照旧计分。"""
    days = _trading_days()
    benchmark = _make_benchmark(days)
    bars = _make_bars(SYMBOLS, benchmark)
    members = _make_members(days, SYMBOLS)

    bad = bars.copy()
    for symbol in ("600002.SH", "600004.SH"):
        rows = bad.index[bad["symbol"] == symbol]
        bad.loc[rows[20:], ["open", "close", "pre_close"]] *= 0.5

    result = AnchorBacktest(_config()).run(bad, members, benchmark)

    adjust = result.diagnostics.components["adjust"]
    assert adjust.metrics["extreme_return_count"] >= 2
    assert adjust.score > 0.0
    assert any("疑似未复权" in finding for finding in adjust.findings)


# ---- 流通市值权重代理（票 55 验收 2 的 CLI 侧）----


def _weight_bars(rows: list[dict]) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame["date"] = pd.to_datetime(frame["date"])
    return frame


def _snap(days: list[date], symbols: list[str], weight: float | None = None) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"snap_date": snap, "symbol": symbol, "weight": weight}
            for snap in days
            for symbol in symbols
        ]
    )


def test_derived_weights_normalize_inside_each_snapshot():
    snaps = [date(2025, 1, 27), date(2025, 2, 24)]
    bars = _weight_bars(
        [
            # 市值 ∝ amount / turnover_rate：A=100/0.01=1e4，B=100/0.02=5e3
            {
                "date": date(2025, 1, 24),
                "symbol": "600001.SH",
                "amount": 100.0,
                "turnover_rate": 0.01,
            },
            {
                "date": date(2025, 1, 24),
                "symbol": "000002.SZ",
                "amount": 100.0,
                "turnover_rate": 0.02,
            },
            {
                "date": date(2025, 2, 20),
                "symbol": "600001.SH",
                "amount": 300.0,
                "turnover_rate": 0.01,
            },
            {
                "date": date(2025, 2, 20),
                "symbol": "000002.SZ",
                "amount": 100.0,
                "turnover_rate": 0.02,
            },
        ]
    )
    members = _snap(snaps, ["600001.SH", "000002.SZ"])

    weights, audit = derive_float_cap_weights(bars, members)

    first = weights[weights["snap_date"] == date(2025, 1, 27)].set_index("symbol")["weight"]
    assert first.sum() == pytest.approx(1.0)
    assert first["600001.SH"] == pytest.approx(2 / 3)
    assert first["000002.SZ"] == pytest.approx(1 / 3)
    second = weights[weights["snap_date"] == date(2025, 2, 24)].set_index("symbol")["weight"]
    assert second["600001.SH"] == pytest.approx(6 / 7)
    assert len(audit) == 2
    assert list(audit["coverage"]) == [1.0, 1.0]


def test_derived_weights_skip_members_without_price_in_lookback():
    bars = _weight_bars(
        [
            {
                "date": date(2025, 1, 24),
                "symbol": "600001.SH",
                "amount": 100.0,
                "turnover_rate": 0.01,
            },
            {
                "date": date(2025, 1, 24),
                "symbol": "000002.SZ",
                "amount": 100.0,
                "turnover_rate": 0.02,
            },
            # 600003 只在回看窗口之外有行情 ⇒ 不进权重表
            {
                "date": date(2024, 12, 1),
                "symbol": "600003.SH",
                "amount": 100.0,
                "turnover_rate": 0.02,
            },
        ]
    )
    members = _snap([date(2025, 1, 27)], ["600001.SH", "000002.SZ", "600003.SH"])

    weights, audit = derive_float_cap_weights(bars, members, lookback_days=20)

    assert list(weights["symbol"]) == ["000002.SZ", "600001.SH"]
    assert weights["weight"].sum() == pytest.approx(1.0)
    assert audit.iloc[0]["n_members"] == 3
    assert audit.iloc[0]["n_covered"] == 2
    assert audit.iloc[0]["coverage"] == pytest.approx(2 / 3)


def test_audit_flags_cross_source_turnover_unit_mismatch():
    """akshare 记比率、baostock 曾记百分数（票 56）：同快照混用两口径时市值代理不可比。"""
    bars = _weight_bars(
        [
            {
                "date": date(2025, 1, 24),
                "symbol": "600001.SH",
                "amount": 100.0,
                "turnover_rate": 0.01,
                "source": "akshare",
            },
            {
                "date": date(2025, 1, 24),
                "symbol": "000002.SZ",
                "amount": 100.0,
                "turnover_rate": 1.0,  # 同一活跃度写成百分数 ⇒ 100 倍
                "source": "baostock",
            },
        ]
    )
    members = _snap([date(2025, 1, 27)], ["600001.SH", "000002.SZ"])

    _, audit = derive_float_cap_weights(bars, members)

    assert audit.iloc[0]["turnover_scale_flag"] == "mixed"
    assert mixed_unit_snapshots(audit) == 1


def test_audit_marks_single_source_snapshots_as_comparable():
    bars = _weight_bars(
        [
            {
                "date": date(2025, 1, 24),
                "symbol": "600001.SH",
                "amount": 100.0,
                "turnover_rate": 0.01,
                "source": "akshare",
            },
            {
                "date": date(2025, 1, 24),
                "symbol": "000002.SZ",
                "amount": 100.0,
                "turnover_rate": 0.02,
                "source": "akshare",
            },
        ]
    )
    members = _snap([date(2025, 1, 27)], ["600001.SH", "000002.SZ"])

    _, audit = derive_float_cap_weights(bars, members)

    assert audit.iloc[0]["turnover_scale_flag"] == "single_source"
    assert mixed_unit_snapshots(audit) == 0
