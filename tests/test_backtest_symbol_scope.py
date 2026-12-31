from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import quant.api.repository as repository_module
import quant.pipeline.backend as backend_module
from quant.api.repository import PgRepository, _backtest_row, _normalize_backtest_scope
from quant.backtest.market_rules import default_rule_book
from quant.backtest.strategy_runner import StrategyRunSettings
from quant.pipeline.backend import DefaultBackend
from quant.strategy.config import BacktestParams

START = date(2024, 1, 1)
END = date(2024, 12, 31)
SYMBOLS = ["000001.SZ", "600000.SH"]


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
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

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


def _stored() -> SimpleNamespace:
    return SimpleNamespace(
        name="测试策略",
        config=SimpleNamespace(backtest=BacktestParams(start=START, end=END)),
    )


def test_normalize_backtest_scope_and_legacy_default() -> None:
    payload = {
        "symbols": " 000001.sz,600000.SH,000001.SZ ",
        "all_market": False,
        "rebalance": "weekly",
    }
    assert _normalize_backtest_scope(payload) == SYMBOLS
    assert payload == {"rebalance": "weekly"}
    assert _normalize_backtest_scope({}) is None
    assert _normalize_backtest_scope({"all_market": False}) is None
    assert _normalize_backtest_scope({"all_market": True}) is None


@pytest.mark.parametrize("payload", [{"symbols": []}, {"symbols": " , "}, {"symbols": None}])
def test_normalize_backtest_scope_rejects_empty_symbols(payload: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="symbols 不能为空"):
        _normalize_backtest_scope(payload)


def test_normalize_backtest_scope_rejects_invalid_or_conflicting_scope() -> None:
    with pytest.raises(ValueError, match="股票代码格式错误"):
        _normalize_backtest_scope({"symbols": ["BAD"]})
    with pytest.raises(ValueError, match="不能同时指定"):
        _normalize_backtest_scope({"symbols": SYMBOLS, "all_market": True})


def test_backtest_symbols_keeps_listing_checks_and_filters_requested(
    tmp_path: Path,
) -> None:
    cursor = _Cursor([("000001.SZ",), ("600000.SH",)])
    backend = DefaultBackend(_Conn(cursor), tmp_path)  # type: ignore[arg-type]

    result = backend._backtest_symbols(START, END, [" 000001.sz ", "600000.SH", "000001.SZ"])

    assert result == SYMBOLS
    sql, params = cursor.calls[0]
    assert "s.list_date <= %s" in sql
    assert "d.delist_date IS NULL OR d.delist_date > %s" in sql
    assert "s.symbol = ANY(%s)" in sql
    assert params == (END, START, SYMBOLS)


def test_backtest_symbols_rejects_empty_scope_without_query(tmp_path: Path) -> None:
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="股票范围为空"):
        backend._backtest_symbols(START, END, [])


