"""票 47 测试：L2 订单簿重建、回放与打板可行性报告。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from quant.replay.l2 import (
    L2DataError,
    L2Day,
    L2Replay,
    LimitUpObservation,
    OrderBook,
    analyze_limit_up,
    empty_l2_day,
    infer_limit_price,
    limit_ratio_for,
    load_l2_day,
    load_snapshots,
    load_trades,
    observe_limit_up,
)

TRADE_DATE = date(2026, 10, 30)
SYMBOL = "600000.SH"


def make_row(
    timestamp: str,
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    *,
    depth: int = 3,
    symbol: str = SYMBOL,
) -> dict[str, object]:
    row: dict[str, object] = {"datetime": pd.Timestamp(timestamp), "symbol": symbol}
    for level in range(1, depth + 1):
        bid = bids[level - 1] if level <= len(bids) else (float("nan"), float("nan"))
        ask = asks[level - 1] if level <= len(asks) else (float("nan"), float("nan"))
        row[f"bid_price_{level}"] = bid[0]
        row[f"bid_volume_{level}"] = bid[1]
        row[f"ask_price_{level}"] = ask[0]
        row[f"ask_volume_{level}"] = ask[1]
    return row


def make_snapshot_frame(rows: list[dict[str, object]], *, depth: int = 3) -> pd.DataFrame:
    columns = ["datetime", "symbol"]
    for level in range(1, depth + 1):
        columns.extend(
            [
                f"bid_price_{level}",
                f"bid_volume_{level}",
                f"ask_price_{level}",
                f"ask_volume_{level}",
            ]
        )
    return pd.DataFrame(rows, columns=columns)


def make_trade_frame(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": pd.Timestamp(timestamp),
                "symbol": SYMBOL,
                "price": price,
                "volume": volume,
                "side": "B",
            }
            for timestamp, price, volume in rows
        ],
        columns=["datetime", "symbol", "price", "volume", "side"],
    )


def make_day(
    snapshots: list[dict[str, object]],
    trades: list[tuple[str, float, float]],
    *,
    synthetic: bool = False,
) -> L2Day:
    return L2Day(
        trade_date=TRADE_DATE,
        symbol=SYMBOL,
        snapshots=make_snapshot_frame(snapshots),
        trades=make_trade_frame(trades),
        synthetic=synthetic,
    )


def sealed_day() -> L2Day:
    return make_day(
        [
            make_row("2026-10-30 09:30:00", [(9.90, 1000)], [(9.91, 1000)]),
            make_row("2026-10-30 09:35:00", [(10.00, 5000), (9.99, 100)], []),
            make_row("2026-10-30 09:40:00", [(10.00, 6200)], []),
        ],
        [
            ("2026-10-30 09:31:00", 9.90, 300),
            ("2026-10-30 09:34:00", 10.00, 200),
            ("2026-10-30 09:36:00", 10.00, 4000),
            ("2026-10-30 09:37:00", 10.00, 500),
            ("2026-10-30 09:38:00", 9.90, 1000),
        ],
    )


def test_order_book_levels_sorted_and_best() -> None:
    row = {
        "datetime": pd.Timestamp("2026-10-30 09:30:00"),
        "symbol": SYMBOL,
        "bid_price_1": 9.99,
        "bid_volume_1": 100,
        "bid_price_2": 9.98,
        "bid_volume_2": 200,
        "ask_price_1": 10.02,
        "ask_volume_1": 300,
        "ask_price_2": 10.01,
        "ask_volume_2": 400,
    }
    book = OrderBook.from_snapshot(row)
    assert [level.price for level in book.bids] == [9.99, 9.98]
    assert [level.price for level in book.asks] == [10.01, 10.02]
    assert book.best_bid == 9.99
    assert book.best_ask == 10.01


def test_order_book_rejects_crossed_book() -> None:
    row = make_row("2026-10-30 09:30:00", [(10.00, 100)], [(9.99, 100)])
    with pytest.raises(L2DataError, match="订单簿交叉"):
        OrderBook.from_snapshot(row)


def test_order_book_skips_nan_and_zero_levels() -> None:
    row = {
        "datetime": pd.Timestamp("2026-10-30 09:30:00"),
        "symbol": SYMBOL,
        "bid_price_1": 10.00,
        "bid_volume_1": 500,
        "bid_price_2": float("nan"),
        "bid_volume_2": float("nan"),
        "bid_price_3": 9.97,
        "bid_volume_3": 0,
        "ask_price_1": float("nan"),
        "ask_volume_1": float("nan"),
        "ask_price_2": float("nan"),
        "ask_volume_2": float("nan"),
        "ask_price_3": float("nan"),
        "ask_volume_3": float("nan"),
    }
    book = OrderBook.from_snapshot(row)
    assert len(book.bids) == 1
    assert book.asks == ()
    assert book.best_bid == 10.0
    assert book.best_ask is None


def test_order_book_depth_trims_levels() -> None:
    row = make_row(
        "2026-10-30 09:30:00",
        [(9.99, 100), (9.98, 200), (9.97, 300)],
        [(10.01, 100), (10.02, 200), (10.03, 300)],
    )
    book = OrderBook.from_snapshot(row, depth=2)
    assert [level.price for level in book.bids] == [9.99, 9.98]
    assert [level.price for level in book.asks] == [10.01, 10.02]
    with pytest.raises(L2DataError, match="depth 超出范围"):
        OrderBook.from_snapshot(row, depth=4)


def test_order_book_is_sealed_and_volume_at() -> None:
    book = OrderBook.from_snapshot(
        make_row("2026-10-30 09:35:00", [(10.00, 5000), (9.99, 100)], [])
    )
    assert book.is_sealed(10.0)
    assert not book.is_sealed(10.01)
    assert book.bid_volume_at(10.0) == 5000
    assert book.ask_volume_at(10.0) == 0

    open_book = OrderBook.from_snapshot(
        make_row("2026-10-30 09:30:00", [(9.90, 1000)], [(10.00, 100)])
    )
    assert not open_book.is_sealed(10.0)


def test_load_snapshots_parquet_and_csv(tmp_path) -> None:
    frame = make_snapshot_frame(
        [
            make_row("2026-10-30 09:31:00", [(9.90, 100)], [(9.91, 200)], symbol="600000.sh"),
            make_row("2026-10-30 09:30:00", [(9.89, 100)], [(9.90, 200)], symbol="600000.sh"),
        ]
    )
    parquet_path = tmp_path / "snapshots.parquet"
    frame.to_parquet(parquet_path, index=False)
    csv_path = tmp_path / "snapshots.csv"
    frame.to_csv(csv_path, index=False)

    for path in (parquet_path, csv_path):
        loaded = load_snapshots(path)
        assert list(loaded["datetime"]) == [
            pd.Timestamp("2026-10-30 09:30:00"),
            pd.Timestamp("2026-10-30 09:31:00"),
        ]
        assert set(loaded["symbol"]) == {"600000.SH"}


def test_load_snapshots_missing_level_columns(tmp_path) -> None:
    path = tmp_path / "bad.parquet"
    pd.DataFrame(
        [{"datetime": "2026-10-30 09:30:00", "symbol": SYMBOL, "bid_price_1": 9.9}]
    ).to_parquet(path, index=False)
    with pytest.raises(L2DataError, match="bid_volume_1"):
        load_snapshots(path)


def test_load_snapshots_rejects_unknown_suffix(tmp_path) -> None:
    path = tmp_path / "snapshots.txt"
    path.write_text("x")
    with pytest.raises(L2DataError, match="不支持"):
        load_snapshots(path)


def test_load_trades_validates_columns(tmp_path) -> None:
    path = tmp_path / "trades.csv"
    pd.DataFrame([{"datetime": "2026-10-30 09:30:00", "symbol": SYMBOL}]).to_csv(path, index=False)
    with pytest.raises(L2DataError, match="缺少字段"):
        load_trades(path)


def test_load_l2_day_symbol_filter_and_inference(tmp_path) -> None:
    snapshots = make_snapshot_frame(
        [
            make_row("2026-10-30 09:30:00", [(9.90, 100)], [(9.91, 100)], symbol=SYMBOL),
            make_row("2026-10-30 09:30:00", [(4.00, 100)], [(4.01, 100)], symbol="000001.SZ"),
        ]
    )
    path = tmp_path / "snapshots.parquet"
    snapshots.to_parquet(path, index=False)

    with pytest.raises(L2DataError, match="多个标的"):
        load_l2_day(path)

    day = load_l2_day(path, symbol="000001.sz")
    assert day.symbol == "000001.SZ"
    assert set(day.snapshots["symbol"]) == {"000001.SZ"}
    assert day.trade_date == TRADE_DATE


def test_load_l2_day_requires_path() -> None:
    with pytest.raises(L2DataError, match="至少提供"):
        load_l2_day()


def test_load_l2_day_filters_trade_date(tmp_path) -> None:
    snapshots = make_snapshot_frame(
        [
            make_row("2026-10-29 09:30:00", [(9.80, 100)], [(9.81, 100)]),
            make_row("2026-10-30 09:30:00", [(9.90, 100)], [(9.91, 100)]),
        ]
    )
    path = tmp_path / "snapshots.parquet"
    snapshots.to_parquet(path, index=False)

    with pytest.raises(L2DataError, match="多日"):
        load_l2_day(path)
    day = load_l2_day(path, trade_date=TRADE_DATE)
    assert len(day.snapshots) == 1
    assert day.snapshots.iloc[0]["datetime"] == pd.Timestamp("2026-10-30 09:30:00")


def test_replay_events_order_and_range() -> None:
    day = sealed_day()
    replay = L2Replay(day)

    all_events = replay.events()
    assert len(all_events) == 8
    assert all_events[0].kind == "snapshot"
    assert [event.timestamp for event in all_events] == sorted(
        event.timestamp for event in all_events
    )

    ranged = replay.events(start="2026-10-30 09:35:00", end="2026-10-30 09:37:00")
    assert [(event.kind, str(event.timestamp.time())) for event in ranged] == [
        ("snapshot", "09:35:00"),
        ("trade", "09:36:00"),
        ("trade", "09:37:00"),
    ]


def test_replay_snapshot_before_trade_on_tie() -> None:
    day = make_day(
        [make_row("2026-10-30 09:35:00", [(9.90, 100)], [(9.91, 100)])],
        [("2026-10-30 09:35:00", 9.91, 100)],
    )
    events = L2Replay(day).events()
    assert [event.kind for event in events] == ["snapshot", "trade"]


def test_replay_speed_controls_sleep() -> None:
    day = make_day(
        [
            make_row("2026-10-30 09:30:00", [(9.90, 100)], [(9.91, 100)]),
            make_row("2026-10-30 09:30:10", [(9.90, 100)], [(9.91, 100)]),
        ],
        [("2026-10-30 09:30:20", 9.90, 100)],
    )
    sleeps: list[float] = []
    stats = L2Replay(day).replay(speed=2.0, sleeper=sleeps.append)
    assert stats.snapshots == 2
    assert stats.trades == 1
    assert stats.simulated_seconds == 20
    assert sleeps == [5.0, 5.0]
    assert stats.wall_seconds == 10.0

    with pytest.raises(ValueError, match="speed"):
        L2Replay(day).replay(speed=0, sleeper=sleeps.append)


def test_observe_limit_up_queue_and_volumes() -> None:
    observation = observe_limit_up(sealed_day(), limit_price=10.0)
    assert observation.sealed
    assert observation.seal_time == pd.Timestamp("2026-10-30 09:35:00")
    assert observation.queue_position == 5000
    assert observation.post_seal_volume == 4500
    assert observation.buyable_volume_before_seal == 500


def test_observe_limit_up_not_sealed() -> None:
    day = make_day(
        [make_row("2026-10-30 09:30:00", [(9.90, 1000)], [(9.91, 1000)])],
        [("2026-10-30 09:31:00", 9.90, 100)],
    )
    observation = observe_limit_up(day, limit_price=10.0)
    assert not observation.sealed
    assert observation.queue_position is None


def test_report_without_snapshots_is_unverified() -> None:
    day = L2Day(
        TRADE_DATE, SYMBOL, snapshots=make_snapshot_frame([]).iloc[0:0], trades=make_trade_frame([])
    )
    report = analyze_limit_up(day, limit_price=10.0)
    assert not report.data_available
    assert not report.verified
    assert "未验证" in report.conclusion
    assert report.fill_probability is None


def test_report_without_trades_is_unverified() -> None:
    day = L2Day(
        TRADE_DATE,
        SYMBOL,
        snapshots=make_snapshot_frame([make_row("2026-10-30 09:35:00", [(10.00, 5000)], [])]),
        trades=make_trade_frame([]),
    )
    report = analyze_limit_up(day, limit_price=10.0)
    assert report.data_available
    assert report.sealed
    assert not report.verified
    assert "逐笔" in report.conclusion
    assert report.queue_position == 5000


def test_report_not_sealed() -> None:
    day = make_day(
        [make_row("2026-10-30 09:30:00", [(9.90, 1000)], [(9.91, 1000)])],
        [("2026-10-30 09:31:00", 9.90, 100)],
    )
    report = analyze_limit_up(day, limit_price=10.0)
    assert report.sealed is False
    assert not report.verified
    assert "未封板" in report.conclusion


def make_history(queues: list[float], post: list[float]) -> list[LimitUpObservation]:
    return [
        LimitUpObservation(
            SYMBOL,
            date(2026, 10, day),
            10.0,
            sealed=True,
            seal_time=pd.Timestamp("2026-10-30 09:35:00"),
            queue_position=queue,
            post_seal_volume=volume,
            buyable_volume_before_seal=0.0,
        )
        for day, (queue, volume) in enumerate(zip(queues, post, strict=True), start=1)
    ]


def test_report_insufficient_samples_is_unverified() -> None:
    history = make_history([5000, 5200], [4000, 9000])
    report = analyze_limit_up(sealed_day(), limit_price=10.0, history=history, min_samples=5)
    assert report.sample_n == 2
    assert not report.verified
    assert "样本不足" in report.conclusion
    assert report.fill_probability is None
    assert report.queue_position == 5000
    assert report.post_seal_volume == 4500


def test_report_verified_probability() -> None:
    history = make_history(
        [5000, 5200, 4800, 5100, 5300, 4900],
        [4000, 9000, 5000, 6000, 4000, 7000],
    )
    report = analyze_limit_up(sealed_day(), limit_price=10.0, history=history)
    assert report.verified
    assert report.sample_n == 6
    assert report.fill_probability == pytest.approx(4 / 6, abs=1e-4)
    assert "已验证" in report.conclusion
    payload = report.to_dict()
    assert payload["trade_date"] == "2026-10-30"
    assert payload["seal_time"] == "2026-10-30T09:35:00"
    assert payload["fill_probability"] == pytest.approx(4 / 6, abs=1e-4)


def test_report_filters_history_by_queue_bounds() -> None:
    history = make_history(
        [5000, 5000, 5000, 20000, 20000, 20000],
        [6000, 6000, 6000, 100, 100, 100],
    )
    report = analyze_limit_up(sealed_day(), limit_price=10.0, history=history, min_samples=3)
    assert report.sample_n == 3
    assert report.fill_probability == 1.0


def test_limit_ratio_and_infer_price() -> None:
    assert float(limit_ratio_for("600000.SH")) == 0.10
    assert float(limit_ratio_for("000001.SZ")) == 0.10
    assert float(limit_ratio_for("300001.SZ")) == 0.20
    assert float(limit_ratio_for("688001.SH")) == 0.20
    assert float(limit_ratio_for("830799.BJ")) == 0.30
    assert float(limit_ratio_for("600000.SH", is_st=True)) == 0.05
    assert float(limit_ratio_for("300001.SZ", is_st=True)) == 0.20
    assert infer_limit_price(9.87, 0.1) == 10.86
    assert infer_limit_price(3.33, 0.2) == 4.0
    assert infer_limit_price(10.0, 0.1) == 11.0


def test_synthetic_flag_is_reported() -> None:
    day = sealed_day()
    synthetic = L2Day(
        day.trade_date,
        day.symbol,
        day.snapshots,
        day.trades,
        synthetic=True,
    )
    report = analyze_limit_up(synthetic, limit_price=10.0)
    assert any("合成" in note for note in report.notes)


def test_observation_roundtrip() -> None:
    observation = observe_limit_up(sealed_day(), limit_price=10.0)
    restored = LimitUpObservation.from_dict(observation.to_dict())
    assert restored == observation


def test_empty_l2_day_is_unverified() -> None:
    day = empty_l2_day(TRADE_DATE, SYMBOL)
    report = analyze_limit_up(day, limit_price=10.0)
    assert not report.data_available
    assert not report.verified
    assert "未验证" in report.conclusion
