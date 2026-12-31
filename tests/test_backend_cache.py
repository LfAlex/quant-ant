from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

import quant.pipeline.backend as backend_module
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext, PipelineSettings
from quant.strategy.config import ConfirmRules, FilterConfig

TRADE_DATE = date(2026, 10, 30)
PREV_DATE = date(2026, 10, 29)
SYMBOLS = ["600000.SH", "000001.SZ"]


def _context() -> PipelineContext:
    return PipelineContext(
        trade_date=TRADE_DATE,
        data_snapshot_date=TRADE_DATE,
        symbols=list(SYMBOLS),
        recompute_dates=[TRADE_DATE],
    )


def _long(symbols: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "date": day,
                "symbol": symbol,
                "open": 10.0,
                "high": 11.0,
                "low": 9.0,
                "close": 10.0,
                "hfq_open": 10.0,
                "hfq_high": 11.0,
                "hfq_low": 9.0,
                "hfq_close": 10.0,
                "volume": 1_000,
                "amount": 10_000.0,
                "turnover_rate": 0.01,
                "isST": 0,
            }
            for day in (PREV_DATE, TRADE_DATE)
            for symbol in symbols
        ]
    )


def _stub_meta_dependencies(
    backend: DefaultBackend, monkeypatch: pytest.MonkeyPatch, symbols: list[str]
) -> None:
    monkeypatch.setattr(
        backend,
        "_trading_symbols",
        lambda end: [SimpleNamespace(symbol=symbol, board="主板") for symbol in symbols],
    )
    monkeypatch.setattr(backend, "_status_frame", lambda start, end: pd.DataFrame())
    monkeypatch.setattr(backend, "_industry_panel", lambda symbols, start, end: pd.DataFrame())
    monkeypatch.setattr(backend, "_financial_meta", lambda end: pd.DataFrame())


def test_long_price_cache_uses_exact_context_key_and_ingest_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reused = {
        "task_id": 1,
        "result": {"written": 0, "ok": 1, "up_to_date": 0, "empty": 0, "failures": {}},
    }
    backend = DefaultBackend(
        MagicMock(),
        tmp_path,
        PipelineSettings(alt_data=False),
        daily_sync_reuse=reused,
    )
    reads: list[tuple[tuple[str, ...], date, date]] = []

    def read(symbols: list[str], start: date, end: date) -> pd.DataFrame:
        reads.append((tuple(symbols), start, end))
        return pd.DataFrame({"value": [len(reads)]})

    monkeypatch.setattr(backend, "_read_long_prices", read)
    monkeypatch.setattr(
        backend,
        "_trading_symbols",
        lambda end: [SimpleNamespace(symbol=symbol, board="主板") for symbol in SYMBOLS],
    )
    ctx = _context()
    start = TRADE_DATE - timedelta(days=30)

    first = backend._load_long_prices(SYMBOLS, start, TRADE_DATE, ctx=ctx)
    first.loc[0, "value"] = 999
    second = backend._load_long_prices(SYMBOLS, start, TRADE_DATE, ctx=ctx)

    assert len(reads) == 1
    assert second.loc[0, "value"] == 1

    backend._load_long_prices(SYMBOLS, start, TRADE_DATE + timedelta(days=1), ctx=ctx)
    assert len(reads) == 2
    backend._load_long_prices(SYMBOLS, start, TRADE_DATE, ctx=_context())
    assert len(reads) == 3

    backend._daily_index_cache = {"stale": []}
    backend.ingest(ctx)
    assert backend._daily_index_cache is None
    backend._load_long_prices(SYMBOLS, start, TRADE_DATE, ctx=ctx)
    assert len(reads) == 4


def test_factors_signals_and_confirm_share_identical_price_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = SimpleNamespace(
        name="alpha",
        factor_names=["mom"],
        filters=FilterConfig(),
        confirm=ConfirmRules(lookback_days=120),
    )
    item = SimpleNamespace(strategy_id=1, name="alpha", version=1, config=config)
    backend = DefaultBackend(MagicMock(), tmp_path, PipelineSettings(factor_lookback_days=270))
    monkeypatch.setattr(backend, "_active_configs", lambda trade_date: [item])
    long = _long(SYMBOLS)
    reads: list[tuple[date, date]] = []

    def read(symbols: list[str], start: date, end: date) -> pd.DataFrame:
        reads.append((start, end))
        return long.copy()

    monkeypatch.setattr(backend, "_read_long_prices", read)
    _stub_meta_dependencies(backend, monkeypatch, SYMBOLS)
    for name in (
        "_valuation_panel",
        "_margin_panel",
        "_lhb_panel",
        "_fund_flow_panel",
        "_limit_pool_frame",
        "_concept_frame",
    ):
        monkeypatch.setattr(backend, name, lambda *args: pd.DataFrame())
    monkeypatch.setattr(backend, "_pit_financial_panel", lambda *args: pd.DataFrame())

    spec = SimpleNamespace(name="mom", status="active", version=1, preprocess=[], params={})
    monkeypatch.setattr(backend_module, "list_factors", lambda conn: [spec])
    monkeypatch.setattr(
        backend_module, "load_factor_spec", lambda spec: SimpleNamespace(metadata={})
    )

    class _Engine:
        def __init__(self, conn: Any) -> None:
            pass

        def compute_with_preprocess(self, name: str, data: Any) -> pd.DataFrame:
            return pd.DataFrame()

    class _Strategy:
        last_filter = None

        def __init__(self, config: Any, factor_panels: Any, meta: pd.DataFrame) -> None:
            pass

        def generate_signals(self, trade_date: date) -> list[Any]:
            return []

    monkeypatch.setattr(backend_module, "LocalFactorEngine", _Engine)
    monkeypatch.setattr(backend_module, "ConfigurableStrategy", _Strategy)
    monkeypatch.setattr(
        backend_module,
        "load_factor_values",
        lambda *args, **kwargs: pd.DataFrame([[1.0, 1.0]], index=[TRADE_DATE], columns=SYMBOLS),
    )
    confirmed: dict[str, pd.DataFrame] = {}

    def process(conn: Any, **kwargs: Any) -> dict[str, Any]:
        confirmed["prices"] = kwargs["prices"]
        return {"generated": {}}

    monkeypatch.setattr(backend_module, "process_confirm_day", process)
    ctx = _context()

    backend.factors(ctx)
    backend.signals(ctx)
    backend.confirm(ctx)

    assert reads == [(TRADE_DATE - timedelta(days=270), TRADE_DATE)]
    pd.testing.assert_frame_equal(confirmed["prices"], long)


