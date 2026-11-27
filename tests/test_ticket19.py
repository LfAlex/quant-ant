"""票 19 测试：300 等权锚点回测（可信 gate）与成分快照存储。"""

from __future__ import annotations

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from quant.backtest import (
    AnchorBacktest,
    AnchorConfig,
    AnchorGateError,
    run_anchor,
)
from quant.backtest.anchor import AnchorResult
from quant.data.index_members import (
    CSI300,
    MEMBER_COLUMNS,
    list_member_snapshots,
    load_index_daily,
    load_member_snapshot,
    load_members,
    load_members_asof,
    normalize_member_snapshot,
    store_index_daily,
    store_member_snapshot,
)

# ---- 合成数据 ----


def _trading_days(start: str = "2024-01-01", end: str = "2024-06-28") -> pd.DatetimeIndex:
    return pd.bdate_range(start, end)


def _make_benchmark(days: pd.DatetimeIndex, seed: int = 7) -> pd.Series:
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.0004, 0.008, len(days))
    return pd.Series(3000.0 * np.cumprod(1.0 + returns), index=days, name="000300.SH")


def _make_bars(
    symbols: list[str],
    benchmark: pd.Series,
    *,
    noise: float = 0.0005,
    seed: int = 11,
) -> pd.DataFrame:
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
    snap_dates: list[pd.Timestamp] | None = None,
    per_month: list[list[str]] | None = None,
) -> pd.DataFrame:
    firsts = _month_first_days(days)
    dates = snap_dates or [first - timedelta(days=1) for first in firsts]
    rows = []
    for i, (_first, snap) in enumerate(zip(firsts, dates, strict=True)):
        universe = per_month[i] if per_month is not None else symbols
        for symbol in universe:
            rows.append(
                {
                    "index_code": CSI300,
                    "snap_date": snap,
                    "symbol": symbol,
                    "name": symbol,
                    "weight": None,
                    "source": "test",
                    "fetched_at": pd.Timestamp("2024-01-01", tz="UTC"),
                }
            )
    return pd.DataFrame(rows)


def _config(
    start: date = date(2024, 1, 1), end: date = date(2024, 6, 28), **overrides
) -> AnchorConfig:
    params = {
        "start": start,
        "end": end,
        "expected_size": None,
        "initial_cash": 1_000_000.0,
    }
    params.update(overrides)
    return AnchorConfig(**params)


def _run(
    bars: pd.DataFrame,
    members: pd.DataFrame,
    benchmark: pd.Series | pd.DataFrame,
    **overrides,
) -> AnchorResult:
    return AnchorBacktest(_config(**overrides)).run(bars, members, benchmark)


# ---- 成分快照存储 ----


def test_member_snapshot_roundtrip_with_source_and_date(tmp_path):
    raw = pd.DataFrame(
        {
            "成分券代码": ["600000", "000001"],
            "成分券名称": ["浦发银行", "平安银行"],
            "权重": [1.2, 0.8],
            "日期": ["20240102", "20240102"],
        }
    )
    path = store_member_snapshot(
        tmp_path,
        raw,
        index_code=CSI300,
        snap_date=date(2024, 1, 2),
        source="akshare:csindex",
        fetched_at=pd.Timestamp("2024-01-03", tz="Asia/Shanghai"),
    )
    assert path == tmp_path / "snapshots" / "csi300_members_2024-01-02.parquet"
    assert path.exists()

    table = pq.read_table(path)
    assert table.schema.metadata[b"source"] == b"akshare:csindex"
    assert table.schema.metadata[b"snap_date"] == b"2024-01-02"
    assert table.schema.metadata[b"row_count"] == b"2"

    loaded = load_member_snapshot(tmp_path, date(2024, 1, 2))
    assert loaded is not None
    assert list(loaded.columns) == MEMBER_COLUMNS
    assert set(loaded["symbol"]) == {"000001.SZ", "600000.SH"}
    assert set(loaded["source"]) == {"akshare:csindex"}
    assert set(loaded["snap_date"]) == {date(2024, 1, 2)}
    assert set(loaded["weight"]) == {1.2, 0.8}

    raw_feb = pd.DataFrame(
        {
            "成分券代码": ["600000", "000001", "300750"],
            "成分券名称": ["浦发银行", "平安银行", "宁德时代"],
            "日期": ["20240201", "20240201", "20240201"],
        }
    )
    store_member_snapshot(tmp_path, raw_feb, snap_date=date(2024, 2, 1), source="akshare:csindex")
    assert list_member_snapshots(tmp_path) == [date(2024, 1, 2), date(2024, 2, 1)]

    assert load_members_asof(tmp_path, date(2023, 12, 31)) is None
    jan = load_members_asof(tmp_path, date(2024, 1, 15))
    assert jan is not None and jan[0] == date(2024, 1, 2) and len(jan[1]) == 2
    feb = load_members_asof(tmp_path, date(2024, 2, 1))
    assert feb is not None and feb[0] == date(2024, 2, 1) and len(feb[1]) == 3

    all_members = load_members(tmp_path)
    assert len(all_members) == 5
    assert set(all_members["snap_date"]) == {date(2024, 1, 2), date(2024, 2, 1)}


