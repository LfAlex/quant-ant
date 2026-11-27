"""M0 里程碑验收脚本。

验收条件（票 09）：
1. 任意股票任意日 OHLCV 与东财/baostock 对得上
2. 自算 qfq 与官方前复权序列的日收益率一致（绝对价只上报，见 quant/data/qfq_validation.py）
3. 退市股在库且可算收益到退市日

对照源不可用的样本一律记 `unverified` 并让验收返回非 0——跳过不等于通过。

用法：
  .venv/bin/python -m scripts.validate_m0
  .venv/bin/python -m scripts.validate_m0 --symbols 600519.SH 000001.SZ
  .venv/bin/python -m scripts.validate_m0 --sample-size 50
"""

from __future__ import annotations

import argparse
import random
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.adjust import AdjustmentEngine
from quant.data.delisting import (
    get_delisted_symbols,
    load_delisting,
    validate_delist_daily_continuity,
)
from quant.data.events import load_events
from quant.data.qfq_validation import (
    MIN_DAYS,
    RET_TOL,
    STATUS_MISMATCH,
    STATUS_OK,
    STATUS_UNVERIFIED,
    compare_qfq_series,
    local_qfq_series,
    reference_qfq_series,
)
from quant.data.store import read_daily

DATA_DIR = Path("data")
PRICE_THRESHOLD = 0.005


def validate_ohlcv_match(
    symbols: list[str],
    sample_dates: list[date],
) -> dict:
    """OHLCV 抽样校验：本地 vs 双源（AkShare 主源，baostock 补源）。

    对照不可用的样本计入 `unverified`，不再静默跳过——否则源端宕机会伪装成「零失败」。
    """
    from quant.data.ingestion.orchestrator import SourceOrchestrator

    orch = SourceOrchestrator()
    results = {"total": 0, "passed": 0, "failed": 0, "unverified": 0, "failures": []}

    try:
        for symbol in symbols:
            for dt in sample_dates:
                results["total"] += 1
                local_df = read_daily(DATA_DIR, symbol)
                if local_df is None or local_df.empty:
                    results["unverified"] += 1
                    continue

                row = local_df[local_df["date"] == dt]
                if row.empty:
                    results["unverified"] += 1
                    continue

                try:
                    source_df, _source = orch.fetch_daily(symbol, dt, dt)
                except Exception as exc:
                    results["unverified"] += 1
                    logger.warning("{} {} 对照源不可用：{}", symbol, dt, exc)
                    continue

                if source_df.empty:
                    results["unverified"] += 1
                    continue

                local_row = row.iloc[0]
                source_row = source_df.iloc[0]

                for col in ["open", "high", "low", "close"]:
                    local_val = float(local_row[col])
                    source_val = float(source_row[col])
                    if source_val == 0:
                        continue
                    diff = abs(local_val - source_val) / source_val
                    if diff > PRICE_THRESHOLD:
                        results["failed"] += 1
                        results["failures"].append(
                            {
                                "symbol": symbol,
                                "date": dt.isoformat(),
                                "field": col,
                                "local": local_val,
                                "source": source_val,
                                "diff_pct": round(diff * 100, 4),
                            }
                        )
                        break
                else:
                    results["passed"] += 1
    finally:
        orch.close()

    return results


def validate_qfq_accuracy(
    symbols: list[str],
    start: date,
    end: date,
    *,
    min_days: int = MIN_DAYS,
    ret_tol: float = RET_TOL,
) -> dict:
    """qfq 校验：本地自算前复权 vs baostock 官方前复权的日收益率一致性。

    绝对价因基准日不同会有常数级偏差，故不判定；对照序列缺失/样本过短 → unverified。
    """
    from quant.data.ingestion.baostock_adapter import BaostockAdapter

    results = {
        "total": 0,
        "passed": 0,
        "failed": 0,
        "unverified": 0,
        "max_ret_diff_pct": 0.0,
        "details": [],
    }

    bao = BaostockAdapter()
    try:
        for symbol in symbols:
            results["total"] += 1
            with get_conn() as conn:
                events = load_events(conn, symbol)
            engine = AdjustmentEngine(events)

            local = local_qfq_series(symbol, start, end, data_dir=DATA_DIR, engine=engine)
            try:
                reference = reference_qfq_series(bao, symbol, start, end)
            except Exception as exc:  # noqa: BLE001
                results["unverified"] += 1
                results["details"].append(
                    {
                        "symbol": symbol,
                        "status": STATUS_UNVERIFIED,
                        "reason": f"对照抓取失败：{exc!r}",
                    }
                )
                continue

            verdict = compare_qfq_series(local, reference, ret_tol=ret_tol, min_days=min_days)
            verdict["symbol"] = symbol
            verdict["n_events"] = len(events)
            results["details"].append(verdict)

            if verdict["status"] == STATUS_OK:
                results["passed"] += 1
            elif verdict["status"] == STATUS_MISMATCH:
                results["failed"] += 1
            else:
                results["unverified"] += 1

            if verdict["max_ret_diff_pct"] is not None:
                results["max_ret_diff_pct"] = max(
                    results["max_ret_diff_pct"], verdict["max_ret_diff_pct"]
                )
    finally:
        bao.logout()

    return results