def test_signals_dedupes_factor_reads_without_cross_strategy_panel_pollution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configs = [
        SimpleNamespace(
            name="alpha",
            factor_names=["shared"],
            filters=FilterConfig(factor_min={"coverage_a": 0.0}),
            confirm=None,
        ),
        SimpleNamespace(
            name="beta",
            factor_names=["shared"],
            filters=FilterConfig(factor_max={"coverage_b": 10.0}),
            confirm=None,
        ),
    ]
    items = [
        SimpleNamespace(strategy_id=index, name=config.name, version=1, config=config)
        for index, config in enumerate(configs, start=1)
    ]
    backend = DefaultBackend(MagicMock(), tmp_path)
    statuses: list[str] = []

    def list_active(conn: Any, status: str) -> list[Any]:
        statuses.append(status)
        return items

    monkeypatch.setattr(backend_module, "list_strategies", list_active)
    meta = pd.DataFrame(
        {"board": ["主板"]},
        index=pd.MultiIndex.from_tuples([(TRADE_DATE, SYMBOLS[0])], names=["trade_date", "symbol"]),
    )
    monkeypatch.setattr(backend, "_build_meta", lambda *args, **kwargs: meta)
    loads: list[str] = []

    def load(data_dir: Path, name: str, **kwargs: Any) -> pd.DataFrame:
        loads.append(name)
        return pd.DataFrame(
            [[1.0, 1.0], [2.0, 2.0]], index=[PREV_DATE, TRADE_DATE], columns=SYMBOLS
        )

    monkeypatch.setattr(backend_module, "load_factor_values", load)
    panels_by_strategy: dict[str, dict[str, pd.DataFrame]] = {}

    class _Strategy:
        last_filter = None

        def __init__(
            self, config: Any, factor_panels: dict[str, pd.DataFrame], meta: pd.DataFrame
        ) -> None:
            self.name = config.name
            self.panels = factor_panels
            panels_by_strategy[self.name] = factor_panels

        def generate_signals(self, trade_date: date) -> list[Any]:
            if self.name == "alpha":
                self.panels["shared"].iloc[0, 0] = -999.0
            return []

    monkeypatch.setattr(backend_module, "ConfigurableStrategy", _Strategy)

    detail = backend.signals(_context())

    assert detail["failures"] == {}
    assert statuses == ["active"]
    assert Counter(loads) == Counter({"shared": 1, "coverage_a": 1, "coverage_b": 1})
    assert set(panels_by_strategy["alpha"]) == {"shared", "coverage_a"}
    assert set(panels_by_strategy["beta"]) == {"shared", "coverage_b"}
    assert panels_by_strategy["beta"]["shared"].iloc[0, 0] == 1.0


def test_build_meta_vectorized_limit_boundaries_and_preserves_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closes = {
        "600000.SH": [100.0, 110.0, 99.0],
        "000001.SZ": [100.0, 105.0, 99.75],
        "300001.SZ": [100.0, 120.0, 96.0],
        "688001.SH": [100.0, 120.0, 96.0],
        "430001.BJ": [100.0, 130.0, 91.0],
    }
    days = [date(2026, 10, 28), PREV_DATE, TRADE_DATE]
    long = pd.DataFrame(
        [
            {
                "date": day,
                "symbol": symbol,
                "close": values[index],
                "volume": 1_000,
                "amount": 10_000.0,
                "turnover_rate": 0.01,
                "isST": int(symbol == "000001.SZ"),
            }
            for symbol, values in closes.items()
            for index, day in enumerate(days)
        ]
    )
    original = long.copy(deep=True)
    backend = DefaultBackend(MagicMock(), tmp_path)
    _stub_meta_dependencies(backend, monkeypatch, list(closes))

    meta = backend._build_meta(list(closes), days[0], days[-1], long=long)

    pd.testing.assert_frame_equal(long, original)
    for symbol in closes:
        first = meta.loc[(days[0], symbol)]
        upper = meta.loc[(days[1], symbol)]
        lower = meta.loc[(days[2], symbol)]
        assert not first["limit_up"] and not first["limit_down"]
        assert upper["limit_up"] and not upper["limit_down"]
        assert lower["limit_down"] and not lower["limit_up"]
    assert bool(meta.loc[(TRADE_DATE, "000001.SZ"), "is_st"])
