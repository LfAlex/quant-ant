"""票 30 测试：资金流解析、另类数据刷新容错、流水线接入。"""

from __future__ import annotations

import multiprocessing as mp
import os
import signal
import time
from datetime import UTC, date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from psycopg.connection import Connection

from quant.data.adjust import CorporateEvent
from quant.data.fund_flow import FundFlowRecord
from quant.data.ingestion.alt_refresh import (
    AltRefreshCancelled,
    AltRefreshSettings,
    StalledFetch,
    _FundFlowJob,
    _iter_fund_flow_jobs,
    fetch_budget,
    refresh_alt_data,
)
from quant.data.ingestion.daily_sync import SyncSummary
from quant.data.ingestion.fund_flow_parse import (
    parse_amount,
    parse_fund_flow_history,
    parse_fund_flow_rank,
)
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext, PipelineSettings

T0 = date(2026, 10, 30)


def test_parse_amount_units() -> None:
    assert parse_amount("-4144.43万") == -41_444_300.0
    assert parse_amount("1.35亿") == 135_000_000.0
    assert parse_amount("5,963.29万") == 59_632_900.0
    assert parse_amount(123.0) == 123.0
    assert parse_amount("--") is None
    assert parse_amount(float("nan")) is None


def test_parse_fund_flow_rank_em() -> None:
    df = pd.DataFrame(
        {
            "代码": ["600519", "000001"],
            "名称": ["贵州茅台", "平安银行"],
            "今日主力净流入-净额": [1.2e8, -3.4e7],
        }
    )
    frame = parse_fund_flow_rank(df, T0, "akshare_em")
    assert frame["symbol"].tolist() == ["600519.SH", "000001.SZ"]
    assert frame["main_net_amount"].tolist() == [1.2e8, -3.4e7]
    assert (frame["trade_date"] == T0).all()
    assert set(frame["source"]) == {"akshare_em"}


def test_parse_fund_flow_rank_ths() -> None:
    df = pd.DataFrame(
        {
            "股票代码": ["688066", "300030"],
            "净额": ["-4144.43万", "1.35亿"],
        }
    )
    frame = parse_fund_flow_rank(df, T0, "akshare_ths")
    assert frame["symbol"].tolist() == ["688066.SH", "300030.SZ"]
    assert frame["main_net_amount"].tolist() == [-41_444_300.0, 135_000_000.0]


def test_parse_fund_flow_history_filters_range() -> None:
    df = pd.DataFrame(
        {
            "日期": ["2026-10-29", "2026-10-30", "2026-10-31"],
            "主力净流入-净额": [1e7, 2e7, 3e7],
        }
    )
    frame = parse_fund_flow_history(df, "600519.SH", start=T0, end=T0)
    assert len(frame) == 1
    assert frame.iloc[0]["trade_date"] == T0
    assert frame.iloc[0]["main_net_amount"] == 2e7
    assert frame.iloc[0]["symbol"] == "600519.SH"


class FakeAltSource:
    """另类数据替身：可按数据集注入失败。"""

    def __init__(self, *, failing: set[str] | None = None) -> None:
        self.failing = set(failing or ())
        self.calls: list[str] = []
        self.fund_flow_history_calls: list[tuple[str, date, date]] = []
        self.closed = False

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        if name in self.failing:
            raise RuntimeError(f"{name} boom")

    def fund_flow(self, trade_date: date) -> list:
        self._enter("fund_flow")
        from quant.data.fund_flow import FundFlowRecord

        return [FundFlowRecord(trade_date=trade_date, symbol="600519.SH", main_net_amount=1e8)]

    def fund_flow_history(self, symbol: str, start: date, end: date) -> list:
        self.fund_flow_history_calls.append((symbol, start, end))
        self._enter(f"fund_flow_history:{symbol}")
        from quant.data.fund_flow import FundFlowRecord

        return [
            FundFlowRecord(trade_date=start, symbol=symbol, main_net_amount=1e8),
            FundFlowRecord(trade_date=end, symbol=symbol, main_net_amount=2e8),
        ]

    def limit_pool(self, trade_date: date) -> list:
        self._enter("limit_pool")
        return []

    def margin(self, trade_date: date) -> list:
        self._enter("margin")
        return []

    def top_traders(self, trade_date: date) -> list:
        self._enter("top_traders")
        return []

    def etf_share(self, trade_date: date) -> list:
        self._enter("etf_share")
        return []

    def events(self, symbol: str, start: date, end: date) -> list[CorporateEvent]:
        self._enter("events")
        return []

    def valuation(self, symbol: str, start: date, end: date) -> list:
        self._enter("valuation")
        return []

    def financials(self, symbol: str, start_year: int) -> tuple[list, str]:
        self._enter("financials")
        return [], "baostock"

    def industry(self) -> list:
        self._enter("industry")
        return []

    def close(self) -> None:
        self.closed = True


