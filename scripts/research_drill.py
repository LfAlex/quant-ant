"""Run isolated research switch and rollback tests and retain local evidence."""

import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

CASES = (
    "tests/test_lab_publish_api.py::test_switch_drill",
    "tests/test_research_loop.py::test_full_loop_preview_publish_rollback",
)


def main() -> int:
    path = Path("data/reports/research_drill.sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        report = Path(tmp) / "results.xml"
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *CASES, f"--junitxml={report}"],
            check=False,
        )
        cases = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
        passed = (
            result.returncode == 0
            and len(cases) == len(CASES)
            and all(case.find("skipped") is None for case in cases)
        )
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS drills (
                id INTEGER PRIMARY KEY, executed_utc TEXT DEFAULT CURRENT_TIMESTAMP,
                cases TEXT, exit_code INTEGER, passed INTEGER, junit TEXT)"""
            )
            db.execute(
                "INSERT INTO drills(cases,exit_code,passed,junit) VALUES(?,?,?,?)",
                (
                    "\n".join(CASES),
                    result.returncode,
                    passed,
                    report.read_text() if report.exists() else None,
                ),
            )
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
