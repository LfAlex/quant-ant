import json
import multiprocessing as mp
import os
import time
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data.ingestion.daily_sync import (
    ExactSyncCancelled,
    iter_symbols_exact_parallel,
    sync_symbol_exact,
)
from quant.data.ingestion.orchestrator import SourceOrchestrator
from quant.data.store import read_daily, read_daily_range, store_daily
from quant.tasks.ingest import execute_daily_ingest, normalize_ingest_params

SYMBOL = "000001.SZ"


def _frame(days, *, volume=100, tradestatus=1):
    days = list(days)
    return pd.DataFrame(
        {
            "date": days,
            "close": [10.0] * len(days),
            "volume": [volume] * len(days),
            "tradestatus": [tradestatus] * len(days),
        }
    )


def _controlled_test_worker(
    data_dir, log_dir, symbol, start, end, expected_days, connection, **kwargs
):
    with (Path(data_dir) / "worker-pids.log").open("a", encoding="utf-8") as stream:
        stream.write(f"{symbol} {os.getpid()}\n")
    if symbol == "000001.SZ":
        time.sleep(30)
    elif symbol == "000003.SZ":
        os._exit(7)
    elif symbol == "000004.SZ":
        time.sleep(0.4)
    else:
        time.sleep(0.05)
    store_daily(Path(data_dir), symbol, _frame([start]))
    connection.send(("ok", 1, None))


class _FakeOrchestrator:
    def __init__(self, result=None, error=None):
        self.result = result if result is not None else pd.DataFrame(columns=["date"])
        self.error = error
        self.calls = []
        self.closed = False

    def fetch_daily(self, symbol, start, end, expected_days=None):
        self.calls.append((symbol, start, end))
        if self.error is not None:
            raise self.error
        return self.result.copy(), "akshare"

    def close(self):
        self.closed = True


def test_read_daily_range_reads_only_intersecting_years(tmp_path, monkeypatch):
    store_daily(
        tmp_path,
        SYMBOL,
        _frame([date(2023, 12, 29), date(2024, 1, 2), date(2024, 12, 31), date(2025, 1, 2)]),
    )
    imported_read_parquet = pd.read_parquet
    reads = []

    def recording_read(path, *args, **kwargs):
        reads.append(Path(path))
        return imported_read_parquet(path, *args, **kwargs)

    monkeypatch.setattr("quant.data.store.pd.read_parquet", recording_read)
    result = read_daily_range(tmp_path, SYMBOL, date(2024, 1, 3), date(2024, 12, 30))

    assert [path.parent.name for path in reads] == ["year=2024"]
    assert result is not None and result.empty


def test_read_daily_range_filters_boundaries(tmp_path):
    days = [date(2024, 1, 1), date(2024, 1, 2), date(2024, 1, 3)]
    store_daily(tmp_path, SYMBOL, _frame(days))

    result = read_daily_range(tmp_path, SYMBOL, days[1], days[2])

    assert result is not None
    assert result["date"].tolist() == days[1:]


def test_exact_sync_fills_middle_gap_by_requesting_only_missing_day(tmp_path):
    start = date(2024, 1, 1)
    missing_day = date(2024, 1, 3)
    days = {start + timedelta(days=offset) for offset in range(5)}
    store_daily(tmp_path, SYMBOL, _frame(sorted(days - {missing_day})))
    orchestrator = _FakeOrchestrator(_frame(sorted(days)))

    item = sync_symbol_exact(orchestrator, tmp_path, SYMBOL, start, date(2024, 1, 5), days)

    assert item[2] == "ok"
    assert orchestrator.calls == [(SYMBOL, missing_day, missing_day)]
    stored = read_daily(tmp_path, SYMBOL)
    assert stored is not None
    assert set(stored["date"]) == days