def _conn() -> MagicMock:
    conn = MagicMock(spec=Connection)
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn


def test_refresh_alt_data_isolates_failures(tmp_path: Path) -> None:
    conn = _conn()
    source = FakeAltSource(failing={"margin", "industry"})
    settings = AltRefreshSettings(symbol_limit=2, marker_path=tmp_path / "marker.json")

    result = refresh_alt_data(
        conn, T0, ["600519.SH", "000001.SZ"], source=source, settings=settings
    )

    assert set(result.failures) == {"margin", "industry"}
    assert "fund_flow" in result.refreshed
    assert source.fund_flow_history_calls == []
    assert "events" in result.refreshed
    assert "top_traders" in result.refreshed
    # 单项失败不影响其余数据集
    assert source.calls.count("events") == 2
    # 周级刷新会写 marker
    assert (tmp_path / "marker.json").exists()


def test_refresh_alt_data_skips_successful_units_and_audits_partial_failure(
    tmp_path: Path,
) -> None:
    source = FakeAltSource(failing={"margin"})
    work_items: list[tuple[str, str, int | None, str | None]] = []
    messages: list[str] = []
    settings = AltRefreshSettings(
        symbol_limit=0, weekly=False, marker_path=tmp_path / "marker.json"
    )

    conn = _conn()
    result = refresh_alt_data(
        conn,
        T0,
        ["600519.SH"],
        source=source,
        settings=settings,
        completed_channels={"fund_flow", "limit_pool"},
        on_work_item=lambda *args: work_items.append(args),
        on_progress=messages.append,
    )

    assert result.skipped[:2] == ["fund_flow", "limit_pool"]
    assert "fund_flow" not in source.calls
    assert "limit_pool" not in source.calls
    assert not any(item[0] in {"fund_flow", "limit_pool"} for item in work_items)
    assert ("margin", "running", None, None) in work_items
    assert any(
        item[0] == "margin" and item[1] == "failed" and "margin boom" in str(item[3])
        for item in work_items
    )
    assert any(
        item[0] == "top_traders" and item[1] == "succeeded" and item[3] is None
        for item in work_items
    )
    assert any("成功工作单元已跳过" in message for message in messages)
    assert conn.commit.call_count == 4
    conn.rollback.assert_called_once()