def test_backtest_inputs_loads_only_requested_bars_and_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    config = SimpleNamespace(backtest=SimpleNamespace(benchmark="000300.SH"))
    long = pd.DataFrame(
        {
            "date": [START],
            "symbol": ["000001.SZ"],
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
    meta = pd.DataFrame(
        {"board": ["主板"]},
        index=pd.MultiIndex.from_tuples([(START, "000001.SZ")], names=["trade_date", "symbol"]),
    )
    benchmark = pd.DataFrame({"trade_date": [START], "close": [3000.0]})
    calls: list[tuple[str, list[str]]] = []

    def fake_symbols(start: date, end: date, symbols: list[str]) -> list[str]:
        calls.append(("universe", list(symbols)))
        return ["000001.SZ"]

    def fake_prices(symbols: list[str], start: date, end: date) -> pd.DataFrame:
        calls.append(("bars", list(symbols)))
        return long

    def fake_meta(
        symbols: list[str], start: date, end: date, *, long: pd.DataFrame
    ) -> pd.DataFrame:
        calls.append(("meta", list(symbols)))
        return meta

    monkeypatch.setattr(backend, "_backtest_symbols", fake_symbols)
    monkeypatch.setattr(backend, "_load_panels", lambda *args: {})
    monkeypatch.setattr(backend, "_load_long_prices", fake_prices)
    monkeypatch.setattr(backend, "_build_meta", fake_meta)
    monkeypatch.setattr(backend_module, "load_index_daily", lambda *args: benchmark)

    _, actual_meta, bars, _ = backend.backtest_inputs(  # type: ignore[arg-type]
        config, START, END, symbols=["000001.SZ"]
    )

    assert calls == [
        ("universe", ["000001.SZ"]),
        ("bars", ["000001.SZ"]),
        ("meta", ["000001.SZ"]),
    ]
    assert list(actual_meta.index.get_level_values("symbol")) == ["000001.SZ"]
    assert bars.iloc[0]["close"] == 20.0


def test_backtest_inputs_reports_no_valid_prices_without_market_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = DefaultBackend(None, tmp_path)  # type: ignore[arg-type]
    config = SimpleNamespace(backtest=SimpleNamespace(benchmark="000300.SH"))
    calls: list[list[str]] = []
    monkeypatch.setattr(backend, "_backtest_symbols", lambda start, end, symbols: symbols)
    monkeypatch.setattr(backend, "_load_panels", lambda *args: {})
    monkeypatch.setattr(
        backend,
        "_load_long_prices",
        lambda symbols, start, end: calls.append(list(symbols)) or pd.DataFrame(),
    )
    monkeypatch.setattr(backend, "_build_meta", lambda *args, **kwargs: pd.DataFrame())

    with pytest.raises(ValueError, match="指定股票.*无有效行情"):
        backend.backtest_inputs(  # type: ignore[arg-type]
            config, START, END, symbols=["000001.SZ"]
        )
    assert calls == [["000001.SZ"]]


def test_submit_backtest_persists_scope_and_passes_it_to_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = _Cursor([(12,)])
    repo = PgRepository(tmp_path, connect_fn=lambda: _Conn(cursor))  # type: ignore[arg-type]
    repo.task_service = SimpleNamespace(available=lambda conn: False)  # type: ignore[assignment]
    monkeypatch.setattr(repository_module, "get_strategy", lambda conn, strategy_id: _stored())
    monkeypatch.setattr(repository_module, "load_rule_book", lambda conn: default_rule_book())
    threads: list[SimpleNamespace] = []

    class _Thread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.started = False
            threads.append(SimpleNamespace(kwargs=kwargs))

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(repository_module.threading, "Thread", _Thread)

    result = repo.submit_backtest(
        7,
        {
            "symbols": [" 000001.sz ", "600000.SH", "000001.SZ"],
            "all_market": False,
            "confirm": False,
        },
    )
    repo.submit_backtest(7, {})

    assert result == {"run_id": 12, "status": "running"}
    first = threads[0].kwargs
    assert first["kwargs"] == {"symbols": SYMBOLS}
    assert threads[1].kwargs["kwargs"] == {"symbols": None}
    selected_params = json.loads(cursor.calls[0][1][1])
    default_params = json.loads(cursor.calls[1][1][1])
    assert selected_params["symbols"] == SYMBOLS
    assert selected_params["all_market"] is False
    assert default_params["symbols"] == []
    assert default_params["all_market"] is True


def test_execute_backtest_forwards_scope_to_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class _Backend:
        def __init__(self, conn: Any, data_dir: Path) -> None:
            pass

        def backtest_inputs(
            self,
            config: Any,
            start: date,
            end: date,
            *,
            symbols: list[str] | None = None,
        ) -> Any:
            captured["symbols"] = symbols
            raise RuntimeError("stop before strategy construction")

    conn = _Conn(_Cursor())
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)  # type: ignore[arg-type]
    monkeypatch.setattr(repository_module, "DefaultBackend", _Backend)
    monkeypatch.setattr(repository_module, "get_strategy", lambda conn, strategy_id: _stored())
    monkeypatch.setattr(repository_module, "load_rule_book", lambda conn: default_rule_book())
    monkeypatch.setattr(repository_module.logger, "exception", lambda *args: None)
    monkeypatch.setattr(repo, "_finish_run", lambda *args, **kwargs: None)

    repo._execute_backtest(
        12,
        7,
        StrategyRunSettings(start=START, end=END),
        "monthly",
        symbols=["000001.SZ"],
    )

    assert captured["symbols"] == ["000001.SZ"]


def test_execute_backtest_persists_error_summary_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Backend:
        def __init__(self, conn: Any, data_dir: Path) -> None:
            pass

        def backtest_inputs(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("第一行原因\n第二行细节")

    conn = _Conn(_Cursor())
    repo = PgRepository(tmp_path, connect_fn=lambda: conn)  # type: ignore[arg-type]
    monkeypatch.setattr(repository_module, "DefaultBackend", _Backend)
    monkeypatch.setattr(repository_module, "get_strategy", lambda conn, strategy_id: _stored())
    monkeypatch.setattr(repository_module, "load_rule_book", lambda conn: default_rule_book())
    monkeypatch.setattr(repository_module.logger, "exception", lambda *args: None)
    captured: dict[str, Any] = {}

    def fake_finish(run_id: int, status: str, metrics: Any, *args: Any, **kwargs: Any) -> None:
        captured.update(run_id=run_id, status=status, metrics=metrics, args=args, kwargs=kwargs)

    monkeypatch.setattr(repo, "_finish_run", fake_finish)

    repo._execute_backtest(12, 7, StrategyRunSettings(start=START, end=END), "monthly")

    assert captured["status"] == "failed"
    assert captured["metrics"] == {}
    assert captured["kwargs"]["error"] == "RuntimeError: 第一行原因"


def test_backtest_row_reads_error_column_with_legacy_metrics_fallback() -> None:
    assert (
        _backtest_row((12, 7, {}, "failed", None, None, None, "demo", "RuntimeError: boom"))[
            "error"
        ]
        == "RuntimeError: boom"
    )
    assert (
        _backtest_row(
            (13, 7, {}, "failed", None, {"error": "ValueError: old"}, None, "demo", None)
        )["error"]
        == "ValueError: old"
    )


def test_backtest_report_returns_failed_reason(tmp_path: Path) -> None:
    row = (12, 7, {}, "failed", None, None, None, "demo", "RuntimeError: boom")
    cursor = _Cursor([row])
    repo = PgRepository(tmp_path, connect_fn=lambda: _Conn(cursor))  # type: ignore[arg-type]

    report = repo.backtest_report(12)

    assert report["run"]["status"] == "failed"
    assert report["run"]["error"] == "RuntimeError: boom"


def test_submit_backtest_rejects_qfq_and_records_hfq(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from quant.data.adjust import AdjustModeForbidden

    cursor = _Cursor([(12,), (13,)])
    repo = PgRepository(tmp_path, connect_fn=lambda: _Conn(cursor))  # type: ignore[arg-type]
    repo.task_service = SimpleNamespace(available=lambda conn: False)  # type: ignore[assignment]
    monkeypatch.setattr(repository_module, "get_strategy", lambda conn, strategy_id: _stored())
    monkeypatch.setattr(repository_module, "load_rule_book", lambda conn: default_rule_book())

    class _Thread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            return None

    monkeypatch.setattr(repository_module.threading, "Thread", _Thread)

    with pytest.raises(AdjustModeForbidden, match="ADJUST_MODE_FORBIDDEN"):
        repo.submit_backtest(7, {"adjust": "qfq"})
    repo.submit_backtest(7, {"adjust": "hfq"})
    recorded = json.loads(cursor.calls[0][1][1])
    assert recorded["adjust"] == "hfq"
