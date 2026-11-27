"""票 32 测试：成分月度快照 + M2 验收 CLI。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant.backtest import m2_cli, run_anchor
from quant.backtest.m2_cli import (
    ReadinessReport,
    assess_data_readiness,
    run_m2_cli,
)
from quant.data.index_members import (
    CSI300,
    load_member_snapshot,
    load_members,
    store_member_snapshot,
)
from quant.strategy.factory import factory_configs
from scripts.ingest_index_members import (
    ingest_monthly_snapshots,
    missing_months,
    monthly_snapshot_dates,
)


class _FakeCursor:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = rows

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, *args: object) -> None:
        return None

    def fetchall(self) -> list[tuple[object, ...]]:
        return list(self._rows)


class _FakeConn:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = rows

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self._rows)


# ---- 月度快照日期 ----


def test_monthly_snapshot_dates_use_last_trading_day() -> None:
    open_days = [day.date() for day in pd.bdate_range("2025-01-01", "2025-03-31")]
    dates = monthly_snapshot_dates(date(2025, 1, 1), date(2025, 3, 31), open_days)
    assert dates == [date(2025, 1, 31), date(2025, 2, 28), date(2025, 3, 31)]


def test_monthly_snapshot_dates_fallback_and_clamp() -> None:
    fallback = monthly_snapshot_dates(date(2025, 1, 15), date(2025, 2, 28))
    assert fallback == [date(2025, 1, 31), date(2025, 2, 28)]

    clamped = monthly_snapshot_dates(date(2025, 1, 15), date(2025, 2, 15))
    assert clamped == [date(2025, 1, 31), date(2025, 2, 15)]

    with pytest.raises(ValueError):
        monthly_snapshot_dates(date(2025, 3, 1), date(2025, 2, 1))


def test_missing_months_detects_absent_snapshot_files(tmp_path: Path) -> None:
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    (snapshots / "csi300_members_2025-01-31.parquet").write_bytes(b"")
    expected = [date(2025, 1, 31), date(2025, 2, 28), date(2025, 3, 31)]
    assert missing_months(tmp_path, expected) == [date(2025, 2, 28), date(2025, 3, 31)]


def test_ingest_monthly_snapshots_resume_and_force(tmp_path: Path) -> None:
    calls: list[date] = []

    def fetch(day: date) -> pd.DataFrame:
        calls.append(day)
        return pd.DataFrame(
            {
                "symbol": ["600000.SH", "000001.SZ"],
                "name": ["浦发银行", "平安银行"],
                "source": ["fake:hs300"] * 2,
            }
        )

    jan, feb = date(2025, 1, 31), date(2025, 2, 28)
    first = ingest_monthly_snapshots(tmp_path, [jan], fetch=fetch)
    assert first["fetched"] == [jan]
    assert calls == [jan]

    stored = load_member_snapshot(tmp_path, jan, CSI300)
    assert stored is not None
    assert sorted(stored["symbol"]) == ["000001.SZ", "600000.SH"]
    assert set(stored["source"]) == {"fake:hs300"}

    resumed = ingest_monthly_snapshots(tmp_path, [jan, feb], fetch=fetch)
    assert resumed["skipped"] == [jan]
    assert resumed["fetched"] == [feb]
    assert missing_months(tmp_path, [jan, feb]) == []

    forced = ingest_monthly_snapshots(tmp_path, [jan, feb], fetch=fetch, force=True)
    assert sorted(forced["fetched"]) == [jan, feb]
    assert forced["skipped"] == []


def test_ingest_monthly_snapshots_records_failures(tmp_path: Path) -> None:
    def fetch(day: date) -> pd.DataFrame:
        if day == date(2025, 2, 28):
            raise RuntimeError("baostock 超时")
        return pd.DataFrame({"symbol": ["600000.SH"], "source": ["fake:hs300"]})

    result = ingest_monthly_snapshots(
        tmp_path,
        [date(2025, 1, 31), date(2025, 2, 28), date(2025, 3, 31)],
        fetch=fetch,
    )
    assert result["fetched"] == [date(2025, 1, 31), date(2025, 3, 31)]
    assert result["failed"] == [date(2025, 2, 28)]
    assert missing_months(tmp_path, [date(2025, 2, 28)]) == [date(2025, 2, 28)]


# ---- 就绪检查 ----


def test_readiness_lists_missing_items_honestly(tmp_path: Path) -> None:
    conn = _FakeConn([("600000.SH",)])
    report = assess_data_readiness(
        conn, factory_configs(), tmp_path, date(2025, 1, 1), date(2025, 3, 31)
    )
    assert report.ready is False
    text = " | ".join(report.missing)
    assert "成分快照" in text
    assert "基准指数日线" in text
    assert "因子" in text
    assert report.details["universe_symbols"] == 1
    assert report.details["universe_coverage"] == 0.0


def test_run_m2_cli_writes_insufficient_report(tmp_path: Path) -> None:
    result = run_m2_cli(
        None,  # 数据不足时不会触碰数据库
        tmp_path,
        configs=factory_configs(),
        start=date(2025, 1, 1),
        end=date(2025, 3, 31),
        output_dir=tmp_path / "reports",
        version="test-sha",
        universe_symbols=[],
    )
    assert result.status == "insufficient_data"
    assert result.exit_code == 2
    assert result.report_path.exists()
    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert payload["status"] == "insufficient_data"
    assert payload["code_version"] == "test-sha"
    assert payload["data_snapshot_date"] == date.today().isoformat()
    assert payload["anchor"] is None
    assert payload["validation"] is None
    assert payload["readiness"]["missing"]


# ---- 完整编排（桩替换数据访问，真实锚点） ----


def _market() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.Series]:
    days = pd.bdate_range("2025-01-01", "2025-03-31")
    symbols = ["600000.SH", "000001.SZ", "600519.SH"]
    rng = np.random.default_rng(32)
    returns = 0.0003 + rng.normal(0, 0.01, size=(len(days), len(symbols)))
    close = pd.DataFrame(10 * np.exp(np.cumsum(returns, axis=0)), index=days, columns=symbols)
    long = pd.DataFrame(
        [
            {
                "date": day.date(),
                "symbol": symbol,
                "qfq_open": float(close.at[day, symbol]) * 0.999,
                "qfq_high": float(close.at[day, symbol]) * 1.01,
                "qfq_low": float(close.at[day, symbol]) * 0.99,
                "qfq_close": float(close.at[day, symbol]),
                "volume": 1_000_000.0,
            }
            for day in days
            for symbol in symbols
        ]
    )
    meta = pd.DataFrame(
        index=pd.MultiIndex.from_product([days, symbols], names=["trade_date", "symbol"])
    )
    benchmark_close = close.mean(axis=1) * 300
    benchmark_frame = pd.DataFrame(
        {"trade_date": [d.date() for d in days], "close": benchmark_close.to_numpy()}
    )
    members = pd.DataFrame({"snap_date": [date(2025, 1, 2)] * len(symbols), "symbol": symbols})
    return long, meta, benchmark_frame, members


class _StubBackend:
    def __init__(self, conn: object, data_dir: Path) -> None:
        self.long, self.meta, _, _ = _market()

    def _backtest_symbols(self, start: date, end: date) -> list[str]:
        return ["600000.SH", "000001.SZ", "600519.SH"]

    def _load_long_prices(self, symbols: list[str], start: date, end: date) -> pd.DataFrame:
        return self.long

    def _build_meta(
        self,
        symbols: list[str],
        start: date,
        end: date,
        *,
        long: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        return self.meta


class _FakeBase:
    def metrics_dict(self) -> dict[str, float]:
        return {"total_return": 0.12}


class _FakeVersion:
    def to_dict(self) -> dict[str, int]:
        return {"strategy_id": 1, "version": 1, "config_hash": "abc"}


class _FakeM2Report:
    def __init__(self, config: object) -> None:
        self.config = config
        self.version = _FakeVersion()
        self.base = _FakeBase()
        self.checks = {"single_factor": SimpleNamespace(status="pass")}

    def to_dict(self) -> dict[str, object]:
        return {"passed": True, "checklist": []}


def test_run_m2_cli_full_path_wires_anchor_and_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = factory_configs()[0]
    _, _, benchmark_frame, members = _market()

    monkeypatch.setattr(m2_cli, "DefaultBackend", _StubBackend)
    monkeypatch.setattr(
        m2_cli,
        "assess_data_readiness",
        lambda *args, **kwargs: ReadinessReport(
            ready=True,
            missing=[],
            details={
                "member_snapshots": ["2025-01-31"],
                "benchmark_last": "2025-03-31",
                "factor_last": {config.factor_names[0]: "2025-03-28"},
            },
        ),
    )
    monkeypatch.setattr(m2_cli, "load_index_daily", lambda *args, **kwargs: benchmark_frame)
    monkeypatch.setattr(m2_cli, "load_members", lambda *args, **kwargs: members)
    monkeypatch.setattr(
        m2_cli,
        "load_factor_values",
        lambda root, name, **kwargs: pd.DataFrame(
            0.0, index=pd.bdate_range("2025-01-01", "2025-03-31"), columns=members["symbol"]
        ),
    )
    monkeypatch.setattr(
        m2_cli,
        "run_m2_validation",
        lambda *args, **kwargs: SimpleNamespace(
            reports=[_FakeM2Report(config)],
            passed=True,
            to_dict=lambda: {"passed": True, "checklist": []},
        ),
    )
    monkeypatch.setattr(m2_cli, "list_strategies", lambda *args, **kwargs: [])

    result = run_m2_cli(
        None,
        tmp_path,
        configs=[config],
        start=date(2025, 1, 1),
        end=date(2025, 3, 31),
        output_dir=tmp_path / "reports",
        anchor_threshold=0.5,
        version="test-sha",
        universe_symbols=[],
    )

    assert result.status == "ok"
    assert result.exit_code == 0
    anchor = result.payload["anchor"]
    assert anchor is not None
    assert anchor["threshold"] == 0.5
    assert -1.0 <= anchor["correlation"] <= 1.0
    comparison = result.payload["config_comparison"]
    assert len(comparison) == 1
    assert comparison[0]["name"] == config.name
    assert comparison[0]["metrics"] == {"total_return": 0.12}

    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert payload["code_version"] == "test-sha"
    assert payload["data_snapshot_date"] == "2025-03-31"
    assert payload["status"] == "ok"
    assert payload["anchor"]["passed"] is True


# ---- 锚点读取历史成分快照 ----


def test_anchor_reads_members_from_snapshots(tmp_path: Path) -> None:
    jan, feb = date(2025, 1, 2), date(2025, 2, 3)
    store_member_snapshot(
        tmp_path,
        pd.DataFrame({"symbol": ["600000.SH", "000001.SZ"], "source": ["fake:hs300"] * 2}),
        snap_date=jan,
    )
    store_member_snapshot(
        tmp_path,
        pd.DataFrame({"symbol": ["600000.SH"], "source": ["fake:hs300"]}),
        snap_date=feb,
    )
    members = load_members(tmp_path)
    assert sorted(set(members["snap_date"])) == [jan, feb]

    days = pd.bdate_range("2025-01-02", "2025-02-28")
    bars = pd.DataFrame(
        [
            {
                "trade_date": day,
                "symbol": symbol,
                "open": 10.0,
                "close": 10.0,
                "volume": 1_000_000.0,
            }
            for day in days
            for symbol in ["600000.SH", "000001.SZ"]
        ]
    )
    benchmark = pd.Series(3000.0, index=days)
    result = run_anchor(
        bars,
        members,
        benchmark,
        start=days[0].date(),
        end=days[-1].date(),
        expected_size=None,
    )
    assert result.rebalances
    assert result.rebalances[0].n_members == 2
    assert result.rebalances[-1].n_members == 1