def test_fund_flow_backfill_uses_real_history_for_all_symbols(tmp_path: Path) -> None:
    conn = _conn()
    source = FakeAltSource()
    symbols = ["600519.SH", "000001.SZ", "300030.SZ"]
    settings = AltRefreshSettings(
        symbol_limit=1,
        fund_flow_backfill_days=30,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(conn, T0, symbols, source=source, settings=settings)

    start = T0 - timedelta(days=30)
    assert source.fund_flow_history_calls == [(symbol, start, T0) for symbol in symbols]
    assert "fund_flow" not in source.calls
    assert result.refreshed["fund_flow"] == 6
    cursor = conn.cursor.return_value.__enter__.return_value
    stored_rows = cursor.executemany.call_args_list[0].args[1]
    assert [row[0] for row in stored_rows] == [start, T0]


def test_fund_flow_backfill_isolates_symbol_failures(tmp_path: Path) -> None:
    conn = _conn()
    source = FakeAltSource(failing={"fund_flow_history:BAD.SZ"})
    symbols = ["600519.SH", "BAD.SZ", "000001.SZ"]
    settings = AltRefreshSettings(
        symbol_limit=1,
        fund_flow_backfill_days=30,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(conn, T0, symbols, source=source, settings=settings)

    assert list(result.failures) == ["fund_flow:BAD.SZ", "fund_flow"]
    assert "已处理全部 3/3 个缺口段；1 段失败" in result.failures["fund_flow"]
    assert "RuntimeError: fund_flow_history:BAD.SZ boom" in result.failures.values()
    assert len(source.fund_flow_history_calls) == 3
    assert result.refreshed["fund_flow"] == 4


class _TimeoutFundFlowSource(FakeAltSource):
    def fund_flow_history(self, symbol: str, start: date, end: date) -> list:
        if symbol == "BAD.SZ":
            self.fund_flow_history_calls.append((symbol, start, end))
            raise StalledFetch("资金流历史超过 1s 预算")
        return super().fund_flow_history(symbol, start, end)


def test_fund_flow_backfill_isolates_symbol_timeout(tmp_path: Path) -> None:
    source = _TimeoutFundFlowSource()
    settings = AltRefreshSettings(
        fund_flow_backfill_days=30,
        per_symbol_timeout=1,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(
        _conn(), T0, ["BAD.SZ", "000001.SZ"], source=source, settings=settings
    )

    assert "超过 1s 预算" in result.failures["fund_flow:BAD.SZ"]
    assert result.refreshed["fund_flow"] == 2
    assert len(source.fund_flow_history_calls) == 2
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_fund_flow_backfill_skips_symbols_with_complete_coverage(tmp_path: Path) -> None:
    source = FakeAltSource()
    symbols = ["600519.SH", "000001.SZ"]
    expected = {T0 - timedelta(days=1), T0}
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=1,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    with (
        patch("quant.data.ingestion.alt_refresh.open_days", return_value=expected),
        patch(
            "quant.data.ingestion.alt_refresh.load_fund_flow_dates",
            return_value={symbol: set(expected) for symbol in symbols},
        ),
    ):
        result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    assert source.fund_flow_history_calls == []
    assert result.refreshed["fund_flow"] == 0
    assert not any(key.startswith("fund_flow") for key in result.failures)


@pytest.mark.parametrize(
    ("covered", "expected_calls"),
    [
        (
            {date(2026, 10, 26), date(2026, 10, 27), date(2026, 10, 28)},
            [("600519.SH", date(2026, 10, 29), T0)],
        ),
        (
            {date(2026, 10, 27), date(2026, 10, 29)},
            [("600519.SH", date(2026, 10, 26), T0)],
        ),
    ],
    ids=["tail-gap", "scattered-gaps"],
)
def test_fund_flow_backfill_fetches_only_missing_segments(
    tmp_path: Path,
    covered: set[date],
    expected_calls: list[tuple[str, date, date]],
) -> None:
    source = FakeAltSource()
    expected = {date(2026, 10, 26) + timedelta(days=offset) for offset in range(5)}
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=4,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    with (
        patch("quant.data.ingestion.alt_refresh.open_days", return_value=expected),
        patch(
            "quant.data.ingestion.alt_refresh.load_fund_flow_dates",
            return_value={"600519.SH": covered},
        ),
    ):
        refresh_alt_data(_conn(), T0, ["600519.SH"], source=source, settings=settings)

    assert source.fund_flow_history_calls == expected_calls


def test_fund_flow_backfill_filters_existing_and_out_of_segment_dates(tmp_path: Path) -> None:
    existing_day = T0 - timedelta(days=1)
    outside_day = T0 + timedelta(days=1)

    class _NoisySource(FakeAltSource):
        def fund_flow_history(self, symbol: str, start: date, end: date) -> list:
            self.fund_flow_history_calls.append((symbol, start, end))
            return [
                FundFlowRecord(existing_day, symbol, 1.0),
                FundFlowRecord(T0, symbol, 2.0),
                FundFlowRecord(outside_day, symbol, 3.0),
            ]

    source = _NoisySource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=1,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )
    with (
        patch(
            "quant.data.ingestion.alt_refresh.open_days",
            return_value={existing_day, T0},
        ),
        patch(
            "quant.data.ingestion.alt_refresh.load_fund_flow_dates",
            return_value={"600519.SH": {existing_day}},
        ),
        patch(
            "quant.data.ingestion.alt_refresh.store_fund_flow",
            side_effect=lambda conn, records: len(records),
        ) as store,
    ):
        result = refresh_alt_data(_conn(), T0, ["600519.SH"], source=source, settings=settings)

    stored = store.call_args.args[1]
    assert [(record.trade_date, record.main_net_amount) for record in stored] == [(T0, 2.0)]
    assert result.refreshed["fund_flow"] == 1


def _controlled_fund_flow_job(source, job: _FundFlowJob) -> list[FundFlowRecord]:
    del source
    with Path(os.environ["ALT_TEST_WORKER_PIDS"]).open("a", encoding="utf-8") as handle:
        handle.write(f"{job.symbol} {os.getpid()}\n")
    if job.symbol == "BAD.SZ":
        time.sleep(30)
    return [FundFlowRecord(job.start, job.symbol, 1.0)]


def _worker_results(
    symbols: list[str], *, timeout: int = 15
) -> list[tuple[_FundFlowJob, str, list[FundFlowRecord] | None, str | None]]:
    jobs = [_FundFlowJob(symbol, T0, T0) for symbol in symbols]
    return list(
        _iter_fund_flow_jobs(
            jobs,
            workers=1,
            per_symbol_timeout=timeout,
            _job_runner=_controlled_fund_flow_job,
        )
    )


def test_fund_flow_workers_are_reused_between_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_log = tmp_path / "worker-pids.log"
    monkeypatch.setenv("ALT_TEST_WORKER_PIDS", str(pid_log))
    before = {child.pid for child in mp.active_children()}

    results = _worker_results(["600519.SH", "000001.SZ"])

    assert [item[1] for item in results] == ["ok", "ok"]
    pids = [int(line.split()[1]) for line in pid_log.read_text().splitlines()]
    assert len(pids) == 2
    assert pids[0] == pids[1]
    assert {child.pid for child in mp.active_children()} == before


def test_fund_flow_timeout_replaces_worker_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_log = tmp_path / "worker-pids.log"
    monkeypatch.setenv("ALT_TEST_WORKER_PIDS", str(pid_log))
    before = {child.pid for child in mp.active_children()}

    results = _worker_results(["BAD.SZ", "000001.SZ"], timeout=10)

    assert "超过 10s 预算" in (results[0][3] or "")
    assert results[1][1] == "ok"
    pids = [int(line.split()[1]) for line in pid_log.read_text().splitlines()]
    assert len(pids) == 2
    assert pids[0] != pids[1]
    assert {child.pid for child in mp.active_children()} == before


def test_fund_flow_consecutive_failures_degrade_without_dropping_symbols(tmp_path: Path) -> None:
    symbols = ["600519.SH", "000001.SZ", "300030.SZ", "000002.SZ", "601318.SH"]
    source = FakeAltSource(failing={f"fund_flow_history:{symbol}" for symbol in symbols})
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=3,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    with patch("quant.data.ingestion.alt_refresh.open_days", side_effect=ValueError("无日历")):
        result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    assert len(source.fund_flow_history_calls) == len(symbols)
    assert "已处理全部 5/5 个缺口段" in result.failures["fund_flow"]
    assert "5 段失败" in result.failures["fund_flow"]
    assert len([key for key in result.failures if key.startswith("fund_flow:")]) == 5
    assert result.details["fund_flow"]["processed_segments"] == 5
    assert result.details["fund_flow"]["failed_symbols"] == 5
    assert result.details["fund_flow"]["degraded_to_single_worker"] is True
    assert "fund_flow" not in source.calls


def test_fund_flow_aborts_after_confirmed_channel_failure(tmp_path: Path) -> None:
    symbols = ["600519.SH", "000001.SZ", "300030.SZ", "000002.SZ", "601318.SH"]
    source = FakeAltSource(failing={f"fund_flow_history:{symbol}" for symbol in symbols})
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=2,
        fund_flow_abort_failures=2,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    details = result.details["fund_flow"]
    assert details["aborted"] is True
    assert details["processed_segments"] == 2
    assert details["aborted_remaining_segments"] == 3
    assert "疑似不可用" in result.failures["fund_flow"]
    assert len(source.fund_flow_history_calls) == 2


def test_fund_flow_abort_fills_latest_day_from_datacenter_snapshot(tmp_path: Path) -> None:
    symbols = ["600519.SH", "000001.SZ", "300030.SZ", "000002.SZ"]

    class _SnapshotSource(FakeAltSource):
        def __init__(self) -> None:
            super().__init__(failing={f"fund_flow_history:{symbol}" for symbol in symbols})
            self.snapshot_calls = 0

        def fund_flow_snapshot(self):
            self.snapshot_calls += 1
            return [
                FundFlowRecord(trade_date=T0, symbol="300030.SZ", main_net_amount=2e7),
                FundFlowRecord(trade_date=T0, symbol="000002.SZ", main_net_amount=-1e7),
            ]

    source = _SnapshotSource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=2,
        fund_flow_abort_failures=2,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    details = result.details["fund_flow"]
    assert details["aborted"] is True
    assert source.snapshot_calls == 1
    assert details["snapshot_date"] == T0.isoformat()
    assert details["snapshot_filled"] == 2
    assert "已用数据中心快照补齐" in result.failures["fund_flow"]


def test_fund_flow_merges_gaps_into_one_job_per_symbol(tmp_path: Path) -> None:
    symbols = ["600519.SH", "000001.SZ"]
    source = FakeAltSource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    assert result.details["fund_flow"]["total_segments"] == 2
    assert len(source.fund_flow_history_calls) == 2


def test_fund_flow_recovers_after_consecutive_failures_and_processes_empty_results(
    tmp_path: Path,
) -> None:
    class _RecoveringSource(FakeAltSource):
        def fund_flow_history(self, symbol: str, start: date, end: date) -> list:
            self.fund_flow_history_calls.append((symbol, start, end))
            if symbol in self.failing:
                raise RuntimeError("temporary source failure")
            return []

    symbols = ["600519.SH", "000001.SZ", "300030.SZ", "000002.SZ", "601318.SH"]
    source = _RecoveringSource(failing=set(symbols[:3]))
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=3,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    with patch("quant.data.ingestion.alt_refresh.open_days", side_effect=ValueError("无日历")):
        result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    assert len(source.fund_flow_history_calls) == 5
    assert result.details["fund_flow"]["failed_segments"] == 3
    assert result.details["fund_flow"]["empty_segments"] == 2
    assert result.details["fund_flow"]["processed_segments"] == 5
    assert len([key for key in result.failures if key.startswith("fund_flow:")]) == 3


def test_fund_flow_batch_switches_to_single_worker_without_losing_jobs(
    tmp_path: Path,
) -> None:
    symbols = [f"{index:06d}.SZ" for index in range(101)]
    source = FakeAltSource(failing={f"fund_flow_history:{symbol}" for symbol in symbols})
    worker_counts: list[int] = []

    def fake_iter(jobs, **kwargs):
        worker_counts.append(kwargs["workers"])
        for job in jobs:
            try:
                records = source.fund_flow_history(job.symbol, job.start, job.end)
            except Exception as exc:
                yield job, "error", None, f"{type(exc).__name__}: {exc}"
            else:
                yield job, "ok", records, None

    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=3,
        fund_flow_abort_failures=1000,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )
    with (
        patch("quant.data.ingestion.alt_refresh.DefaultAltDataSource", return_value=source),
        patch("quant.data.ingestion.alt_refresh._iter_fund_flow_jobs", side_effect=fake_iter),
        patch("quant.data.ingestion.alt_refresh.open_days", side_effect=ValueError("无日历")),
    ):
        result = refresh_alt_data(_conn(), T0, symbols, settings=settings)

    assert worker_counts == [4, 1]
    assert len(source.fund_flow_history_calls) == 101
    assert result.details["fund_flow"]["processed_segments"] == 101


def test_fund_flow_skips_backfill_during_channel_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta

    from quant.data.ingestion import alt_refresh

    source = FakeAltSource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )
    fetched: list[_FundFlowJob] = []

    def fake_iter(jobs, **kwargs):
        fetched.extend(jobs)
        return iter(())

    monkeypatch.setattr(
        alt_refresh,
        "load_channel_cooldown",
        lambda conn, channel: datetime.now(UTC) + timedelta(hours=3),
    )
    monkeypatch.setattr(alt_refresh, "_iter_fund_flow_jobs", fake_iter)
    with patch("quant.data.ingestion.alt_refresh.DefaultAltDataSource", return_value=source):
        result = refresh_alt_data(_conn(), T0, ["600519.SH"], settings=settings)

    assert fetched == []
    assert result.details["fund_flow"]["skipped_by_cooldown"] is True
    assert "冷却中" in result.failures["fund_flow"]


