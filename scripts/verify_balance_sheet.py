"""资产负债表入库值的异源核对：东财全市场快照 vs 新浪逐标的报表。

票 52 验收 1 的证据脚本。抽样 ≥50 只标的逐季比较 `资产总计` / `负债合计`，
容差默认 1%（两家口径可能因合并范围/追溯调整有微小差异）。

失败关闭：核对数不足、或出现超容差差异 ⇒ 非零退出。新浪取不到的标的计入
「未验证」并打印，不当作通过。

用法：
  .venv/bin/python -m scripts.verify_balance_sheet --periods 2026Q1 2025Q4 --samples 60
  .venv/bin/python -m scripts.verify_balance_sheet --periods 2026Q1 --symbols 600519.SH 000001.SZ
"""

from __future__ import annotations

import argparse
import random
import sys
from typing import Any

import akshare as ak
import pandas as pd

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.financial_parse import parse_cn_number, quarter_end_date

SINA_ASSETS = "资产总计"
SINA_LIAB = "负债合计"
SINA_REPORT_DATE = "报告日"


def _report_key(value: Any) -> str:
    """新浪报告日 → 'YYYYMMDD'（源偶尔给 9 位前缀，取末 8 位数字）。"""
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return digits[-8:] if len(digits) >= 8 else ""


def _to_sina_code(symbol: str) -> str | None:
    code, _, market = symbol.partition(".")
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(market)
    return None if prefix is None else f"{prefix}{code}"


def load_stored(
    conn: Any,
    periods: list[str],
    symbols: list[str] | None,
) -> pd.DataFrame:
    """每 (标的, 报告期) 取最新公告版本：同期多版本行的资产值实测一致（本脚本再核对）。"""
    sql = (
        "SELECT DISTINCT ON (symbol, report_period) "
        "       symbol, report_period, total_assets, total_liab, balance_source "
        "  FROM financial_report WHERE total_assets IS NOT NULL AND report_period = ANY(%s)"
    )
    params: list[Any] = [periods]
    if symbols:
        sql += " AND symbol = ANY(%s)"
        params.append(symbols)
    sql += " ORDER BY symbol, report_period, announce_date DESC"
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return pd.DataFrame(
        [
            {
                "symbol": str(row[0]),
                "report_period": str(row[1]),
                "total_assets": float(row[2]),
                "total_liab": float(row[3]),
                "balance_source": row[4],
            }
            for row in rows
        ]
    )


def sina_balance(code: str) -> pd.DataFrame:
    """新浪资产负债表（逐标的）；列名与报告日按源侧原样返回。"""
    frame = ak.stock_financial_report_sina(stock=code, symbol="资产负债表")
    if frame is None or frame.empty:
        return pd.DataFrame()
    return frame