def validate_delisted_stocks() -> dict:
    """退市股验收：在库且日线连续到退市日。"""
    results = {"total": 0, "passed": 0, "failed": 0, "failures": []}

    with get_conn() as conn:
        delisted = get_delisted_symbols(conn)
        delisting_records = load_delisting(conn)

    for symbol, delist_date in delisted.items():
        results["total"] += 1
        daily_df = read_daily(DATA_DIR, symbol)
        if daily_df is None or daily_df.empty:
            results["failed"] += 1
            results["failures"].append(
                {
                    "symbol": symbol,
                    "reason": "无日线数据",
                }
            )
            continue

        if not validate_delist_daily_continuity(daily_df, delist_date):
            results["failed"] += 1
            results["failures"].append(
                {
                    "symbol": symbol,
                    "reason": f"日线不连续到退市日 {delist_date}",
                }
            )
            continue

        record = next((r for r in delisting_records if r.symbol == symbol), None)
        if record is None:
            results["failed"] += 1
            results["failures"].append(
                {
                    "symbol": symbol,
                    "reason": "delisting_info 缺失",
                }
            )
            continue

        results["passed"] += 1

    return results


def _sample_dates(start: date, end: date, n: int) -> list[date]:
    with get_conn() as conn:
        from quant.data.calendar import is_trading_day

        dates = pd.bdate_range(start, end)
        trading = [d.date() for d in dates if is_trading_day(conn, d.date())]
    if len(trading) <= n:
        return trading
    return sorted(random.sample(trading, n))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    parser.add_argument("--sample-size", type=int, default=20, help="抽样日期数")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2020, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()

    setup_logger()
    logger.info("M0 验收开始")

    with get_conn() as conn:
        if args.symbols:
            symbols = args.symbols
        else:
            cur = conn.cursor()
            cur.execute("SELECT symbol FROM stock ORDER BY random() LIMIT 10")
            symbols = [row[0] for row in cur.fetchall()]
            cur.close()

    logger.info("抽样 {} 只股票", len(symbols))

    sample_dates = _sample_dates(args.start, args.end, args.sample_size)
    logger.info("抽样 {} 个交易日", len(sample_dates))

    logger.info("-- OHLCV 抽样校验 --")
    ohlcv = validate_ohlcv_match(symbols, sample_dates)
    logger.info(
        "  通过 {}/{}（{:.1f}%），未校验 {}（对照源不可用）",
        ohlcv["passed"],
        ohlcv["total"],
        ohlcv["passed"] / ohlcv["total"] * 100 if ohlcv["total"] > 0 else 0,
        ohlcv["unverified"],
    )
    if ohlcv["failures"]:
        logger.warning("  失败明细：{}", ohlcv["failures"][:5])

    logger.info("-- qfq 复权校验（收益率一致性）--")
    qfq = validate_qfq_accuracy(symbols, args.start, args.end)
    logger.info(
        "  标的 {}/{} 通过，不一致 {}，未校验 {}，最大收益率差 {:.4f}%",
        qfq["passed"],
        qfq["total"],
        qfq["failed"],
        qfq["unverified"],
        qfq["max_ret_diff_pct"],
    )
    for detail in qfq["details"]:
        if detail["status"] != STATUS_OK:
            logger.warning("  {} {}：{}", detail["symbol"], detail["status"], detail["reason"])

    logger.info("-- 退市股验收 --")
    delisted = validate_delisted_stocks()
    logger.info(
        "  通过 {}/{} ({:.1f}%)",
        delisted["passed"],
        delisted["total"],
        delisted["passed"] / delisted["total"] * 100 if delisted["total"] > 0 else 0,
    )
    if delisted["failures"]:
        logger.warning("  失败明细：{}", delisted["failures"][:5])

    unverified = ohlcv["unverified"] + qfq["unverified"]
    failed = ohlcv["failed"] + qfq["failed"] + delisted["failed"]
    if failed:
        logger.error("M0 验收未通过：{} 项对照不一致", failed)
        return 1
    if unverified:
        logger.error(
            "M0 验收不判定为通过：{} 项因对照源不可用而未校验（须源端可用后重跑）",
            unverified,
        )
        return 1
    empty_sections = [
        name
        for name, res in (("OHLCV 抽样", ohlcv), ("qfq 复权", qfq), ("退市股", delisted))
        if res["total"] == 0
    ]
    if empty_sections:
        logger.error(
            "M0 验收不判定为通过：{} 段落入样本为 0，等同未验（先补数据再重跑）",
            "、".join(empty_sections),
        )
        return 1
    logger.info("M0 验收通过！")
    return 0


if __name__ == "__main__":
    sys.exit(main())
