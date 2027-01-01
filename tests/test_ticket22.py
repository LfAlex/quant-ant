"""票 22 测试：事后胜率追踪（详细设计 §12）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.backtest.hit_tracking import (
    HIT_COLUMNS,
    HitTrackingSettings,
    backfill_hit_tracking,
    compute_hit_tracking,
    hit_rate_summary,
    hit_rate_timeseries,
    hit_tracking_path,
    load_hit_tracking,
    store_hit_tracking,
    update_signal_hits,
)
from quant.data.index_members import store_index_daily
from quant.data.store import store_daily
from quant.strategy.store import get_signal_hits

CALENDAR = [d.date() for d in pd.bdate_range("2024-01-02", periods=40)]
T0 = CALENDAR[5]


def make_benchmark(
    dates: list[date] | None = None,
    *,
    open_price: float = 1000.0,
    close_price: float = 1000.0,
) -> pd.DataFrame:
    days = CALENDAR if dates is None else dates
    return pd.DataFrame(
        {
            "date": days,
            "open": [open_price] * len(days),
            "close": [close_price] * len(days),
        }
    )


def make_bar(
    day: date,
    *,
    symbol: str = "600000.SH",
    open_price: float = 10.0,
    close_price: float = 10.1,
    pre_close: float | None = 10.0,
    volume: float = 100000.0,
    tradestatus: int = 1,
    is_st: int = 0,
    hfq_open: float | None = None,
    hfq_close: float | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": symbol,
        "date": day,
        "open": open_price,
        "close": close_price,
        "volume": volume,
        "tradestatus": tradestatus,
        "isST": is_st,
    }
    if pre_close is not None:
        row["pre_close"] = pre_close
    if hfq_open is not None:
        row["hfq_open"] = hfq_open
    if hfq_close is not None:
        row["hfq_close"] = hfq_close
    return row


def make_bars(
    symbol: str = "600000.SH",
    *,
    overrides: dict[date, dict[str, object]] | None = None,
    start: int = 0,
    end: int | None = None,
) -> pd.DataFrame:
    days = CALENDAR[start:end]
    rows = []
    for day in days:
        row = make_bar(day, symbol=symbol)
        if overrides and day in overrides:
            row.update(overrides[day])
        rows.append(row)
    return pd.DataFrame(rows)


def signals_frame(symbol: str = "600000.SH", trade_date: date = T0) -> pd.DataFrame:
    return pd.DataFrame({"strategy_id": [1], "trade_date": [trade_date], "symbol": [symbol]})


def mock_conn():
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


# ---- 纯计算：四持有窗与基准超额 ----


def test_four_horizons_entry_next_open_excess_and_hit():
    bars = make_bars()
    bench = make_benchmark(open_price=1000.0, close_price=1010.0)  # +1%
    rows = compute_hit_tracking(signals_frame(), bars, bench)

    assert list(rows.columns) == HIT_COLUMNS
    assert rows["horizon"].tolist() == [1, 5, 10, 20]
    assert rows["entry_date"].tolist() == [CALENDAR[6]] * 4
    assert rows["entry_price"].tolist() == pytest.approx([10.0] * 4)

    entry_pos = CALENDAR.index(CALENDAR[6])
    expected_exit = [CALENDAR[entry_pos + h - 1] for h in (1, 5, 10, 20)]
    assert rows["exit_date"].tolist() == expected_exit

    for row in rows.itertuples(index=False):
        assert row.stock_return == pytest.approx(0.01)
        assert row.benchmark_return == pytest.approx(0.01)
        assert row.excess == pytest.approx(0.0)
        assert row.status == "miss"
        assert bool(row.hit) is False


def test_stock_beats_benchmark_is_hit():
    bars = make_bars()
    bench = make_benchmark(open_price=1000.0, close_price=1000.0)
    rows = compute_hit_tracking(signals_frame(), bars, bench)

    for row in rows.itertuples(index=False):
        assert row.excess == pytest.approx(0.01, abs=1e-9)
        assert row.status == "hit"
        assert bool(row.hit) is True


def test_adjusted_prices_used_for_returns():
    days = CALENDAR[:10]
    bars = pd.DataFrame([make_bar(day, hfq_open=5.0, hfq_close=5.05) for day in days])
    bench = make_benchmark(days, open_price=1000.0, close_price=1000.0)
    rows = compute_hit_tracking(signals_frame(trade_date=CALENDAR[0]), bars, bench)
    row = rows[rows["horizon"] == 1].iloc[0]
    assert row["entry_price"] == pytest.approx(10.0)
    assert row["entry_price_adj"] == pytest.approx(5.0)
    assert row["stock_return"] == pytest.approx(0.01)


# ---- 一字板 / 停牌顺延与涨停幅度 ----


def test_one_word_limit_up_defers_to_next_buyable_open():
    t1 = CALENDAR[6]
    t2 = CALENDAR[7]
    bars = make_bars(
        overrides={
            t1: {"open": 11.0, "close": 11.0, "pre_close": 10.0},  # 一字涨停
            t2: {"open": 10.8, "close": 10.9, "pre_close": 11.0},
        }
    )
    bench = make_benchmark()
    rows = compute_hit_tracking(signals_frame(), bars, bench)

    assert rows["entry_date"].tolist() == [t2] * 4
    assert rows["entry_price"].tolist() == pytest.approx([10.8] * 4)
    assert rows["deferred_days"].tolist() == [1] * 4


def test_growth_board_20pct_open_is_buyable():
    t1 = CALENDAR[6]
    bars = make_bars(
        symbol="300001.SZ",
        overrides={t1: {"open": 11.5, "close": 11.8, "pre_close": 10.0}},
    )
    bench = make_benchmark()
    rows = compute_hit_tracking(signals_frame(symbol="300001.SZ"), bars, bench)
    assert rows["entry_date"].tolist() == [t1] * 4
    assert rows["deferred_days"].tolist() == [0] * 4


def test_st_5pct_limit_defers():
    t1 = CALENDAR[6]
    t2 = CALENDAR[7]
    bars = make_bars(
        symbol="600005.SH",
        overrides={
            t1: {"open": 10.5, "close": 10.5, "pre_close": 10.0, "isST": 1},
            t2: {"open": 10.6, "close": 10.7, "pre_close": 10.5, "isST": 1},
        },
    )
    bench = make_benchmark()
    rows = compute_hit_tracking(signals_frame(symbol="600005.SH"), bars, bench)
    assert rows["entry_date"].tolist() == [t2] * 4
    assert rows["deferred_days"].tolist() == [1] * 4


def test_bj_30pct_limit():
    t1 = CALENDAR[6]
    buyable = make_bars(
        symbol="830001.BJ",
        overrides={t1: {"open": 12.5, "close": 12.6, "pre_close": 10.0}},
    )
    rows = compute_hit_tracking(signals_frame(symbol="830001.BJ"), buyable, make_benchmark())
    assert rows["entry_date"].tolist() == [t1] * 4

    t2 = CALENDAR[7]
    unbuyable_at_limit = make_bars(
        symbol="830001.BJ",
        overrides={
            t1: {"open": 13.0, "close": 13.0, "pre_close": 10.0},
            t2: {"open": 13.1, "close": 13.2, "pre_close": 13.0},
        },
    )
    rows = compute_hit_tracking(
        signals_frame(symbol="830001.BJ"), unbuyable_at_limit, make_benchmark()
    )
    assert rows["entry_date"].tolist() == [t2] * 4
    assert rows["deferred_days"].tolist() == [1] * 4


def test_suspended_day_skipped():
    t1 = CALENDAR[6]
    t2 = CALENDAR[7]
    bars = make_bars(
        overrides={
            t1: {"open": 10.0, "close": 10.0, "pre_close": 10.0, "volume": 0.0},
            t2: {"open": 10.2, "close": 10.3, "pre_close": 10.0},
        }
    )
    rows = compute_hit_tracking(signals_frame(), bars, make_benchmark())
    assert rows["entry_date"].tolist() == [t2] * 4
    assert rows["deferred_days"].tolist() == [1] * 4


def test_all_deferred_becomes_unbuyable():
    t1 = CALENDAR[6]
    t2 = CALENDAR[7]
    t3 = CALENDAR[8]
    overrides = {day: {"open": 11.0, "close": 11.0, "pre_close": 10.0} for day in (t1, t2, t3)}
    bars = make_bars(overrides=overrides)
    rows = compute_hit_tracking(
        signals_frame(),
        bars,
        make_benchmark(),
        settings=HitTrackingSettings(max_defer_days=3),
    )
    assert rows["status"].tolist() == ["unbuyable"] * 4
    assert rows["entry_date"].isna().all()
    assert rows["hit"].isna().all()


def test_no_bars_for_symbol_is_unbuyable():
    rows = compute_hit_tracking(signals_frame(symbol="000001.SZ"), pd.DataFrame(), make_benchmark())
    assert rows["status"].tolist() == ["unbuyable"] * 4


def test_horizon_beyond_calendar_is_pending():
    short_days = CALENDAR[:9]
    bars = make_bars(start=5, end=9)
    bench = make_benchmark(short_days)
    rows = compute_hit_tracking(signals_frame(trade_date=CALENDAR[5]), bars, bench)

    by_horizon = {int(r.horizon): r for r in rows.itertuples(index=False)}
    assert by_horizon[1].status in ("hit", "miss")
    assert by_horizon[5].status == "pending"
    assert by_horizon[10].status == "pending"
    assert by_horizon[20].status == "pending"
    assert by_horizon[20].hit is None


def test_empty_signals_returns_empty_frame():
    rows = compute_hit_tracking(pd.DataFrame(), pd.DataFrame(), make_benchmark())
    assert rows.empty
    assert list(rows.columns) == HIT_COLUMNS


def test_empty_benchmark_raises():
    with pytest.raises(ValueError, match="基准"):
        compute_hit_tracking(signals_frame(), make_bars(), pd.DataFrame())


def test_settings_validation():
    with pytest.raises(ValueError):
        HitTrackingSettings(horizons=())
    with pytest.raises(ValueError):
        HitTrackingSettings(horizons=(0, 5))
    with pytest.raises(ValueError):
        HitTrackingSettings(horizons=(5, 5))
    with pytest.raises(ValueError):
        HitTrackingSettings(max_defer_days=0)
    with pytest.raises(ValueError):
        HitTrackingSettings(max_defer_days=121)


# ---- Parquet 存储与查询 ----


def test_store_is_idempotent_and_partitions_by_year(tmp_path: Path):
    late = date(2023, 12, 29)
    early = date(2024, 1, 2)
    bench = pd.DataFrame(
        {
            "date": [late, early],
            "open": [1000.0, 1000.0],
            "close": [1000.0, 1000.0],
        }
    )
    bars = pd.DataFrame(
        [make_bar(late), make_bar(early)],
    )
    signals = pd.DataFrame(
        {"strategy_id": [7, 7], "trade_date": [late, early], "symbol": ["600000.SH"] * 2}
    )
    rows = compute_hit_tracking(signals, bars, bench)

    paths = store_hit_tracking(tmp_path, rows)
    assert len(paths) == 2
    assert hit_tracking_path(tmp_path, 7, late).exists()
    assert hit_tracking_path(tmp_path, 7, early).exists()

    store_hit_tracking(tmp_path, rows)
    loaded = load_hit_tracking(tmp_path, strategy_id=7)
    assert len(loaded) == len(rows)

    changed = rows.copy()
    changed.loc[changed["horizon"] == 1, "excess"] = 0.5
    store_hit_tracking(tmp_path, changed)
    loaded = load_hit_tracking(tmp_path, strategy_id=7)
    assert len(loaded) == len(rows)
    assert (loaded.loc[loaded["horizon"] == 1, "excess"] == 0.5).all()


def test_load_filters_by_date(tmp_path: Path):
    rows = _toy_rows()
    store_hit_tracking(tmp_path, rows)
    loaded = load_hit_tracking(tmp_path, start=rows["trade_date"].min())
    assert not loaded.empty
    assert isinstance(loaded["trade_date"].iloc[0], date)
    assert loaded["trade_date"].min() >= rows["trade_date"].min()


def test_hit_rate_timeseries_and_summary(tmp_path: Path):
    rows = _toy_rows()
    store_hit_tracking(tmp_path, rows)

    series = hit_rate_timeseries(tmp_path, 1)
    assert list(series.columns) == [
        "strategy_id",
        "trade_date",
        "horizon",
        "n",
        "hits",
        "hit_rate",
        "avg_excess",
    ]
    row = series.iloc[0]
    assert row["n"] == 2
    assert row["hits"] == 1
    assert row["hit_rate"] == pytest.approx(0.5)
    assert row["avg_excess"] == pytest.approx(0.005)

    summary = hit_rate_summary(tmp_path, strategy_id=1)
    assert summary["n_rows"].sum() == len(rows)
    assert set(summary["horizon"]) == {1, 5}


def test_hit_rate_ignores_pending(tmp_path: Path):
    rows = _toy_rows()
    pending = rows.iloc[[0]].copy()
    pending["horizon"] = 10
    pending["status"] = "pending"
    pending["hit"] = pd.Series(pd.NA, index=pending.index, dtype="boolean")
    pending["excess"] = float("nan")
    store_hit_tracking(tmp_path, pd.concat([rows, pending], ignore_index=True))

    series = hit_rate_timeseries(tmp_path, 1)
    assert 10 not in set(series["horizon"])
    summary = hit_rate_summary(tmp_path, strategy_id=1)
    horizon10 = summary[summary["horizon"] == 10].iloc[0]
    assert horizon10["n_rows"] == 1
    assert horizon10["n_tracked"] == 0
    assert pd.isna(horizon10["hit_rate"])


def _toy_rows() -> pd.DataFrame:
    day = T0
    entry = CALENDAR[6]
    rows = []
    for symbol, excess in (("600000.SH", 0.02), ("600001.SH", -0.01)):
        for horizon in (1, 5):
            hit = excess > 0
            rows.append(
                {
                    "strategy_id": 1,
                    "trade_date": day,
                    "symbol": symbol,
                    "horizon": horizon,
                    "entry_date": entry,
                    "entry_price": 10.0,
                    "entry_price_adj": 10.0,
                    "deferred_days": 0,
                    "exit_date": CALENDAR[6 + horizon - 1],
                    "exit_price_adj": 10.0 * (1 + excess),
                    "stock_return": excess,
                    "benchmark_return": 0.0,
                    "excess": excess,
                    "hit": hit,
                    "status": "hit" if hit else "miss",
                }
            )
    return pd.DataFrame(rows, columns=HIT_COLUMNS)


# ---- DB 回写与查询 ----


def test_update_signal_hits_writes_summary():
    conn, cursor = mock_conn()
    cursor.rowcount = 2
    rows = _toy_rows()

    updated = update_signal_hits(conn, rows)
    assert updated == 2

    sql, params = cursor.executemany.call_args.args
    assert "UPDATE strategy_signal" in sql
    assert len(params) == 2

    summary = json.loads(params[0][3])
    assert summary["entry_date"] == CALENDAR[6].isoformat()
    assert set(summary["horizons"]) == {"1", "5"}
    assert summary["horizons"]["1"]["status"] == "hit"
    assert params[0][4:] == (1, T0, "600000.SH")


def test_update_signal_hits_empty_rows_is_noop():
    conn, cursor = mock_conn()
    assert update_signal_hits(conn, pd.DataFrame()) == 0
    cursor.executemany.assert_not_called()


def test_get_signal_hits_reads_extension_columns():
    conn, cursor = mock_conn()
    cursor.fetchall.return_value = [
        (
            "600000.SH",
            date(2024, 1, 10),
            10.0,
            0,
            {"entry_date": "2024-01-10", "horizons": {"1": {"status": "hit"}}},
        ),
        ("600001.SH", None, None, None, None),
    ]

    hits = get_signal_hits(conn, 1, T0)
    assert hits["600000.SH"]["entry_date"] == "2024-01-10"
    assert hits["600000.SH"]["entry_price"] == 10.0
    assert hits["600000.SH"]["entry_deferred_days"] == 0
    assert hits["600000.SH"]["hit_summary"]["horizons"]["1"]["status"] == "hit"
    assert hits["600001.SH"] == {
        "entry_date": None,
        "entry_price": None,
        "entry_deferred_days": None,
        "hit_summary": None,
    }


# ---- 历史回填 ----


def _seed_data_dir(tmp_path: Path) -> None:
    bars = make_bars()
    bars["high"] = bars["open"]
    bars["low"] = bars["close"]
    bars["amount"] = bars["volume"] * bars["close"] * 100
    store_daily(tmp_path, "600000.SH", bars)
    store_index_daily(
        tmp_path,
        "000300.SH",
        pd.DataFrame(
            {
                "trade_date": CALENDAR,
                "open": [1000.0] * len(CALENDAR),
                "close": [1000.0] * len(CALENDAR),
            }
        ),
        source="test",
    )


def test_backfill_end_to_end(tmp_path: Path):
    _seed_data_dir(tmp_path)
    conn, cursor = mock_conn()
    cursor.fetchall.return_value = [(1, T0, "600000.SH")]
    cursor.rowcount = 1

    result = backfill_hit_tracking(conn, tmp_path, adjust=False)

    assert result.n_rows == 4
    assert result.updated_signals == 1
    assert len(result.paths) == 1
    assert result.status_counts() == {"hit": 4}
    assert result.to_dict()["n_rows"] == 4

    loaded = load_hit_tracking(tmp_path, strategy_id=1)
    assert len(loaded) == 4


def test_backfill_is_repeatable(tmp_path: Path):
    _seed_data_dir(tmp_path)
    conn, cursor = mock_conn()
    cursor.fetchall.return_value = [(1, T0, "600000.SH")]
    cursor.rowcount = 1

    first = backfill_hit_tracking(conn, tmp_path, adjust=False)
    second = backfill_hit_tracking(conn, tmp_path, adjust=False)

    assert second.n_rows == first.n_rows
    assert len(load_hit_tracking(tmp_path)) == 4


def test_backfill_without_signals_is_noop(tmp_path: Path):
    conn, cursor = mock_conn()
    cursor.fetchall.return_value = []

    result = backfill_hit_tracking(conn, tmp_path, adjust=False)
    assert result.n_rows == 0
    assert result.paths == []
    assert result.updated_signals == 0


def test_backfill_requires_benchmark(tmp_path: Path):
    conn, cursor = mock_conn()
    cursor.fetchall.return_value = [(1, T0, "600000.SH")]

    with pytest.raises(ValueError, match="基准"):
        backfill_hit_tracking(conn, tmp_path, adjust=False)