def test_member_snapshot_validation(tmp_path):
    raw_no_date = pd.DataFrame({"成分券代码": ["600000"], "成分券名称": ["浦发银行"]})
    with pytest.raises(ValueError, match="日期"):
        normalize_member_snapshot(raw_no_date, source="akshare:csindex")

    with pytest.raises(ValueError, match="来源"):
        store_member_snapshot(tmp_path, raw_no_date, snap_date=date(2024, 1, 2), source=None)

    raw_two_dates = pd.DataFrame(
        {
            "成分券代码": ["600000", "000001"],
            "日期": ["20240102", "20240201"],
        }
    )
    with pytest.raises(ValueError, match="一个日期"):
        normalize_member_snapshot(raw_two_dates, source="akshare:csindex")

    raw_bad_code = pd.DataFrame({"成分券代码": ["ABCDEF"], "日期": ["20240102"]})
    with pytest.raises(ValueError, match="无法识别"):
        normalize_member_snapshot(
            raw_bad_code, snap_date=date(2024, 1, 2), source="akshare:csindex"
        )


def test_index_daily_roundtrip_keeps_source_and_date(tmp_path):
    raw = pd.DataFrame(
        {
            "日期": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "收盘": [3000.0, 3012.5, 3005.0],
            "开盘": [2990.0, 3001.0, 3013.0],
        }
    )
    path = store_index_daily(tmp_path, CSI300, raw, source="akshare:eastmoney")
    assert path == tmp_path / "snapshots" / "index_daily_000300.SH.parquet"
    table = pq.read_table(path)
    assert table.schema.metadata[b"index_code"] == CSI300.encode()
    assert table.schema.metadata[b"source"] == b"akshare:eastmoney"

    loaded = load_index_daily(tmp_path, CSI300)
    assert loaded is not None
    assert list(loaded["trade_date"]) == [
        date(2024, 1, 2),
        date(2024, 1, 3),
        date(2024, 1, 4),
    ]
    assert list(loaded["close"]) == [3000.0, 3012.5, 3005.0]
    assert set(loaded["source"]) == {"akshare:eastmoney"}
    assert loaded["volume"].isna().all()
    assert load_index_daily(tmp_path, "000905.SH") is None


# ---- 锚点回测 ----


def test_monthly_rebalance_next_open_equal_weight_zero_fee():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    result = _run(bars, members, benchmark)

    firsts = _month_first_days(days)
    assert [r.signal_date for r in result.rebalances] == [first.date() for first in firsts]
    for record in result.rebalances:
        assert record.fill_date is not None
        assert record.fill_date > record.signal_date
        assert record.n_targets == len(symbols)
        assert record.n_blocked == 0
        assert record.weight_error < 1e-9

    first_fill = days[days.get_loc(firsts[0]) + 1]
    first_trades = [t for t in result.trades if t.fill_date == first_fill.date()]
    assert len(first_trades) == len(symbols)
    assert all(t.side == "buy" for t in first_trades)
    assert all(t.fee == 0.0 for t in first_trades)
    assert all(t.target_weight == pytest.approx(1.0 / len(symbols)) for t in first_trades)
    assert sum(t.notional for t in first_trades) == pytest.approx(1_000_000.0)

    open_map = bars.set_index(["trade_date", "symbol"])["open"]
    close_map = bars.set_index(["trade_date", "symbol"])["close"]
    for trade in first_trades:
        expected_open = float(open_map.loc[(first_fill, trade.symbol)])
        assert trade.price == pytest.approx(expected_open)
    manual_nav = sum(
        trade.quantity * float(close_map.loc[(first_fill, trade.symbol)]) for trade in first_trades
    )
    assert result.nav.loc[first_fill] == pytest.approx(manual_nav, rel=1e-9)
    assert result.total_fees == 0.0

    second_fill = days[days.get_loc(firsts[1]) + 1]
    second_trades = [t for t in result.trades if t.fill_date == second_fill.date()]
    assert {t.symbol for t in second_trades} == set(symbols)
    assert {t.side for t in second_trades} == {"buy", "sell"}


def test_anchor_correlation_gate_passes_on_clean_data():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    result = _run(bars, members, benchmark)

    assert result.correlation > 0.95
    assert result.passed
    result.assert_gate()
    assert result.diagnostics.primary_suspect is None
    assert all(component.score < 1e-6 for component in result.diagnostics.components.values())

    payload = result.to_dict()
    assert payload["passed"] is True
    assert payload["diagnostics"]["primary_suspect"] is None
    assert payload["config"]["benchmark"] == "000300.SH"
    assert "通过" in result.diagnostics.summary()
    assert json.loads(result.to_json())["correlation"] == pytest.approx(result.correlation)


