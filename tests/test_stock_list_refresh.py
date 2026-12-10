"""日终股票列表刷新：开关、成功落库与失败不阻断。"""

from __future__ import annotations

import pandas as pd

from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings


def _backend(tmp_path, **kwargs) -> DefaultBackend:
    return DefaultBackend(None, tmp_path, PipelineSettings(**kwargs))  # type: ignore[arg-type]


def test_refresh_stock_list_disabled_by_default(tmp_path) -> None:
    assert _backend(tmp_path)._refresh_stock_list() == {"skipped": True}


def test_refresh_stock_list_stores_fetched_rows(monkeypatch, tmp_path) -> None:
    frame = pd.DataFrame(
        {
            "symbol": ["688827.SH"],
            "name": ["钶锐锶"],
            "exchange": ["SH"],
            "board": ["科创板"],
            "list_date": [pd.Timestamp("2026-11-10").date()],
        }
    )
    stored: list[pd.DataFrame] = []

    class FakeAdapter:
        def fetch_stock_list(self) -> pd.DataFrame:
            return frame

    monkeypatch.setattr("quant.data.ingestion.akshare_adapter.AkShareAdapter", FakeAdapter)
    monkeypatch.setattr(
        "quant.data.store.store_stock_list",
        lambda conn, stocks: stored.append(stocks) or len(stocks),
    )

    result = _backend(tmp_path, refresh_stock_list=True)._refresh_stock_list()
    assert result == {"count": 1}
    assert stored and stored[0].equals(frame)


def test_refresh_stock_list_failure_is_not_fatal(monkeypatch, tmp_path) -> None:
    class BrokenAdapter:
        def fetch_stock_list(self):
            raise RuntimeError("network down")

    monkeypatch.setattr("quant.data.ingestion.akshare_adapter.AkShareAdapter", BrokenAdapter)
    result = _backend(tmp_path, refresh_stock_list=True)._refresh_stock_list()
    assert result["error"].startswith("RuntimeError: network down")
