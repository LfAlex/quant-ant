"""票 39 测试：周报/月报数据组装、PDF 渲染与下载端点。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.reporting.pdf import (
    NA,
    _money,
    _num,
    _pct,
    render_report_pdf,
)
from quant.reporting.report import (
    ReportError,
    build_report,
    data_snapshot,
    factor_ranking,
    period_bounds,
    signal_changes,
)

DAY = date(2026, 10, 30)


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self._rows: list[tuple[Any, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        text = " ".join(sql.split())
        if "FROM strategy_config" in text:
            self._rows = [(2, "institution_cluster", 3, "manual", "manual", {}, None, None)]
        elif "FROM backtest_run" in text:
            self._rows = [
                (
                    1,
                    "done",
                    {
                        "annualized_return": 0.152,
                        "sharpe_ratio": 1.1,
                        "max_drawdown": -0.187,
                    },
                    {},
                    None,
                )
            ]
        elif "FROM strategy_signal" in text and "BETWEEN" in text:
            self._rows = [(DAY, "600000.SH"), (DAY, "000001.SZ")]
        elif "FROM strategy_signal" in text:
            self._rows = [(date(2026, 10, 23), "600000.SH"), (date(2026, 10, 23), "300750.SZ")]
        elif "FROM factor_lifecycle_log" in text and "GROUP BY" in text:
            self._rows = [("momentum_20", DAY)]
        elif "FROM factor_lifecycle_log" in text:
            self._rows = [
                (
                    {
                        "recent": [
                            {"month": "2026-10", "rank_ic": 0.041, "ir": 0.52},
                        ]
                    },
                )
            ]
        elif "FROM pipeline_run" in text:
            self._rows = [(date(2026, 10, 30),)]
        else:
            self._rows = []

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)


def test_period_bounds_weekly_and_monthly() -> None:
    assert period_bounds("weekly", DAY) == (date(2026, 10, 26), DAY)
    assert period_bounds("weekly", date(2026, 10, 26)) == (date(2026, 10, 26), date(2026, 10, 26))
    assert period_bounds("monthly", DAY) == (date(2026, 10, 1), DAY)


def test_period_bounds_rejects_unknown_kind() -> None:
    with pytest.raises(ReportError):
        period_bounds("quarterly", DAY)


def test_signal_changes_diff_against_previous_day() -> None:
    changes = signal_changes(
        _FakeConn(),
        date(2026, 10, 26),
        DAY,
        [{"strategy_id": 2, "name": "institution_cluster", "version": 3}],
    )
    row = changes[0]
    assert row["days"] == 1
    assert row["previous_date"] == "2026-10-23"
    assert row["added"] == ["000001.SZ"]
    assert row["removed"] == ["300750.SZ"]
    assert row["current"] == ["000001.SZ", "600000.SH"]


def test_factor_ranking_sorts_by_rank_ic() -> None:
    rows = factor_ranking(_FakeConn())
    assert rows[0]["factor_name"] == "momentum_20"
    assert rows[0]["rank_ic"] == pytest.approx(0.041)
    assert rows[0]["month"] == "2026-10"


def test_data_snapshot_falls_back_to_strategy_lineage() -> None:
    class _Cursor:
        sql = ""

        def __enter__(self) -> _Cursor:
            return self

        def __exit__(self, *_: Any) -> bool:
            return False

        def execute(self, sql: str, params: Any = None) -> None:
            self.sql = " ".join(sql.split())

        def fetchone(self) -> tuple[Any, ...] | None:
            if "FROM pipeline_run" in self.sql:
                return None
            return (date(2026, 10, 29),)

    class _Conn:
        def cursor(self) -> _Cursor:
            return _Cursor()

    assert data_snapshot(_Conn(), DAY) == date(2026, 10, 29)


def test_build_report_includes_snapshot_and_disclaimer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "quant.reporting.report.market_overview",
        lambda conn, day, data_dir: {
            "indexes": [{"name": "沪深300", "close": 3985.5, "pct_change": -1.39}],
            "breadth": {"up": 119, "down": 207, "flat": 0, "up_ratio": 0.365},
            "limit_stats": {"limit_up": 47, "limit_break": 31, "max_boards": 5},
            "sentiment": {"thermometer": 63.9, "stage": "发酵", "trend": "降温"},
        },
    )
    monkeypatch.setattr(
        "quant.reporting.report.limit_up_review",
        lambda conn, day, window=5: {
            "curve": [
                {
                    "trade_date": "2026-10-30",
                    "limit_up": 47,
                    "limit_break": 31,
                    "max_boards": 5,
                }
            ]
        },
    )
    report = build_report(_FakeConn(), Path("data"), "weekly", DAY)
    assert report["kind"] == "weekly"
    assert report["label"] == "周报"
    assert report["period"] == {"start": "2026-10-26", "end": "2026-10-30"}
    assert report["data_snapshot_date"] == "2026-10-30"
    assert report["strategies"][0]["name"] == "institution_cluster"
    assert report["market"]["breadth"]["up"] == 119
    assert "不构成任何投资建议" in report["disclaimer"]


def _sample_report() -> dict[str, Any]:
    return {
        "kind": "weekly",
        "label": "周报",
        "period": {"start": "2026-10-26", "end": "2026-10-30"},
        "generated_for": "2026-10-30",
        "data_snapshot_date": "2026-10-30",
        "market": {
            "indexes": [{"name": "沪深300", "close": 3985.5, "pct_change": -1.39}],
            "breadth": {"up": 119, "down": 207, "flat": 0, "up_ratio": 0.365},
            "limit_stats": {"limit_up": 47, "limit_break": 31, "max_boards": 5},
            "sentiment": {"thermometer": 63.9, "stage": "发酵", "trend": "降温"},
            "curve": [
                {
                    "trade_date": "2026-10-30",
                    "limit_up": 47,
                    "limit_break": 31,
                    "max_boards": 5,
                }
            ],
        },
        "strategies": [
            {
                "strategy_id": 2,
                "name": "institution_cluster",
                "version": 3,
                "metrics": {
                    "annualized_return": 0.152,
                    "sharpe_ratio": 1.1,
                    "max_drawdown": -0.187,
                },
                "params": {},
                "run_id": 1,
            }
        ],
        "changes": [
            {
                "strategy_id": 2,
                "name": "institution_cluster",
                "version": 3,
                "days": 1,
                "signal_count": 2,
                "latest_date": "2026-10-30",
                "previous_date": "2026-10-23",
                "added": ["000001.SZ"],
                "removed": ["300750.SZ"],
                "current": ["000001.SZ", "600000.SH"],
            }
        ],
        "factors": [
            {
                "factor_name": "momentum_20",
                "as_of": "2026-10-30",
                "month": "2026-10",
                "rank_ic": 0.041,
                "ir": 0.52,
            }
        ],
        "disclaimer": "本报告仅供个人研究复盘，不构成任何投资建议。",
    }


def test_missing_metrics_render_as_na() -> None:
    assert _num(None) == NA
    assert _pct(None) == NA
    assert _money(None) == NA
    assert _num("bad") == NA


def test_render_report_pdf_returns_valid_pdf() -> None:
    pdf = render_report_pdf(_sample_report())
    assert pdf.startswith(b"%PDF")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert len(pdf) > 2000
    assert b"/Type /Page" in pdf


def test_render_report_pdf_requires_kind() -> None:
    with pytest.raises(ValueError):
        render_report_pdf({"label": "周报"})


class FakeReportRepository:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, date | None]] = []

    def report(self, kind: str, trade_date: date | None = None) -> dict[str, Any]:
        self.calls.append((kind, trade_date))
        if self.fail:
            raise ReportError("数据库不可用")
        return _sample_report()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(create_app(FakeReportRepository(), static_dir=Path("/nonexistent-dist")))


def test_report_endpoint_returns_pdf(client: TestClient) -> None:
    response = client.get("/api/reports/weekly", params={"date": "2026-10-30"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == (
        'attachment; filename="weekly-2026-10-30.pdf"'
    )
    assert response.content.startswith(b"%PDF")


def test_report_endpoint_rejects_unknown_kind(client: TestClient) -> None:
    response = client.get("/api/reports/quarterly")
    assert response.status_code == 404
    assert "未知报表类型" in response.json()["detail"]


def test_report_endpoint_returns_structured_error() -> None:
    client = TestClient(
        create_app(FakeReportRepository(fail=True), static_dir=Path("/nonexistent-dist"))
    )
    response = client.get("/api/reports/monthly", params={"date": "2026-10-30"})
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "report_error"
    assert "数据库不可用" in detail["message"]