def test_exact_sync_requests_only_consecutive_missing_segments(tmp_path):
    start = date(2024, 1, 1)
    days = {start + timedelta(days=offset) for offset in range(6)}
    covered = {date(2024, 1, 1), date(2024, 1, 4)}
    store_daily(tmp_path, SYMBOL, _frame(sorted(covered)))
    orchestrator = _FakeOrchestrator(_frame(sorted(days)))

    item = sync_symbol_exact(orchestrator, tmp_path, SYMBOL, start, date(2024, 1, 6), days)

    assert item[2] == "ok"
    assert orchestrator.calls == [
        (SYMBOL, date(2024, 1, 2), date(2024, 1, 3)),
        (SYMBOL, date(2024, 1, 5), date(2024, 1, 6)),
    ]
    stored = read_daily(tmp_path, SYMBOL)
    assert stored is not None
    assert set(stored["date"]) == days


def test_exact_sync_complete_suspended_zero_volume_rows_make_no_request(tmp_path):
    days = {date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)}
    store_daily(tmp_path, SYMBOL, _frame(sorted(days), volume=0, tradestatus=0))
    orchestrator = _FakeOrchestrator(error=AssertionError("不应发起外部请求"))

    item = sync_symbol_exact(
        orchestrator, tmp_path, SYMBOL, date(2024, 1, 1), date(2024, 1, 5), days
    )

    assert item == (SYMBOL, 0, "up-to-date")
    assert orchestrator.calls == []


def test_exact_sync_double_source_empty_is_failure(tmp_path):
    class EmptySource:
        def fetch_daily(self, symbol, start, end):
            return pd.DataFrame()

    orchestrator = SourceOrchestrator(
        primary=EmptySource(), fallback=EmptySource(), log_dir=tmp_path / "logs"
    )
    expected = {date(2024, 1, 2)}

    item = sync_symbol_exact(
        orchestrator, tmp_path, SYMBOL, date(2024, 1, 1), date(2024, 1, 3), expected
    )

    assert item[2].startswith("error: RuntimeError")
    assert "双源均失败" in item[2]


def test_orchestrator_keeps_primary_when_gap_refill_fails(tmp_path):
    primary_day = date(2024, 1, 2)
    missing_day = date(2024, 1, 3)
    primary_frame = _frame([primary_day])
    primary = MagicMock()
    primary.fetch_daily.return_value = primary_frame
    fallback = MagicMock()
    fallback.fetch_daily.side_effect = ConnectionError("fallback timeout")
    orchestrator = SourceOrchestrator(primary, fallback, log_dir=tmp_path)

    result, source = orchestrator.fetch_daily(
        SYMBOL,
        primary_day,
        missing_day,
        expected_days={primary_day, missing_day},
    )

    assert source == "akshare"
    pd.testing.assert_frame_equal(result, primary_frame)
    entries = [
        json.loads(line) for line in (tmp_path / "source_switches.jsonl").read_text().splitlines()
    ]
    assert [(entry["from"], entry["to"]) for entry in entries] == [
        ("akshare", "baostock"),
        ("baostock", "failed"),
    ]


def test_orchestrator_double_failure_reports_both_causes(tmp_path):
    primary = MagicMock()
    primary.fetch_daily.side_effect = ConnectionError("primary down")
    fallback = MagicMock()
    fallback.fetch_daily.side_effect = TimeoutError("fallback timeout")
    orchestrator = SourceOrchestrator(primary, fallback, log_dir=tmp_path)

    with pytest.raises(RuntimeError) as exc_info:
        orchestrator.fetch_daily(SYMBOL, date(2024, 1, 2), date(2024, 1, 2))

    message = str(exc_info.value)
    assert "双源均失败" in message
    assert "primary down" in message
    assert "fallback timeout" in message


def test_exact_sync_missing_after_refill_is_failure(tmp_path):
    expected = {date(2024, 1, 2), date(2024, 1, 3)}
    orchestrator = _FakeOrchestrator(_frame([date(2024, 1, 2)]))

    item = sync_symbol_exact(
        orchestrator, tmp_path, SYMBOL, date(2024, 1, 1), date(2024, 1, 3), expected
    )

    assert item[2].startswith("error: 回补后仍缺失 1 个交易日")
    assert "2024-01-03" in item[2]