def test_fund_flow_snapshot_parses_datacenter_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    from quant.data.ingestion import akshare_adapter

    def _direct(fn, attempts=4, **kwargs):
        return fn(**kwargs)

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    requested: list[str] = []

    def _get(url, params, headers, timeout):
        requested.append(params["pageNumber"])
        if params["pageNumber"] == "1":
            return _Response(
                {
                    "result": {
                        "pages": 2,
                        "data": [
                            {
                                "SECUCODE": "600000.SH",
                                "TRADE_DATE": "2026-11-25 00:00:00",
                                "PRIME_INFLOW": 1.5e7,
                            }
                        ],
                    }
                }
            )
        return _Response(
            {
                "result": {
                    "pages": 2,
                    "data": [
                        {
                            "SECUCODE": "000001.SZ",
                            "TRADE_DATE": "2026-11-25 00:00:00",
                            "PRIME_INFLOW": -2.0e6,
                        },
                        {"SECUCODE": "301002.SZ", "TRADE_DATE": "2026-11-25 00:00:00"},
                    ],
                }
            }
        )

    monkeypatch.setattr(akshare_adapter, "call_with_backoff", _direct)
    monkeypatch.setattr(akshare_adapter.requests, "get", _get)

    frame = akshare_adapter.AkShareAdapter(min_interval=0).fetch_fund_flow_snapshot()

    assert requested == ["1", "2"]
    assert list(frame.columns) == ["trade_date", "symbol", "main_net_amount", "source"]
    assert frame["symbol"].tolist() == ["600000.SH", "000001.SZ"]
    assert frame["trade_date"].iloc[0] == date(2026, 11, 25)
    assert set(frame["source"]) == {"em_datacenter"}


