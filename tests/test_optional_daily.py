from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.data.ingestion import optional_daily
from quant.data.ingestion.orchestrator import SourceOrchestrator

DAY = date(2026, 1, 5)
SYMBOL = "600000.SH"


def test_optional_daily_units_and_aliases():
    raw = dict(open=10, close=10, low=9, high=11, vol=100)
    for name, extra in [
        ("tushare", dict(trade_date="20260105", amount=100)),
        ("pytdx", dict(datetime="2026-01-05 15:00", amount=100000)),
    ]:
        result = optional_daily.normalize(pd.DataFrame([{**raw, **extra}]), SYMBOL, DAY, DAY, name)
        assert result.iloc[0]["amount"] == 100000
        assert result.iloc[0]["volume"] == 100
        assert result.iloc[0]["date"] == DAY
    assert optional_daily.normalize(pd.DataFrame(), SYMBOL, DAY, DAY, "tushare").empty


def test_rate_limit_disables_source_and_redacts(monkeypatch):
    calls = []

    def fetch(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("429 secret")

    client = SimpleNamespace(daily=fetch)
    monkeypatch.setattr(
        optional_daily, "import_module", lambda name: SimpleNamespace(pro_api=lambda token: client)
    )
    source = optional_daily.ExtraDaily("tushare", "secret")
    for _ in range(2):
        with pytest.raises(RuntimeError) as failure:
            source.fetch_daily(SYMBOL, DAY, DAY)
        assert "secret" not in str(failure.value)
    assert len(calls) == 1


def test_switch_after_existing_sources(tmp_path, monkeypatch):
    monkeypatch.delenv("QUANT_TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("QUANT_PYTDX_HOST", raising=False)
    assert not optional_daily.configured()
    empty = SimpleNamespace(fetch_daily=lambda *args: pd.DataFrame())
    source = SourceOrchestrator(empty, empty, tmp_path, empty)
    source.extra = {
        "pytdx": SimpleNamespace(
            disabled=False, fetch_daily=lambda *args: pd.DataFrame({"date": [DAY]})
        )
    }
    assert source.fetch_daily(SYMBOL, DAY, DAY)[1] == "pytdx"
    assert "pytdx" in (tmp_path / "source_switches.jsonl").read_text()