def test_exact_sync_merges_fallback_suspension_rows(tmp_path):
    class Source:
        def __init__(self, result):
            self.result = result

        def fetch_daily(self, symbol, start, end):
            return self.result.copy()

    normal_day = date(2024, 1, 2)
    suspended_day = date(2024, 1, 3)
    fallback = _frame([normal_day, suspended_day])
    fallback["volume"] = [100, 0]
    fallback["tradestatus"] = [1, 0]
    orchestrator = SourceOrchestrator(
        primary=Source(_frame([normal_day])),
        fallback=Source(fallback),
        log_dir=tmp_path / "logs",
    )

    item = sync_symbol_exact(
        orchestrator,
        tmp_path,
        SYMBOL,
        date(2024, 1, 1),
        suspended_day,
        {normal_day, suspended_day},
    )

    assert item[2] == "ok"
    stored = read_daily(tmp_path, SYMBOL)
    assert stored is not None
    suspended = stored.loc[stored["date"] == suspended_day].iloc[0]
    assert suspended["volume"] == 0
    assert suspended["tradestatus"] == 0


class _FakeCursor:
    def __init__(self, list_dates, delist_dates):
        self.list_dates = list_dates
        self.delist_dates = delist_dates
        self.queries = []
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def execute(self, sql, params):
        self.queries.append((sql, params))
        assert "FROM stock" in sql
        assert "delisting_info" in sql
        self.rows = [
            (symbol, self.list_dates.get(symbol), self.delist_dates.get(symbol))
            for symbol in params[0]
            if symbol in self.list_dates
        ]

    def fetchall(self):
        return self.rows


class _FakeConnection:
    def __init__(self, list_dates, delist_dates=None):
        self.list_dates = list_dates
        self.delist_dates = delist_dates or {}
        self.cursors = []
        self.closed = False

    def cursor(self):
        cursor = _FakeCursor(self.list_dates, self.delist_dates)
        self.cursors.append(cursor)
        return cursor

    def close(self):
        self.closed = True


class _FakeTaskService:
    def __init__(self, occurrence_key=None, skipped=()):
        self.occurrence_key = occurrence_key
        self.skipped = list(skipped)
        self.work_records = []
        self.progress_messages = []
        self.terminal = None

    def work_items(self, task_id):
        return [{"unit_key": unit_key, "status": "skipped"} for unit_key in self.skipped]

    def get(self, task_id):
        return {"occurrence_key": self.occurrence_key}

    def progress(self, task_id, current, **kwargs):
        self.progress_messages.append(kwargs.get("message"))

    def should_cancel(self, task_id):
        return False

    def record_work_item(self, task_id, unit_key, kind, status, **kwargs):
        self.work_records.append((unit_key, status, kwargs))

    def cancelled(self, task_id, payload):
        self.terminal = ("cancelled", payload)

    def log(self, *args, **kwargs):
        pass

    def fail(self, task_id, error, payload):
        self.terminal = ("failed", payload, error)

    def succeed(self, task_id, payload):
        self.terminal = ("succeeded", payload)