def test_anchor_gate_raises_and_blames_data_when_snapshots_missing():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    empty = pd.DataFrame(columns=MEMBER_COLUMNS)

    result = _run(bars, empty, benchmark)

    assert result.correlation == 0.0
    assert not result.passed
    with pytest.raises(AnchorGateError) as excinfo:
        result.assert_gate()
    assert excinfo.value.result is result
    assert "数据" in str(excinfo.value)
    assert result.diagnostics.primary_suspect == "data"
    data = result.diagnostics.components["data"]
    assert data.score == pytest.approx(1.0)
    assert any("成分快照" in finding for finding in data.findings)
    assert result.diagnostics.components["matching"].score < 1e-6


def test_adjustment_error_diagnostics_identify_adjust():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    bad = bars.copy()
    for symbol, first_cut, second_cut in (
        ("600002.SH", 20, 50),
        ("600004.SH", 30, 70),
    ):
        rows = bad.index[bad["symbol"] == symbol]
        bad.loc[rows[first_cut:], ["open", "close", "pre_close"]] *= 0.5
        bad.loc[rows[second_cut:], ["open", "close", "pre_close"]] *= 0.6

    result = _run(bad, members, benchmark)

    assert not result.passed
    assert result.diagnostics.primary_suspect == "adjust"
    adjust = result.diagnostics.components["adjust"]
    assert adjust.score >= 0.9
    assert adjust.metrics["extreme_return_count"] >= 2
    assert adjust.score > result.diagnostics.components["data"].score
    assert adjust.score > result.diagnostics.components["matching"].score
    assert any("复权" in finding for finding in adjust.findings)
    with pytest.raises(AnchorGateError, match="主嫌疑：复权"):
        result.assert_gate()


def test_matching_error_diagnostics_identify_matching():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    firsts = _month_first_days(days)
    fill_days = [days[days.get_loc(first) + 1] for first in firsts]
    suspended = bars.copy()
    suspended.loc[suspended["trade_date"].isin(fill_days), "is_suspended"] = True

    result = _run(suspended, members, benchmark)

    assert not result.passed
    assert result.diagnostics.primary_suspect == "matching"
    matching = result.diagnostics.components["matching"]
    assert matching.score == pytest.approx(1.0)
    assert matching.metrics["blocked_order_ratio"] == pytest.approx(1.0)
    assert matching.metrics["weight_error_max"] == pytest.approx(1.0 / len(symbols))
    assert any("停牌" in finding for finding in matching.findings)
    assert all(trade.fee == 0.0 for trade in result.trades)
    with pytest.raises(AnchorGateError, match="主嫌疑：撮合"):
        result.assert_gate()


def test_missing_member_prices_flagged_as_data_even_if_gate_passes():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    partial = bars[~bars["symbol"].isin(symbols[:3])]
    result = _run(partial, members, benchmark)

    data = result.diagnostics.components["data"]
    assert data.score == pytest.approx(1.0)
    assert data.metrics["missing_member_price_ratio"] == pytest.approx(0.5)
    assert any("缺失" in finding for finding in data.findings)


def test_membership_asof_does_not_use_future_snapshot():
    days = _trading_days("2024-01-01", "2024-02-10")
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    extra = "600007.SH"
    bars = _make_bars([*symbols, extra], benchmark)

    firsts = _month_first_days(days)
    members = _make_members(
        days,
        symbols,
        snap_dates=[firsts[0] - timedelta(days=1), pd.Timestamp("2024-02-15")],
        per_month=[symbols, [extra]],
    )

    result = _run(
        bars,
        members,
        benchmark,
        end=date(2024, 2, 10),
    )

    feb_rebalance = [r for r in result.rebalances if r.signal_date == date(2024, 2, 1)]
    assert len(feb_rebalance) == 1
    assert feb_rebalance[0].n_members == len(symbols)
    assert extra not in {trade.symbol for trade in result.trades}


def test_anchor_accepts_date_column_and_benchmark_dataframe():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark).rename(columns={"trade_date": "date"})
    members = _make_members(days, symbols)
    bench_df = pd.DataFrame({"trade_date": benchmark.index, "close": benchmark.to_numpy()})

    result = _run(bars, members, bench_df)

    assert result.correlation > 0.95
    assert len(result.nav) == len(benchmark)


def test_run_anchor_helper_and_config_validation():
    days = _trading_days()
    benchmark = _make_benchmark(days)
    symbols = [f"60000{i}.SH" for i in range(1, 7)]
    bars = _make_bars(symbols, benchmark)
    members = _make_members(days, symbols)

    result = run_anchor(
        bars,
        members,
        benchmark,
        start=date(2024, 1, 1),
        end=date(2024, 6, 28),
        expected_size=None,
    )
    assert result.passed

    with pytest.raises(ValueError, match="晚于"):
        AnchorConfig(start=date(2024, 2, 1), end=date(2024, 1, 1))
    with pytest.raises(ValueError, match="correlation_threshold"):
        AnchorConfig(start=date(2024, 1, 1), end=date(2024, 2, 1), correlation_threshold=0.0)
    with pytest.raises(ValueError, match="initial_cash"):
        AnchorConfig(start=date(2024, 1, 1), end=date(2024, 2, 1), initial_cash=0)
