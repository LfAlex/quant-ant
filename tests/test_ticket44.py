"""票 44 测试：TCA 滑点符号、基准价、聚合统计、来源隔离、API。"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.tca import (
    DISCLAIMER,
    InMemoryTcaStore,
    TcaError,
    TcaRecorder,
    aggregate_records,
    build_record,
    compute_slippage,
    format_summary_table,
    select_benchmark_price,
)
from quant.trading import OrderManager


def make_record(
    order_id: str = "o1",
    trade_date: date = date(2026, 10, 26),
    *,
    source: str = "paper",
    side: str = "buy",
    planned_price: float = 10.0,
    avg_fill_price: float | None = 10.1,
    filled_quantity: int = 1000,
    order_quantity: int = 1000,
    latency_ms: float | None = 100.0,
    market_volume: float | None = 100_000.0,
    market_state: str | None = "open",
    benchmark_kind: str = "open",
):
    return build_record(
        order_id=order_id,
        trade_date=trade_date,
        symbol="600000.SH",
        side=side,
        source=source,
        benchmark_kind=benchmark_kind,
        planned_price=planned_price,
        order_quantity=order_quantity,
        avg_fill_price=avg_fill_price,
        filled_quantity=filled_quantity,
        latency_ms=latency_ms,
        market_volume=market_volume,
        market_state=market_state,
    )


def test_slippage_sign_buy_and_sell():
    assert compute_slippage("buy", 10.0, 10.1) == pytest.approx(0.01)
    assert compute_slippage("buy", 10.0, 9.9) == pytest.approx(-0.01)
    assert compute_slippage("sell", 10.0, 9.9) == pytest.approx(0.01)
    assert compute_slippage("sell", 10.0, 10.1) == pytest.approx(-0.01)
    assert compute_slippage("SELL", 20.0, 19.0) == pytest.approx(0.05)


def test_benchmark_price_selection():
    assert select_benchmark_price("prev_close", prev_close=9.8) == 9.8
    assert select_benchmark_price("open", open_price=10.0) == 10.0
    assert select_benchmark_price("signal_close", signal_close=9.9) == 9.9
    assert select_benchmark_price("arrival", arrival_price=10.05) == 10.05

    with pytest.raises(TcaError, match="缺失或非法"):
        select_benchmark_price("open", prev_close=9.8)
    with pytest.raises(TcaError, match="未知基准价类型"):
        select_benchmark_price("vwap", open_price=10.0)
    with pytest.raises(TcaError):
        select_benchmark_price("open", open_price=0)


def test_missing_fields_stay_none_not_zero():
    record = build_record(
        order_id="o1",
        trade_date=date(2026, 10, 26),
        symbol="600000.SH",
        side="buy",
        source="paper",
        benchmark_kind="open",
        planned_price=10.0,
        order_quantity=1000,
        filled_quantity=0,
    )
    assert record.avg_fill_price is None
    assert record.slippage is None
    assert record.latency_ms is None
    assert record.participation_rate is None
    assert record.market_state is None
    assert record.fill_rate == 0.0
    payload = record.to_dict()
    assert payload["slippage"] is None
    assert payload["slippage_bps"] is None

    partial = make_record(
        filled_quantity=500,
        avg_fill_price=10.05,
        latency_ms=None,
        market_volume=None,
    )
    assert partial.slippage == pytest.approx(0.005)
    assert partial.latency_ms is None
    assert partial.participation_rate is None
    assert partial.fill_rate == 0.5


def test_filled_quantity_requires_fill_price():
    with pytest.raises(TcaError, match="成交均价"):
        make_record(avg_fill_price=None)


def test_participation_rate_and_validation():
    record = make_record(filled_quantity=500, avg_fill_price=10.0, market_volume=10_000)
    assert record.participation_rate == pytest.approx(0.05)
    with pytest.raises(TcaError, match="成交量占比"):
        make_record(
            filled_quantity=2000,
            order_quantity=2000,
            avg_fill_price=10.0,
            market_volume=1000,
        )
    with pytest.raises(TcaError, match="未知来源"):
        make_record(source="sim")


def test_store_roundtrip_and_filters():
    store = InMemoryTcaStore()
    a = make_record("a", date(2026, 10, 26), source="paper")
    b = make_record("b", date(2026, 10, 27), source="live")
    store.save(a)
    store.save(b)
    store.save(make_record("a", date(2026, 10, 26), source="paper", avg_fill_price=10.2))

    all_records = store.load()
    assert [item.order_id for item in all_records] == ["a", "b"]
    assert all_records[0].avg_fill_price == pytest.approx(10.2)

    only_live = store.load(source="live")
    assert [item.order_id for item in only_live] == ["b"]
    ranged = store.load(start=date(2026, 10, 27), end=date(2026, 10, 27))
    assert [item.order_id for item in ranged] == ["b"]


def test_daily_and_weekly_buckets():
    records = [
        make_record("a", date(2026, 10, 26)),
        make_record("b", date(2026, 10, 27)),
        make_record("c", date(2026, 11, 2)),
    ]
    daily = aggregate_records(records, period="daily")
    assert [bucket["period"] for bucket in daily["buckets"]] == [
        "2026-10-26",
        "2026-10-27",
        "2026-11-02",
    ]
    weekly = aggregate_records(records, period="weekly")
    iso = date(2026, 10, 26).isocalendar()
    second = date(2026, 11, 2).isocalendar()
    assert [bucket["period"] for bucket in weekly["buckets"]] == [
        f"{iso.year}-W{iso.week:02d}",
        f"{second.year}-W{second.week:02d}",
    ]
    with pytest.raises(TcaError, match="未知聚合周期"):
        aggregate_records(records, period="monthly")


def test_aggregate_metrics_exclude_null_samples():
    records = [
        make_record("a", avg_fill_price=10.1, latency_ms=100.0),
        make_record("b", avg_fill_price=10.2, latency_ms=300.0),
        make_record(
            "c",
            avg_fill_price=None,
            filled_quantity=0,
            latency_ms=None,
            market_volume=None,
        ),
    ]
    report = aggregate_records(records)
    metrics = report["metrics"]
    assert metrics["n_orders"] == 3
    assert metrics["n_filled"] == 2
    assert metrics["fill_rate"] == pytest.approx(2000 / 3000)
    assert metrics["slippage_mean_bps"] == pytest.approx(150.0)
    assert metrics["slippage_std_bps"] == pytest.approx(70.710678, rel=1e-5)
    assert metrics["slippage_p50_bps"] == pytest.approx(150.0)
    assert metrics["latency_p50_ms"] == pytest.approx(200.0)
    assert metrics["latency_p90_ms"] == pytest.approx(280.0)
    assert metrics["latency_p99_ms"] == pytest.approx(298.0)
    assert metrics["samples"] == {
        "slippage": 2,
        "latency": 2,
        "participation": 2,
    }
    assert metrics["participation_mean"] == pytest.approx(0.01)


def test_source_isolation_and_scope_wording():
    records = [
        make_record("p1", source="paper"),
        make_record("p2", source="paper"),
        make_record("l1", source="live"),
    ]
    mixed = aggregate_records(records)
    assert mixed["sources"] == ["live", "paper"]
    assert mixed["source"] is None
    assert mixed["is_real_execution_quality"] is False
    assert "混合来源" in mixed["scope"]
    assert set(mixed["by_source"]) == {"paper", "live"}
    assert mixed["by_source"]["paper"]["scope"] == "程序行为校准"
    assert mixed["by_source"]["paper"]["is_real_execution_quality"] is False
    assert mixed["by_source"]["live"]["is_real_execution_quality"] is True

    paper = aggregate_records(records, source="paper")
    assert paper["source"] == "paper"
    assert paper["is_real_execution_quality"] is False
    assert paper["scope"] == "程序行为校准"
    assert "不代表真实成交质量" in paper["confidence"]["note"]
    assert paper["metrics"]["n_orders"] == 2

    live = aggregate_records(records, source="live")
    assert live["is_real_execution_quality"] is True
    assert live["scope"] == "真实成交质量"
    assert "真实成交质量" in live["confidence"]["note"]
    assert live["disclaimer"] == DISCLAIMER


def test_confidence_levels():
    low = aggregate_records([make_record(f"o{i}") for i in range(5)])
    assert low["confidence"]["level"] == "low"
    assert "样本量 5" in low["confidence"]["note"]

    medium = aggregate_records([make_record(f"o{i}") for i in range(15)])
    assert medium["confidence"]["level"] == "medium"

    ok = aggregate_records([make_record(f"o{i}") for i in range(35)])
    assert ok["confidence"]["level"] == "ok"


def test_aggregate_range_and_format_table():
    records = [
        make_record("a", date(2026, 10, 26)),
        make_record("b", date(2026, 10, 27)),
    ]
    report = aggregate_records(records, start=date(2026, 10, 27), end=date(2026, 10, 27))
    assert report["metrics"]["n_orders"] == 1
    assert report["period"] == {
        "start": "2026-10-27",
        "end": "2026-10-27",
        "group_by": "daily",
    }
    text = format_summary_table(report)
    assert "TCA daily" in text
    assert "2026-10-27" in text
    assert "置信：" in text
    assert DISCLAIMER in text


def test_recorder_from_oms_order():
    manager = OrderManager()
    manager.create("o1", "600000.SH", "buy", 1000, 10.0)
    manager.ack("o1")
    manager.fill("o1", 1000, 10.05)
    store = InMemoryTcaStore()
    recorder = TcaRecorder(store, source="paper")
    record = recorder.record_order(
        manager.get("o1"),
        trade_date=date(2026, 10, 26),
        planned_price=10.0,
        benchmark_kind="open",
        latency_ms=120.0,
        market_volume=50_000,
        market_state="intraday",
    )
    assert record.order_id == "o1"
    assert record.side == "buy"
    assert record.source == "paper"
    assert record.slippage == pytest.approx(0.005)
    assert record.participation_rate == pytest.approx(1000 / 50_000)
    assert store.load()[0] == record

    with pytest.raises(TcaError):
        TcaRecorder(store, source="broker")


class StubTcaRepository:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def tca_summary(
        self,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
        period: str = "daily",
    ) -> dict[str, Any]:
        self.calls.append((start, end, source, period))
        report = aggregate_records(
            [make_record("a", date(2026, 10, 26), source=source or "paper")],
            period=period,
            start=start,
            end=end,
            source=source,
        )
        return report


def test_tca_api_summary_and_validation():
    repo = StubTcaRepository()
    client = TestClient(create_app(repo))  # type: ignore[arg-type]
    response = client.get(
        "/api/tca/summary",
        params={
            "start": "2026-10-01",
            "end": "2026-10-30",
            "source": "paper",
            "period": "weekly",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "paper"
    assert body["period_type"] == "weekly"
    assert body["is_real_execution_quality"] is False
    assert repo.calls == [(date(2026, 10, 1), date(2026, 10, 30), "paper", "weekly")]

    assert client.get("/api/tca/summary", params={"source": "sim"}).status_code == 422
    assert client.get("/api/tca/summary", params={"period": "monthly"}).status_code == 422
    assert (
        client.get(
            "/api/tca/summary",
            params={"start": "2026-10-30", "end": "2026-10-01"},
        ).status_code
        == 422
    )
    assert "/api/tca/summary" in client.get("/openapi.json").json()["paths"]