def _execute_with_fakes(
    tmp_path,
    monkeypatch,
    *,
    start,
    end,
    calendar_days,
    list_date,
    occurrence_key=None,
    backfill_days=None,
    skipped=(),
    delist_date=None,
):
    orchestrator = _FakeOrchestrator(error=AssertionError("不应发起外部请求"))
    conn = _FakeConnection({SYMBOL: list_date}, {SYMBOL: delist_date} if delist_date else None)
    service = _FakeTaskService(occurrence_key, skipped)
    calendar_calls = []

    def fake_open_days(conn, window_start, window_end):
        calendar_calls.append((window_start, window_end))
        return set(calendar_days)

    monkeypatch.setattr("quant.tasks.ingest.open_days", fake_open_days)
    params = {
        "symbols": [SYMBOL],
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    if backfill_days is not None:
        params["backfill_days"] = backfill_days

    execute_daily_ingest(
        task_service=service,
        task_id=1,
        connect_fn=lambda: conn,
        data_dir=tmp_path,
        params=params,
    )
    return service, orchestrator, calendar_calls


def test_execute_excludes_days_before_listing(tmp_path, monkeypatch):
    listed = date(2024, 1, 3)
    store_daily(tmp_path, SYMBOL, _frame([listed]))

    service, orchestrator, _ = _execute_with_fakes(
        tmp_path,
        monkeypatch,
        start=date(2024, 1, 1),
        end=date(2024, 1, 3),
        calendar_days={date(2024, 1, 1), date(2024, 1, 2), listed},
        list_date=listed,
        occurrence_key="once",
    )

    assert service.terminal[0] == "succeeded"
    assert service.terminal[1]["up_to_date"] == 1
    assert orchestrator.calls == []


@pytest.mark.parametrize(
    ("occurrence_key", "expected_start"),
    [
        ("daily:2024-01-01", date(2023, 12, 27)),
        ("manual:1", date(2024, 1, 1)),
        ("once", date(2024, 1, 1)),
    ],
)
def test_execute_only_scheduled_single_day_expands_backfill_window(
    tmp_path, monkeypatch, occurrence_key, expected_start
):
    target = date(2024, 1, 1)
    store_daily(tmp_path, SYMBOL, _frame([target]))

    service, _, calendar_calls = _execute_with_fakes(
        tmp_path,
        monkeypatch,
        start=target,
        end=target,
        calendar_days={target},
        list_date=date(2000, 1, 1),
        occurrence_key=occurrence_key,
        backfill_days=5,
    )

    assert service.terminal[0] == "succeeded"
    assert calendar_calls == [(expected_start, target)]


def test_execute_retry_chain_success_remains_skipped(tmp_path, monkeypatch):
    service, orchestrator, calendar_calls = _execute_with_fakes(
        tmp_path,
        monkeypatch,
        start=date(2024, 1, 1),
        end=date(2024, 1, 1),
        calendar_days={date(2024, 1, 1)},
        list_date=date(2000, 1, 1),
        occurrence_key="once",
        skipped=[f"symbol:{SYMBOL}"],
    )

    assert service.terminal[0] == "succeeded"
    assert service.terminal[1]["skipped"] == 1
    assert service.work_records == []
    assert calendar_calls == []
    assert orchestrator.calls == []


def test_ingest_backfill_days_default_zero_and_validation():
    normalized = normalize_ingest_params({"symbols": [SYMBOL]})
    assert normalized["backfill_days"] == 30
    assert normalized["workers"] == 2
    assert normalized["symbol_timeout_seconds"] == 120
    assert normalize_ingest_params({"symbols": [SYMBOL], "backfill_days": 0})["backfill_days"] == 0
    assert normalize_ingest_params({"symbols": [SYMBOL], "workers": 4})["workers"] == 4
    with pytest.raises(ValueError, match="backfill_days"):
        normalize_ingest_params({"symbols": [SYMBOL], "backfill_days": -1})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("workers", 0),
        ("workers", 5),
        ("workers", True),
        ("workers", 1.5),
        ("symbol_timeout_seconds", 29),
        ("symbol_timeout_seconds", 1801),
        ("symbol_timeout_seconds", "slow"),
    ],
)
def test_ingest_rejects_invalid_parallel_limits(name, value):
    with pytest.raises(ValueError, match=name):
        normalize_ingest_params({"symbols": [SYMBOL], name: value})


def _parallel_results(tmp_path, symbols, *, workers=2, timeout=30):
    expected = {symbol: {date(2024, 1, 2)} for symbol in symbols}
    return list(
        iter_symbols_exact_parallel(
            tmp_path,
            symbols,
            date(2024, 1, 2),
            date(2024, 1, 2),
            expected,
            workers=workers,
            symbol_timeout_seconds=timeout,
            log_dir=tmp_path / "logs",
            _worker_target=_controlled_test_worker,
        )
    )


def test_exact_parallel_timeout_kills_worker_and_continues(tmp_path):
    before = {child.pid for child in mp.active_children()}
    started = time.monotonic()

    results = _parallel_results(tmp_path, [SYMBOL, "000002.SZ"], workers=1, timeout=10)

    assert time.monotonic() - started < 25
    assert results[0][0][0] == SYMBOL
    assert "单票抓取超过 10 秒" in results[0][0][2]
    assert results[1][0] == ("000002.SZ", 1, "ok")
    assert results[1][1]["remaining_days"] == 0
    lines = (tmp_path / "worker-pids.log").read_text().splitlines()
    pids = [int(line.split()[1]) for line in lines]
    assert len(pids) == 2
    assert pids[0] != pids[1]
    assert {child.pid for child in mp.active_children()} == before


