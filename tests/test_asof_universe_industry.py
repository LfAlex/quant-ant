"""票 96：指数成分与行业分类 as-of 口径。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from pydantic import ValidationError

import quant.api.repository as repository_module
import quant.pipeline.backend as backend_module
from quant.api.repository import PgRepository, _apply_universe_params
from quant.api.schemas import BacktestRunRequest
from quant.backtest.market_rules import default_rule_book
from quant.backtest.strategy_runner import StrategyRunSettings
from quant.data.index_members import store_member_snapshot
from quant.pipeline.backend import DefaultBackend

START = date(2020, 7, 1)
END = date(2021, 6, 30)
SYMBOL_2020 = "000001.SZ"
SYMBOL_2026 = "600000.SH"


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        self.calls.append((sql, params))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def cursor(self) -> _Cursor:
        return self._cursor


def _snapshot(tmp_path: Path, day: date, symbols: list[str]) -> None:
    raw = pd.DataFrame({"symbol": symbols, "name": symbols})
    store_member_snapshot(tmp_path, raw, snap_date=day, source="test")


def _config() -> SimpleNamespace:
    return SimpleNamespace(backtest=SimpleNamespace(benchmark="000300.SH"))


def _long(symbol: str) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": [START],
            "symbol": [symbol],
            "open": [9.0],
            "high": [11.0],
            "low": [8.0],
            "close": [10.0],
            "hfq_open": [18.0],
            "hfq_high": [22.0],
            "hfq_low": [16.0],
            "hfq_close": [20.0],
        }
    )


def _meta(symbol: str) -> pd.DataFrame:
    return pd.DataFrame(
        {"board": ["主板"]},
        index=pd.MultiIndex.from_tuples([(START, symbol)], names=["trade_date", "symbol"]),
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    backend: DefaultBackend,
    *,
    symbol: str,
) -> None:
    monkeypatch.setattr(backend, "_load_panels", lambda *args: {})
    monkeypatch.setattr(backend, "_load_long_prices", lambda *args: _long(symbol))
    monkeypatch.setattr(backend, "_build_meta", lambda *args, **kwargs: _meta(symbol))
    monkeypatch.setattr(backend, "_industry_version", lambda end: "2021-04-01")
    monkeypatch.setattr(
        backend_module,
        "load_index_daily",
        lambda *args: pd.DataFrame({"trade_date": [START], "close": [3000.0]}),
    )


def test_index_universe_uses_snapshot_asof_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _snapshot(tmp_path, date(2020, 6, 30), [SYMBOL_2020])
    _snapshot(tmp_path, date(2026, 6, 30), [SYMBOL_2026])
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    _wire(monkeypatch, backend, symbol=SYMBOL_2020)
    requested: list[list[str]] = []

    def fake_symbols(start: date, end: date, symbols: list[str]) -> list[str]:
        requested.append(list(symbols))
        return list(symbols)

    monkeypatch.setattr(backend, "_backtest_symbols", fake_symbols)

    _, _, bars, _ = backend.backtest_inputs(  # type: ignore[arg-type]
        _config(), START, END, universe_index="000300.SH"
    )

    assert requested == [[SYMBOL_2020]]
    assert SYMBOL_2026 not in requested[0]
    assert bars.attrs["universe"] == {
        "source": "index",
        "label": "000300.SH 成分（as-of 2020-06-30）",
        "index_code": "000300.SH",
        "member_snap_date": "2020-06-30",
        "size": 1,
        "industry_version": "2021-04-01",
    }


def test_index_universe_rejects_missing_snapshot(tmp_path: Path) -> None:
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="成分快照"):
        backend.backtest_inputs(  # type: ignore[arg-type]
            _config(), START, END, universe_index="000300.SH"
        )


def test_explicit_and_all_market_record_their_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    _wire(monkeypatch, backend, symbol=SYMBOL_2020)
    monkeypatch.setattr(backend, "_backtest_symbols", lambda *args: [SYMBOL_2020])

    _, _, explicit, _ = backend.backtest_inputs(  # type: ignore[arg-type]
        _config(), START, END, symbols=[SYMBOL_2020]
    )
    _, _, market, _ = backend.backtest_inputs(_config(), START, END)  # type: ignore[arg-type]

    assert explicit.attrs["universe"]["source"] == "explicit"
    assert explicit.attrs["universe"]["label"] == "指定股票列表"
    assert explicit.attrs["universe"]["member_snap_date"] is None
    assert market.attrs["universe"]["source"] == "all"
    assert market.attrs["universe"]["label"] == "全市场（按上市/退市过滤，非指数成分）"
    assert market.attrs["universe"]["index_code"] is None


def test_industry_panel_switches_at_effective_date(tmp_path: Path) -> None:
    rows = [
        (SYMBOL_2020, "电子", date(2021, 1, 1)),
        (SYMBOL_2020, "半导体", date(2021, 7, 1)),
    ]
    backend = DefaultBackend(_Conn(_Cursor(rows)), tmp_path)  # type: ignore[arg-type]

    panel = backend._industry_panel([SYMBOL_2020], date(2021, 6, 29), date(2021, 7, 1))

    assert panel.loc[date(2021, 6, 30), SYMBOL_2020] == "电子"
    assert panel.loc[date(2021, 7, 1), SYMBOL_2020] == "半导体"


def test_backtest_params_record_resolved_universe() -> None:
    params = {"all_market": True}
    _apply_universe_params(
        params,
        {
            "source": "index",
            "label": "000300.SH 成分（as-of 2020-06-30）",
            "index_code": "000300.SH",
            "member_snap_date": "2020-06-30",
            "size": 300,
            "industry_version": "2021-04-01",
        },
    )
    assert params == {
        "all_market": False,
        "universe_source": "index",
        "universe_label": "000300.SH 成分（as-of 2020-06-30）",
        "index_code": "000300.SH",
        "member_snap_date": "2020-06-30",
        "universe_size": 300,
        "industry_version": "2021-04-01",
    }


def test_execute_backtest_persists_universe_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Backend:
        def __init__(self, conn: Any, data_dir: Path) -> None:
            pass

        def backtest_inputs(self, *args: Any, **kwargs: Any) -> Any:
            assert kwargs["universe_index"] == "000300.SH"
            bars = _long(SYMBOL_2020)
            bars.attrs["universe"] = {
                "source": "index",
                "label": "000300.SH 成分（as-of 2020-06-30）",
                "index_code": "000300.SH",
                "member_snap_date": "2020-06-30",
                "size": 1,
                "industry_version": "2021-04-01",
            }
            return {}, pd.DataFrame(), bars, pd.DataFrame()

    repo = PgRepository(tmp_path, connect_fn=lambda: _Conn(_Cursor()))  # type: ignore[arg-type]
    monkeypatch.setattr(repository_module, "DefaultBackend", _Backend)
    monkeypatch.setattr(
        repository_module,
        "get_strategy",
        lambda conn, strategy_id: SimpleNamespace(
            name="测试策略",
            config=SimpleNamespace(backtest=SimpleNamespace(benchmark="000300.SH")),
        ),
    )
    monkeypatch.setattr(repository_module, "load_rule_book", lambda conn: default_rule_book())
    monkeypatch.setattr(repository_module.logger, "exception", lambda *args: None)
    captured: dict[str, Any] = {}

    def fake_finish(run_id: int, status: str, metrics: Any, *args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(repo, "_finish_run", fake_finish)

    repo._execute_backtest(
        12,
        7,
        StrategyRunSettings(start=START, end=END),
        "monthly",
        universe_index="000300.SH",
    )

    params = captured["params"]
    assert params["universe_source"] == "index"
    assert params["universe_label"] == "000300.SH 成分（as-of 2020-06-30）"
    assert params["index_code"] == "000300.SH"
    assert params["member_snap_date"] == "2020-06-30"
    assert params["industry_version"] == "2021-04-01"
    assert params["all_market"] is False


def test_backtest_request_validates_universe_index_conflicts() -> None:
    with pytest.raises(ValidationError, match="不能同时指定"):
        BacktestRunRequest(strategy_id=1, symbols=[SYMBOL_2020], universe_index="000300.SH")
    with pytest.raises(ValidationError, match="不能同时指定"):
        BacktestRunRequest(strategy_id=1, all_market=True, universe_index="000300.SH")
    with pytest.raises(ValidationError, match="指数代码格式错误"):
        BacktestRunRequest(strategy_id=1, universe_index="300")
    request = BacktestRunRequest(strategy_id=1, universe_index=" 000300.sh ")
    assert request.universe_index == "000300.SH"