def compare_rows(
    stored: pd.DataFrame,
    tolerance: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 (一致, 不一致, 未验证)。每标的一次调用，同一报告期共用结果。"""
    matched: list[dict[str, Any]] = []
    mismatched: list[dict[str, Any]] = []
    unverifiable: list[dict[str, Any]] = []

    for symbol, group in stored.groupby("symbol", sort=True):
        code = _to_sina_code(symbol)
        if code is None:
            unverifiable.append({"symbol": symbol, "reason": "无法映射新浪代码"})
            continue
        try:
            frame = sina_balance(code)
        except Exception as exc:  # noqa: BLE001 - 单标的失败只记未验证，不当作通过
            unverifiable.append({"symbol": symbol, "reason": f"抓取失败 {type(exc).__name__}"})
            continue
        if frame.empty or SINA_REPORT_DATE not in frame.columns:
            unverifiable.append({"symbol": symbol, "reason": "新浪返回空表或缺报告日列"})
            continue
        by_date: dict[str, Any] = {}
        duplicates: set[str] = set()
        for _, row in frame.iterrows():
            key = _report_key(row[SINA_REPORT_DATE])
            if not key:
                continue
            if key in by_date:
                duplicates.add(key)
                continue
            by_date[key] = row
        for record in group.to_dict("records"):
            period_date = quarter_end_date(str(record["report_period"]))
            if period_date in duplicates:
                unverifiable.append(
                    {
                        "symbol": symbol,
                        "report_period": record["report_period"],
                        "reason": "新浪该报告期有多行（合并/母公司未分列）",
                    }
                )
                continue
            row = by_date.get(period_date)
            if row is None:
                unverifiable.append(
                    {
                        "symbol": symbol,
                        "report_period": record["report_period"],
                        "reason": "新浪无该报告期",
                    }
                )
                continue
            assets = parse_cn_number(row.get(SINA_ASSETS))
            liab = parse_cn_number(row.get(SINA_LIAB))
            if assets is None or liab is None:
                unverifiable.append(
                    {
                        "symbol": symbol,
                        "report_period": record["report_period"],
                        "reason": "新浪缺资产/负债字段",
                    }
                )
                continue
            diff_assets = abs(assets - record["total_assets"]) / max(abs(assets), 1.0)
            diff_liab = abs(liab - record["total_liab"]) / max(abs(liab), 1.0)
            entry = {
                "symbol": symbol,
                "report_period": record["report_period"],
                "stored_assets": record["total_assets"],
                "sina_assets": assets,
                "stored_liab": record["total_liab"],
                "sina_liab": liab,
                "diff_assets": round(diff_assets, 6),
                "diff_liab": round(diff_liab, 6),
            }
            (mismatched if max(diff_assets, diff_liab) > tolerance else matched).append(entry)
    return matched, mismatched, unverifiable


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--periods", nargs="+", default=["2026Q1"], help="比对哪些报告期（如 2026Q1）"
    )
    parser.add_argument("--samples", type=int, default=60, help="抽多少只标的")
    parser.add_argument("--seed", type=int, default=52, help="抽样随机种子（可复现）")
    parser.add_argument("--tolerance", type=float, default=0.01, help="相对容差，默认 1%")
    parser.add_argument("--min-checked", type=int, default=50, help="少于这么多笔比对 ⇒ 判不通过")
    parser.add_argument("--symbols", nargs="*", help="显式标的列表（覆盖抽样）")
    args = parser.parse_args()
    setup_logger()

    with get_conn() as conn:
        stored = load_stored(conn, list(args.periods), list(args.symbols) if args.symbols else None)
    if stored.empty:
        logger.error("库里没有可比对的资产负债表数据（total_assets 全空？）：{}", args.periods)
        return 1

    if args.symbols:
        picked = stored
    else:
        symbols = sorted(stored["symbol"].unique())
        if args.samples > len(symbols):
            logger.warning("抽样数 {} 超过库里可用标的数 {}，全部纳入", args.samples, len(symbols))
            picked = stored
        else:
            chosen = set(random.Random(args.seed).sample(symbols, args.samples))
            picked = stored[stored["symbol"].isin(chosen)]
    logger.info(
        "比对 {} 只标的 / {} 笔报告期记录，容差 {}%",
        picked["symbol"].nunique(),
        len(picked),
        round(args.tolerance * 100, 2),
    )

    matched, mismatched, unverifiable = compare_rows(picked, args.tolerance)
    checked = len(matched) + len(mismatched)
    logger.info(
        "一致 {} 笔 / 不一致 {} 笔 / 未验证 {} 笔", len(matched), len(mismatched), len(unverifiable)
    )
    for entry in mismatched[:20]:
        logger.error(
            "不一致 {} {}：资产 库 {:,.0f} vs 新浪 {:,.0f}（差 {:.3%}）",
            entry["symbol"],
            entry["report_period"],
            entry["stored_assets"],
            entry["sina_assets"],
            entry["diff_assets"],
        )
        logger.error(
            "          {} {}：负债 库 {:,.0f} vs 新浪 {:,.0f}（差 {:.3%}）",
            entry["symbol"],
            entry["report_period"],
            entry["stored_liab"],
            entry["sina_liab"],
            entry["diff_liab"],
        )
    reasons: dict[str, int] = {}
    for entry in unverifiable:
        reasons[str(entry["reason"])] = reasons.get(str(entry["reason"]), 0) + 1
    for reason, count in sorted(reasons.items(), key=lambda item: -item[1]):
        logger.warning("未验证 {} 笔：{}", count, reason)

    if mismatched:
        logger.error("存在超容差差异 ⇒ 核对不通过")
        return 1
    if checked < args.min_checked:
        logger.error("有效比对 {} 笔 < 下限 {} ⇒ 证据不足，不判通过", checked, args.min_checked)
        return 1
    if len(unverifiable) > checked:
        logger.error("未验证笔数 {} 超过已验证 {} ⇒ 覆盖率不足以判通过", len(unverifiable), checked)
        return 1
    logger.info("核对通过：抽样标的与新浪逐季一致（容差 {}%）", round(args.tolerance * 100, 2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
