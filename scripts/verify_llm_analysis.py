"""LLM 分析回主键验证 CLI（票 64）。

用法：
  .venv/bin/python -m scripts.verify_llm_analysis --date 2026-11-11
  .venv/bin/python -m scripts.verify_llm_analysis --date 2026-11-11 --symbol 600519.SH
  .venv/bin/python -m scripts.verify_llm_analysis --date 2026-11-11 --horizons 1,5,10

退出码：0 通过（mismatch 比例不超阈值）；2 超阈值；3 无可验证分析。
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.llm.store import (
    load_analyses,
    save_claim_checks,
    save_outcome_checks,
)
from quant.llm.verify import check_outcomes, verify_claims


def _parse_horizons(raw: str) -> tuple[int, ...]:
    values = tuple(int(item.strip()) for item in raw.split(",") if item.strip())
    return values or (1, 5, 10)


def _fmt(value: object) -> str:
    text = str(value)
    return text if len(text) <= 40 else text[:37] + "..."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--horizons", default="1,5,10")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args(argv)

    settings = get_settings()
    data_dir = Path(args.data_dir) if args.data_dir else Path(settings.data_dir)
    threshold = float(os.getenv("QUANT_LLM_VERIFY_THRESHOLD", "0.10"))
    horizons = _parse_horizons(args.horizons)

    with get_conn() as conn:
        analyses = load_analyses(conn, args.date, symbol=args.symbol)
        verifiable = [
            item for item in analyses if item.get("status") == "ok" and item.get("claims")
        ]
        if not verifiable:
            print(f"{args.date} 没有可验证的 LLM 分析（status=ok 且 claims 非空）")
            return 3

        checked = 0
        bad = 0
        advisory = 0
        problems: list[tuple[str, str, object, object, str]] = []
        outcome_rows: list[tuple[str, int, float | None, str]] = []

        for analysis in verifiable:
            checks = verify_claims(conn, data_dir, analysis)
            save_claim_checks(conn, analysis["analysis_id"], [item.to_dict() for item in checks])
            outcomes = check_outcomes(conn, data_dir, analysis, horizons=horizons)
            save_outcome_checks(conn, analysis["analysis_id"], outcomes)
            for item in checks:
                if (item.detail or "").startswith("advisory"):
                    advisory += 1
                    continue
                if item.verdict == "unsupported":
                    continue
                checked += 1
                if item.verdict in ("mismatch", "not_found"):
                    bad += 1
                    problems.append(
                        (
                            analysis["symbol"],
                            item.claim_path,
                            item.expected,
                            item.actual,
                            f"{item.verdict} · {item.cited_key}",
                        )
                    )
            for outcome in outcomes:
                outcome_rows.append(
                    (
                        analysis["symbol"],
                        int(outcome["horizon_days"]),
                        outcome.get("realized_return"),
                        str(outcome["verdict"]),
                    )
                )
        conn.commit()

    ratio = bad / checked if checked else 0.0
    print(
        f"可验证分析 {len(verifiable)} 条；断言 {checked} 条，mismatch/not_found {bad} 条，"
        f"advisory {advisory} 条；比例 {ratio:.2%}（阈值 {threshold:.0%}）"
    )

    if problems:
        print("\n不一致清单：")
        print(f"{'标的':<12}{'路径':<18}{'模型值':<22}{'主键值':<22}来源")
        for symbol, path, expected, actual, source in problems:
            print(f"{symbol:<12}{path:<18}{_fmt(expected):<22}{_fmt(actual):<22}{source}")
    else:
        print("\n没有 mismatch/not_found。")

    if outcome_rows:
        print("\nT+N 走势核对：")
        print(f"{'标的':<12}{'窗口':<6}{'收益':<10}结论")
        for symbol, horizon, realized, verdict in outcome_rows:
            realized_text = "—" if realized is None else f"{realized:+.2%}"
            print(f"{symbol:<12}T+{horizon:<4}{realized_text:<10}{verdict}")

    if not checked:
        print("\n没有可回主键验证的断言。")
        return 0
    if ratio > threshold:
        print(f"\n退出码 2：mismatch 比例 {ratio:.2%} 超过阈值 {threshold:.0%}")
        return 2
    print("\n退出码 0：通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