def test_exact_parallel_abnormal_exit_is_isolated(tmp_path):
    results = _parallel_results(tmp_path, ["000003.SZ", "000002.SZ"], workers=1)

    assert "exitcode=7" in results[0][0][2]
    assert results[1][0][2] == "ok"


def test_exact_parallel_yields_completed_results_out_of_order(tmp_path):
    results = _parallel_results(tmp_path, ["000004.SZ", "000002.SZ"], workers=2)

    assert [item[0][0] for item in results] == ["000002.SZ", "000004.SZ"]
    assert all(item[0][2] == "ok" for item in results)


def test_exact_parallel_reuses_persistent_worker_between_symbols(tmp_path):
    results = _parallel_results(tmp_path, ["000002.SZ", "000005.SZ"], workers=1)

    assert all(item[0][2] == "ok" for item in results)
    lines = (tmp_path / "worker-pids.log").read_text().splitlines()
    pids = [int(line.split()[1]) for line in lines]
    assert len(pids) == 2
    assert pids[0] == pids[1]


def test_exact_parallel_accepts_four_workers(tmp_path):
    symbols = ["000002.SZ", "000004.SZ", "000005.SZ", "000006.SZ"]

    results = _parallel_results(tmp_path, symbols, workers=4)

    assert {item[0][0] for item in results} == set(symbols)
    assert all(item[0][2] == "ok" for item in results)


def test_execute_skips_delisted_before_window(tmp_path, monkeypatch):
    service, orchestrator, _ = _execute_with_fakes(
        tmp_path,
        monkeypatch,
        start=date(2024, 1, 3),
        end=date(2024, 1, 5),
        calendar_days={date(2024, 1, 3), date(2024, 1, 4)},
        list_date=date(2000, 1, 1),
        delist_date=date(2024, 1, 2),
        occurrence_key="once",
    )

    assert service.terminal[0] == "succeeded"
    assert service.terminal[1]["skipped"] == 1
    assert service.work_records[0][1] == "skipped"
    assert service.work_records[0][2]["result"]["reason"] == "窗口开始前已退市"
    assert orchestrator.calls == []


def test_execute_excludes_delisting_day_from_expected_and_fetch_window(tmp_path, monkeypatch):
    last_trade_day = date(2024, 1, 2)
    delisted = date(2024, 1, 3)
    store_daily(tmp_path, SYMBOL, _frame([last_trade_day]))

    service, orchestrator, _ = _execute_with_fakes(
        tmp_path,
        monkeypatch,
        start=date(2024, 1, 1),
        end=date(2024, 1, 5),
        calendar_days={last_trade_day, delisted, date(2024, 1, 4)},
        list_date=date(2000, 1, 1),
        delist_date=delisted,
        occurrence_key="once",
    )

    assert service.terminal[0] == "succeeded"
    assert service.terminal[1]["up_to_date"] == 1
    final = service.work_records[-1][2]["result"]
    assert final["expected_days"] == 1
    assert final["window_end"] == last_trade_day.isoformat()
    assert orchestrator.calls == []


def test_execute_cancellation_stops_parallel_iterator(tmp_path, monkeypatch):
    day = date(2024, 1, 2)
    conn = _FakeConnection({SYMBOL: date(2000, 1, 1)})
    service = _FakeTaskService("once")
    monkeypatch.setattr("quant.tasks.ingest.open_days", lambda *args: {day})

    def cancelled_results(**kwargs):
        raise ExactSyncCancelled
        yield

    monkeypatch.setattr(
        "quant.tasks.ingest.iter_symbols_exact_parallel",
        lambda *args, **kwargs: cancelled_results(),
    )

    execute_daily_ingest(
        task_service=service,
        task_id=1,
        connect_fn=lambda: conn,
        data_dir=tmp_path,
        params={"symbols": [SYMBOL], "start": day.isoformat(), "end": day.isoformat()},
    )

    assert service.terminal[0] == "cancelled"
