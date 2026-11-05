"""复权价交叉校验：自算 qfq vs baostock 官方前复权序列。

判定口径见 quant/data/qfq_validation.py：两套实现的**日收益率必须一致**，
绝对价偏差只上报不判定。拿不到对照序列的标的一律记 `unverified` 并以非 0 退出。

用法：
  .venv/bin/python -m scripts.validate_qfq --symbols 600519.SH
  .venv/bin/python -m scripts.validate_qfq --symbols 600519.SH 000001.SZ \\
      --start 2024-01-01 --end 2024-12-31 --json /tmp/qfq.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.adjust import AdjustmentEngine
from quant.data.events import load_events
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.qfq_validation import (
    MIN_DAYS,
    RET_TOL,
    STATUS_MISMATCH,
    STATUS_OK,
    STATUS_UNVERIFIED,
    compare_qfq_series,
    ledger_cash_by_date,
    local_qfq_series,
    raw_close_series,
    reference_qfq_series,
    resolve_window,
)


def check_symbol(
    symbol: str,
    adapter: BaostockAdapter,
    args: argparse.Namespace,
    *,
    data_dir: Path,
) -> dict[str, Any]:
    """单只标的的 qfq 交叉校验。"""
    with get_conn() as conn:
        events = load_events(conn, symbol)
    engine = AdjustmentEngine(events)

    try:
        full_local = local_qfq_series(
            symbol, date(2000, 1, 1), date.today(), data_dir=data_dir, engine=engine
        )
        start, end = resolve_window(full_local, args.start, args.end)
    except ValueError as exc:
        return {"symbol": symbol, "status": STATUS_UNVERIFIED, "reason": str(exc)}

    local = local_qfq_series(symbol, start, end, data_dir=data_dir, engine=engine)
    try:
        reference = reference_qfq_series(adapter, symbol, start, end)
    except Exception as exc:  # noqa: BLE001 - 对照源失败必须显式暴露为未校验
        return {
            "symbol": symbol,
            "status": STATUS_UNVERIFIED,
            "reason": f"对照序列抓取失败：{type(exc).__name__}: {exc}",
            "start": start.isoformat(),
            "end": end.isoformat(),
        }

    verdict = compare_qfq_series(
        local,
        reference,
        ret_tol=args.ret_tol,
        min_days=args.min_days,
        raw_closes=raw_close_series(symbol, start, end, data_dir=data_dir),
        ledger_cash=ledger_cash_by_date(events),
    )
    verdict.update(
        {
            "symbol": symbol,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "n_events": len(events),
            "n_local": int(len(local)),
            "n_reference": int(len(reference)),
        }
    )
    return verdict


def report(symbol: str, verdict: dict[str, Any]) -> None:
    if verdict["status"] == STATUS_OK:
        logger.info(
            "{} 通过：{} 日对照，收益率差 ≤{}%，绝对价差 ≤{}%",
            symbol,
            verdict["n_common"],
            verdict["max_ret_diff_pct"],
            verdict["max_level_diff_pct"],
        )
    elif verdict["status"] == STATUS_MISMATCH:
        logger.error(
            "{} 不一致：{}；最大收益率差 {}%",
            symbol,
            verdict["reason"],
            verdict["max_ret_diff_pct"],
        )
        for row in verdict["mismatches"][:3]:
            logger.error("  {}", row)
            diagnosis = row.get("diagnosis")
            if diagnosis:
                logger.error(
                    "    {} {} → 每股加回缺口 {}（台账 {}），应为 {}",
                    row["date"],
                    diagnosis["cause"],
                    diagnosis["gap_per_share"],
                    diagnosis.get("ledger_cash", "-"),
                    diagnosis.get("expected_cash", "-"),
                )
    else:
        logger.warning("{} 未校验：{}", symbol, verdict["reason"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", required=True, help="校验 symbol 列表")
    parser.add_argument("--start", type=date.fromisoformat, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--ret-tol", type=float, default=RET_TOL, help="单日复权收益率差异阈值")
    parser.add_argument("--min-days", type=int, default=MIN_DAYS, help="最少共同交易日")
    parser.add_argument("--json", type=Path, default=None, help="明细输出路径")
    args = parser.parse_args()
    setup_logger()

    settings = get_settings()
    adapter = BaostockAdapter()
    rows: list[dict[str, Any]] = []
    try:
        for symbol in args.symbols:
            verdict = check_symbol(symbol, adapter, args, data_dir=settings.data_dir)
            rows.append(verdict)
            report(symbol, verdict)
    finally:
        adapter.logout()

    counts = {
        status: sum(1 for r in rows if r["status"] == status)
        for status in (STATUS_OK, STATUS_MISMATCH, STATUS_UNVERIFIED)
    }
    logger.info(
        "结论：通过 {} / 不一致 {} / 未校验 {}（共 {} 只）",
        counts[STATUS_OK],
        counts[STATUS_MISMATCH],
        counts[STATUS_UNVERIFIED],
        len(rows),
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"summary": counts, "rows": rows},
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        args.json.write_text(payload, encoding="utf-8")
        logger.info("明细已写入 {}", args.json)

    return 0 if counts[STATUS_MISMATCH] == 0 and counts[STATUS_UNVERIFIED] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