def test_fund_flow_reports_actual_symbol_day_coverage(tmp_path: Path) -> None:
    symbols = ["600519.SH", "000001.SZ"]
    source = FakeAltSource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )
    final_coverage = {symbol: {T0} for symbol in symbols}

    with (
        patch("quant.data.ingestion.alt_refresh.open_days", return_value={T0}),
        patch(
            "quant.data.ingestion.alt_refresh.load_fund_flow_dates",
            side_effect=[{}, final_coverage],
        ),
    ):
        result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    details = result.details["fund_flow"]
    assert details["expected_symbol_days"] == 2
    assert details["covered_symbol_days"] == 2
    assert details["coverage_pct"] == 100.0
    assert "fund_flow" not in result.failures


def test_fund_flow_empty_results_are_not_source_failures(tmp_path: Path) -> None:
    class _EmptySource(FakeAltSource):
        def fund_flow_history(self, symbol: str, start: date, end: date) -> list:
            self.fund_flow_history_calls.append((symbol, start, end))
            return []

    symbols = ["600519.SH", "000001.SZ", "300030.SZ", "000002.SZ", "601318.SH"]
    source = _EmptySource()
    settings = AltRefreshSettings(
        symbol_limit=0,
        fund_flow_backfill_days=30,
        max_consecutive_failures=3,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    with patch("quant.data.ingestion.alt_refresh.open_days", side_effect=ValueError("无日历")):
        result = refresh_alt_data(_conn(), T0, symbols, source=source, settings=settings)

    assert len(source.fund_flow_history_calls) == len(symbols)
    assert result.refreshed["fund_flow"] == 0
    assert not any(key.startswith("fund_flow") for key in result.failures)


@pytest.mark.parametrize("kind", ["fund_flow", "events", "valuation", "financials"])
def test_refresh_alt_data_cancellation_escapes_per_symbol_loops(tmp_path: Path, kind: str) -> None:
    symbols = ["600519.SH", "000001.SZ", "300030.SZ"]
    source = FakeAltSource()
    settings = AltRefreshSettings(
        symbol_limit=3,
        fund_flow_backfill_days=30 if kind == "fund_flow" else 0,
        weekly=kind == "financials",
        marker_path=tmp_path / "marker.json",
    )

    def should_cancel() -> bool:
        if kind == "fund_flow":
            return len(source.fund_flow_history_calls) >= 1
        return source.calls.count(kind) >= 1

    with (
        patch("quant.data.ingestion.alt_refresh.open_days", side_effect=ValueError("无日历")),
        pytest.raises(AltRefreshCancelled, match="已取消"),
    ):
        refresh_alt_data(
            _conn(),
            T0,
            symbols,
            source=source,
            settings=settings,
            should_cancel=should_cancel,
        )

    if kind == "fund_flow":
        assert len(source.fund_flow_history_calls) == 1
        assert "limit_pool" not in source.calls
    else:
        assert source.calls.count(kind) == 1
    if kind in {"events", "fund_flow"}:
        assert "valuation" not in source.calls
    if kind != "financials":
        assert "financials" not in source.calls
    assert source.closed


def test_refresh_alt_data_weekly_gate(tmp_path: Path) -> None:
    conn = _conn()
    marker = tmp_path / "marker.json"
    marker.write_text('{"last_weekly": "2026-10-30"}', encoding="utf-8")
    source = FakeAltSource()
    settings = AltRefreshSettings(symbol_limit=1, marker_path=marker)

    result = refresh_alt_data(conn, T0, ["600519.SH"], source=source, settings=settings)

    assert "financials" not in source.calls
    assert "financials" in result.skipped
    assert "industry" in result.skipped


class _StallingValuation(FakeAltSource):
    """估值接口对某只票卡死：真实场景是 akshare 的 requests 不带 socket 超时。"""

    def __init__(self, *, stall_on: str, seconds: float = 30.0) -> None:
        super().__init__()
        self.stall_on = stall_on
        self.seconds = seconds

    def valuation(self, symbol: str, start: date, end: date) -> list:
        self._enter("valuation")
        if symbol == self.stall_on:
            time.sleep(self.seconds)
        return []


def test_stalled_symbol_is_cut_by_per_symbol_budget(tmp_path: Path) -> None:
    """一只票卡死不能吃掉整夜：超时的计入 failures，其余标的继续。"""
    conn = _conn()
    source = _StallingValuation(stall_on="BAD.SZ")
    settings = AltRefreshSettings(
        symbol_limit=3,
        per_symbol_timeout=1,
        weekly=False,
        marker_path=tmp_path / "marker.json",
    )

    result = refresh_alt_data(
        conn, T0, ["600519.SH", "BAD.SZ", "000001.SZ"], source=source, settings=settings
    )

    assert list(result.failures) == ["valuation:BAD.SZ"]
    assert "超过 1s 预算" in result.failures["valuation:BAD.SZ"]
    # 卡死的那只之后的标的仍然被尝试：整步没有因为一次 stall 中断
    assert source.calls.count("valuation") == 3
    assert result.refreshed["valuation"] == 0
    # 定时器必须被取消，否则告警会在函数返回后自己炸出来
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_fetch_budget_is_cancelled_on_success() -> None:
    with fetch_budget(5):
        pass
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
    with pytest.raises(StalledFetch, match="预算"), fetch_budget(1):
        time.sleep(3)


@pytest.mark.parametrize("value", [True, -1, 1.5, 31, "invalid"])
def test_pipeline_rejects_invalid_fund_flow_backfill_days(value) -> None:
    with pytest.raises(ValueError, match="fund_flow_backfill_days"):
        PipelineSettings(fund_flow_backfill_days=value)


def test_ingest_survives_total_alt_refresh_failure(tmp_path: Path) -> None:
    backend = DefaultBackend(MagicMock(spec=Connection), tmp_path, PipelineSettings(alt_data=True))
    ctx = PipelineContext(trade_date=T0, data_snapshot_date=T0)

    with (
        patch.object(
            DefaultBackend,
            "_trading_symbols",
            return_value=[MagicMock(symbol="600519.SH", board="主板")],
        ),
        patch.object(DefaultBackend, "_daily_expected_days", return_value={}),
        patch(
            "quant.pipeline.backend.sync_symbols_parallel",
            return_value=SyncSummary(written=1, ok=1),
        ),
        patch("quant.pipeline.backend.refresh_alt_data", side_effect=RuntimeError("down")),
    ):
        detail = backend.ingest(ctx)

    assert detail["symbols"] == 1
    assert detail["written"] == 1
    assert detail["warn"] is True
    assert "alt:refresh" in detail["failures"]
    assert ctx.symbols == ["600519.SH"]


def test_backend_propagates_alt_cancellation_and_wires_callbacks(tmp_path: Path) -> None:
    backend = DefaultBackend(
        MagicMock(spec=Connection),
        tmp_path,
        PipelineSettings(alt_data=True),
        alt_completed_channels={"fund_flow"},
        on_alt_work_item=MagicMock(),
        on_ingest_progress=MagicMock(),
    )

    def cancel() -> bool:
        return True

    ctx = PipelineContext(trade_date=T0, data_snapshot_date=T0, should_cancel=cancel)

    with (
        patch(
            "quant.pipeline.backend.refresh_alt_data", side_effect=AltRefreshCancelled("取消")
        ) as refresh,
        pytest.raises(AltRefreshCancelled, match="取消"),
    ):
        backend._refresh_alt(ctx, ["600519.SH"], {})

    assert refresh.call_args.kwargs["should_cancel"] is cancel
    assert refresh.call_args.kwargs["completed_channels"] == {"fund_flow"}
    assert refresh.call_args.kwargs["on_work_item"] is backend.on_alt_work_item
    backend.conn.commit.assert_not_called()


def test_main_net_flow_5d_non_null_in_recent_window() -> None:
    from quant.factor.engine import FactorData
    from quant.factor.factors.main_net_flow import main_net_flow_5d

    dates = pd.bdate_range(end="2026-10-30", periods=5)
    symbols = ["600519.SH", "000001.SZ"]
    flow = pd.DataFrame([[1e8, -2e7]] * len(dates), index=dates, columns=symbols)
    circ_mv = pd.DataFrame([[2e12, 3e11]] * len(dates), index=dates, columns=symbols)

    values = main_net_flow_5d(FactorData(main_net_flow=flow, circ_mv=circ_mv), {"window": 5})

    assert values.loc[dates[-1]].notna().all()
    assert abs(values.loc[dates[-1], "600519.SH"] - (5e8 / 2e12)) < 1e-12
