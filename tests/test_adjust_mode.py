"""票 94：回测/研究禁用 qfq，统一 hfq。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.backtest.anchor import run_anchor
from quant.data.adjust import (
    AdjustmentEngine,
    AdjustModeForbidden,
    CorporateEvent,
    ensure_adjust_mode,
)
from quant.pipeline.backend import to_hfq_bars


def _raw(days: list[date], closes: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": days,
            "open": closes,
            "high": [value * 1.01 for value in closes],
            "low": [value * 0.99 for value in closes],
            "close": closes,
            "volume": [1_000.0] * len(days),
            "amount": [value * 1_000 for value in closes],
        }
    )


DAY1, DAY2, DAY3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
EVENTS = [
    CorporateEvent(
        symbol="600000.SH",
        ex_date=DAY2,
        event_type="cash_div",
        cash_per_share=Decimal("1"),
    )
]


def test_qfq_requires_explicit_display_permission():
    engine = AdjustmentEngine(EVENTS)
    with pytest.raises(AdjustModeForbidden) as excinfo:
        engine.calculate_qfq("600000.SH", _raw([DAY1, DAY2], [9.0, 9.2]))
    assert excinfo.value.code == "ADJUST_MODE_FORBIDDEN"
    assert "ADJUST_MODE_FORBIDDEN" in str(excinfo.value)

    display = AdjustmentEngine(EVENTS, allow_qfq=True)
    assert "qfq_close" in display.calculate_qfq("600000.SH", _raw([DAY1, DAY2], [9.0, 9.2]))


def test_ensure_adjust_mode_accepts_raw_and_hfq_only_on_research_path():
    assert ensure_adjust_mode("raw") == "raw"
    assert ensure_adjust_mode("hfq") == "hfq"
    with pytest.raises(AdjustModeForbidden):
        ensure_adjust_mode("qfq")
    with pytest.raises(ValueError, match="adjust 参数必须为"):
        ensure_adjust_mode("invalid")


def test_engine_adjust_routes_modes():
    engine = AdjustmentEngine(EVENTS)
    raw = _raw([DAY1, DAY2, DAY3], [9.0, 9.2, 9.3])

    assert engine.adjust("600000.SH", raw, "raw")["close"].tolist() == [9.0, 9.2, 9.3]
    hfq = engine.adjust("600000.SH", raw, "hfq")
    assert hfq["hfq_close"].tolist()[0] == pytest.approx(9.0)
    assert hfq["hfq_close"].tolist()[1] == pytest.approx(9.2 / (8.0 / 9.0))
    with pytest.raises(AdjustModeForbidden):
        engine.adjust("600000.SH", raw, "qfq")


def test_to_hfq_bars_replaces_ohlc_and_rejects_qfq_frames():
    long = _raw([DAY1, DAY2], [9.0, 9.2])
    long["symbol"] = "600000.SH"
    long = AdjustmentEngine(EVENTS).calculate_hfq("600000.SH", long)

    bars = to_hfq_bars(long)

    assert bars["close"].tolist() == pytest.approx(long["hfq_close"].tolist())
    with pytest.raises(ValueError, match="后复权列"):
        to_hfq_bars(long.rename(columns={"hfq_close": "qfq_close"}))


def test_anchor_runs_on_hfq_bars_and_matches_scaled_qfq():
    days = pd.bdate_range("2024-01-02", periods=40).date
    closes = [10 + 0.1 * i for i in range(40)]
    raw = _raw(list(days), closes)
    raw["symbol"] = "600000.SH"
    engine = AdjustmentEngine(EVENTS)
    hfq = engine.calculate_hfq("600000.SH", raw)
    qfq = AdjustmentEngine(EVENTS, allow_qfq=True).calculate_qfq("600000.SH", raw)

    members = pd.DataFrame({"snap_date": [days[0]] * 1, "symbol": ["600000.SH"]})
    benchmark = pd.DataFrame({"trade_date": list(days), "close": closes})
    hfq_bars = to_hfq_bars(hfq)
    qfq_bars = qfq.assign(
        open=qfq["qfq_open"], high=qfq["qfq_high"], low=qfq["qfq_low"], close=qfq["qfq_close"]
    )

    hfq_result = run_anchor(
        hfq_bars, members, benchmark, start=days[0], end=days[-1], expected_size=None
    )
    qfq_result = run_anchor(
        qfq_bars, members, benchmark, start=days[0], end=days[-1], expected_size=None
    )

    assert hfq_result.nav.iloc[-1] == pytest.approx(qfq_result.nav.iloc[-1], rel=1e-9)
    assert hfq_result.correlation == pytest.approx(qfq_result.correlation)


class _Repo:
    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, object]]] = []

    def submit_backtest(self, strategy_id: int, overrides: dict[str, object], **_: object):
        self.calls.append((strategy_id, overrides))
        return {"run_id": 1, "status": "running"}


def test_backtest_api_rejects_qfq_with_error_code():
    repo = _Repo()
    client = TestClient(create_app(repo=repo, static_dir=Path("/nonexistent")))

    rejected = client.post("/api/backtest/run", json={"strategy_id": 7, "adjust": "qfq"})
    assert rejected.status_code == 422
    assert "ADJUST_MODE_FORBIDDEN" in rejected.text
    assert repo.calls == []

    accepted = client.post("/api/backtest/run", json={"strategy_id": 7, "adjust": "hfq"})
    assert accepted.status_code == 202
    assert repo.calls[-1][1]["adjust"] == "hfq"
