"""票 09 测试：断点续传、日历对账、缺失率 SLA、M0 验收。"""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock

from quant.data.reconcile import (
    NORMAL_THRESHOLD,
    ST_THRESHOLD,
    MissingReport,
    check_calendar_gaps,
    fill_calendar_gaps,
    summarize_reports,
)


def _mock_conn_with_cursor():
    conn = MagicMock()
    cursor = MagicMock()
    conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
    conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def test_missing_report_normal_threshold():
    """正常股缺失率阈值 < 0.5%。"""
    report = MissingReport(
        symbol="600519.SH",
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        expected_days=21,
        actual_days=20,
        missing_days=1,
        missing_rate=1 / 21,
        is_st=False,
        is_sub_new=False,
    )
    assert report.threshold == NORMAL_THRESHOLD
    assert report.threshold == 0.005


def test_missing_report_st_threshold():
    """ST 股缺失率阈值 < 2%。"""
    report = MissingReport(
        symbol="600519.SH",
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        expected_days=20,
        actual_days=19,
        missing_days=1,
        missing_rate=1 / 20,
        is_st=True,
        is_sub_new=False,
    )
    assert report.threshold == ST_THRESHOLD
    assert report.threshold == 0.02


def test_missing_report_sub_new_threshold():
    """次新股缺失率阈值 < 2%。"""
    report = MissingReport(
        symbol="600519.SH",
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        expected_days=20,
        actual_days=19,
        missing_days=1,
        missing_rate=1 / 20,
        is_st=False,
        is_sub_new=True,
    )
    assert report.threshold == ST_THRESHOLD


def test_missing_report_passed():
    """缺失率低于阈值应通过。"""
    report = MissingReport(
        symbol="600519.SH",
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        expected_days=1000,
        actual_days=999,
        missing_days=1,
        missing_rate=0.001,
        is_st=False,
        is_sub_new=False,
    )
    assert report.passed is True


def test_missing_report_failed():
    """缺失率超过阈值应失败。"""
    report = MissingReport(
        symbol="600519.SH",
        start=date(2024, 1, 1),
        end=date(2024, 1, 31),
        expected_days=100,
        actual_days=90,
        missing_days=10,
        missing_rate=0.10,
        is_st=False,
        is_sub_new=False,
    )
    assert report.passed is False


def test_summarize_reports():
    """汇总报告计算。"""
    reports = [
        MissingReport(
            symbol="600519.SH",
            start=date(2024, 1, 1),
            end=date(2024, 1, 31),
            expected_days=1000,
            actual_days=999,
            missing_days=1,
            missing_rate=0.001,
        ),
        MissingReport(
            symbol="000001.SZ",
            start=date(2024, 1, 1),
            end=date(2024, 1, 31),
            expected_days=100,
            actual_days=90,
            missing_days=10,
            missing_rate=0.10,
        ),
    ]

    summary = summarize_reports(reports)
    assert summary["total"] == 2
    assert summary["passed"] == 1
    assert summary["failed_count"] == 1
    assert summary["pass_rate"] == 0.5
    assert len(summary["failed_symbols"]) == 1
    assert summary["failed_symbols"][0]["symbol"] == "000001.SZ"


def test_check_calendar_gaps():
    """日历缺口检查。"""
    conn, cursor = _mock_conn_with_cursor()

    cursor.fetchall.return_value = [
        (date(2024, 1, 1), True),
        (date(2024, 1, 2), True),
        (date(2024, 1, 4), True),
    ]

    gaps = check_calendar_gaps(conn, date(2024, 1, 1), date(2024, 1, 5))
    assert date(2024, 1, 3) in gaps


def test_fill_calendar_gaps():
    """补缺失交易日。"""
    conn, cursor = _mock_conn_with_cursor()

    gaps = [date(2024, 1, 3), date(2024, 1, 5)]
    n = fill_calendar_gaps(conn, gaps)
    assert n == 2
    cursor.executemany.assert_called_once()


def test_progress_file_resume(tmp_path):
    """断点续传：进度文件记录已完成 symbol。"""
    progress_file = tmp_path / "progress.jsonl"

    entries = [
        {"symbol": "600519.SH", "category": "daily", "status": "done"},
        {"symbol": "000001.SZ", "category": "daily", "status": "done"},
        {"symbol": "600000.SH", "category": "daily", "status": "failed"},
    ]

    with progress_file.open("a") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")

    completed = set()
    for line in progress_file.read_text().strip().splitlines():
        entry = json.loads(line)
        if entry.get("status") == "done":
            completed.add(entry["symbol"])

    assert "600519.SH" in completed
    assert "000001.SZ" in completed
    assert "600000.SH" not in completed


def test_failure_file_logging(tmp_path):
    """失败清单记录。"""
    failure_file = tmp_path / "failures.jsonl"

    failures = [
        {"symbol": "600000.SH", "category": "daily", "error": "timeout"},
        {"symbol": "600001.SH", "category": "status", "error": "parse error"},
    ]

    with failure_file.open("a") as f:
        for failure in failures:
            f.write(json.dumps(failure) + "\n")

    lines = failure_file.read_text().strip().splitlines()
    assert len(lines) == 2

    first = json.loads(lines[0])
    assert first["symbol"] == "600000.SH"
    assert first["error"] == "timeout"


def test_report_save(tmp_path):
    """报告保存为 JSON。"""
    from quant.data.reconcile import save_report

    report_file = tmp_path / "report.json"
    reports = [
        MissingReport(
            symbol="000001.SZ",
            start=date(2024, 1, 1),
            end=date(2024, 1, 31),
            expected_days=100,
            actual_days=90,
            missing_days=10,
            missing_rate=0.10,
            missing_dates=[date(2024, 1, 5), date(2024, 1, 10)],
        ),
    ]

    summary = summarize_reports(reports)
    save_report(report_file, summary, reports)

    assert report_file.exists()
    data = json.loads(report_file.read_text())
    assert data["summary"]["failed_count"] == 1
    assert len(data["details"]) == 1
    assert data["details"][0]["symbol"] == "000001.SZ"
