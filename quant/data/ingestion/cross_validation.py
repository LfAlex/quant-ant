"""双源交叉校验：抽样对比 AkShare 与 baostock 不复权日线。

阈值（详细设计 §5.6）：
- OHLC 价格差异 > 0.5% → 进审核队列
- 成交量或成交额差异 > 5% → 进审核队列
- 换手率数量级差 ≥ 30× → 进审核队列（两源分母本就不同，只看单位是否破，票 56）

对账报告落盘：logs/cross_validation_report.jsonl
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from quant.core.logger import logger
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter

PRICE_THRESHOLD = 0.005  # 0.5%
VOLUME_THRESHOLD = 0.05  # 5%
# 换手率只比数量级：两源分母不同（流通股本 vs 总股本），2~3× 属正常，≥30× 判为单位漂移
TURNOVER_UNIT_RATIO = 30.0


def cross_validate_symbol(
    symbol: str,
    dates: list[date],
    primary: AkShareAdapter,
    fallback: BaostockAdapter,
) -> list[dict]:
    """对比单只股票指定日期的双源数据，返回差异记录列表。"""
    if not dates:
        return []

    start, end = min(dates), max(dates)
    df_primary = primary.fetch_daily(symbol, start, end)
    df_fallback = fallback.fetch_daily(symbol, start, end)

    if df_primary.empty or df_fallback.empty:
        logger.warning("{} 某源返回空数据，跳过校验", symbol)
        return []

    df_primary = df_primary.set_index("date")
    df_fallback = df_fallback.set_index("date")

    discrepancies = []
    for d in dates:
        if d not in df_primary.index or d not in df_fallback.index:
            continue

        row_p = df_primary.loc[d]
        row_f = df_fallback.loc[d]

        for field in ["open", "high", "low", "close"]:
            p_val = float(row_p[field])
            f_val = float(row_f[field])
            if p_val == 0 and f_val == 0:
                continue
            diff_pct = abs(p_val - f_val) / max(p_val, f_val)
            if diff_pct > PRICE_THRESHOLD:
                discrepancies.append(
                    {
                        "symbol": symbol,
                        "date": d.isoformat(),
                        "field": field,
                        "primary": p_val,
                        "fallback": f_val,
                        "diff_pct": round(diff_pct * 100, 3),
                        "threshold": PRICE_THRESHOLD * 100,
                    }
                )

        for field in ("volume", "amount"):
            left, right = row_p.get(field), row_f.get(field)
            if pd.isna(left) or pd.isna(right):
                continue
            primary_value, fallback_value = float(left), float(right)
            scale = max(abs(primary_value), abs(fallback_value))
            if not scale:
                continue
            difference = abs(primary_value - fallback_value) / scale
            if difference > VOLUME_THRESHOLD:
                discrepancies.append(
                    {
                        "symbol": symbol,
                        "date": d.isoformat(),
                        "field": field,
                        "primary": primary_value,
                        "fallback": fallback_value,
                        "diff_pct": round(difference * 100, 3),
                        "threshold": VOLUME_THRESHOLD * 100,
                    }
                )

        if pd.isna(row_p["turnover_rate"]) or pd.isna(row_f["turnover_rate"]):
            continue
        p_turn = float(row_p["turnover_rate"])
        f_turn = float(row_f["turnover_rate"])
        if p_turn > 0 and f_turn > 0:
            # 只在数量级（≥30×）上判：两源的换手率分母本就不同（新浪用流通股本、
            # baostock 用总股本），2~3× 是正常的，100× 才是单位破了（票 56）。
            turn_ratio = max(p_turn, f_turn) / min(p_turn, f_turn)
            if turn_ratio >= TURNOVER_UNIT_RATIO:
                discrepancies.append(
                    {
                        "symbol": symbol,
                        "date": d.isoformat(),
                        "field": "turnover_rate",
                        "primary": p_turn,
                        "fallback": f_turn,
                        "diff_pct": round((turn_ratio - 1) * 100, 3),
                        "threshold": (TURNOVER_UNIT_RATIO - 1) * 100,
                    }
                )

    return discrepancies


def run_cross_validation(
    symbols: list[str],
    sample_dates: list[date],
    log_dir: Path | None = None,
) -> pd.DataFrame:
    """批量交叉校验，返回差异报告 DataFrame 并落盘。"""
    log_dir = log_dir or Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    report_path = log_dir / "cross_validation_report.jsonl"

    primary = AkShareAdapter()
    fallback = BaostockAdapter()

    all_discrepancies = []
    for symbol in symbols:
        try:
            discrepancies = cross_validate_symbol(symbol, sample_dates, primary, fallback)
            all_discrepancies.extend(discrepancies)
            if discrepancies:
                logger.warning(
                    "{} 发现 {} 处差异",
                    symbol,
                    len(discrepancies),
                )
        except Exception as exc:
            logger.error("{} 校验失败：{}", symbol, exc)

    if hasattr(fallback, "logout"):
        fallback.logout()

    with report_path.open("w", encoding="utf-8") as f:
        for entry in all_discrepancies:
            entry["timestamp"] = datetime.now().isoformat()
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    logger.info(
        "交叉校验完成：{} 只股票，{} 处差异，报告落盘 {}",
        len(symbols),
        len(all_discrepancies),
        report_path,
    )

    return pd.DataFrame(all_discrepancies)
