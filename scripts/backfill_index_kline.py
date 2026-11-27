"""大盘指数 K 线历史回补：日线可到 2007 年，周/月/年由日线派生，分钟受源限制。

口径说明：
- **日线**：AkShare 主源，失败切 baostock；可回补到 2007-01-01。
- **周/月/年**：不单独存储，查询时由日线聚合（`_resample_daily`），所以只要日线齐了，
  这三个周期就齐了。
- **分钟**：源为新浪滚动窗口（5 分钟约 2 个月、1 分钟约 8 个交易日），
  **历史无法无限回补**；10/15/30/60 分钟由 5 分钟聚合而来，不单独存储。
  同一标的不要混写 1 分钟与 5 分钟，否则聚合口径会被污染。

用法：
  .venv/bin/python -m scripts.backfill_index_kline
  .venv/bin/python -m scripts.backfill_index_kline --start 2007-01-01 --end 2026-11-26
  .venv/bin/python -m scripts.backfill_index_kline --skip-minutes
  .venv/bin/python -m scripts.backfill_index_kline --indexes 000001.SH 399001.SZ
  .venv/bin/python -m scripts.backfill_index_kline --period 1

退出码：0 全部成功；1 有失败项。
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.logger import logger, setup_logger
from quant.data.index_members import (
    INDEX_REFRESH_CODES,
    append_index_daily,
    fetch_index_daily,
    load_index_daily,
)
from quant.data.minute_store import create_minute_store
from quant.data.minutes import fetch_minute_bars, infer_minute_period
from quant.stock_detail import build_kline

DERIVED_PERIODS = ("day", "week", "month", "year")


_SYMBOL_RE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")


def _purge_minute(data_dir: Path, code: str, store) -> int:
    """删除某标的的全部分钟数据（仅在 --force 且粒度冲突时调用）。

    分钟库可能落在 parquet 分区或 ClickHouse，两者都要清，否则重建后仍是混粒度。
    """
    if not _SYMBOL_RE.fullmatch(code):
        raise ValueError(f"非法的指数代码：{code!r}")

    removed = 0
    for path in sorted((Path(data_dir) / "minute").glob(f"date=*/symbol={code}.parquet")):
        path.unlink()
        removed += 1

    inner = getattr(store, "store", store)
    table = getattr(inner, "qualified_table", None)
    if table is not None:
        client = inner._get_client()
        client.command(
            f"ALTER TABLE {table} DELETE WHERE symbol = '{code}' SETTINGS mutations_sync = 1"
        )
        removed += 1
    return removed


def _backfill_daily(codes: list[str], start: date, end: date, data_dir) -> dict[str, str]:
    failures: dict[str, str] = {}
    for code in codes:
        try:
            daily = fetch_index_daily(code, start, end)
            _path, rows = append_index_daily(data_dir, code, daily)
            loaded = load_index_daily(data_dir, code)
            span = (
                "-"
                if loaded is None or loaded.empty
                else (f"{loaded['trade_date'].min()} → {loaded['trade_date'].max()}")
            )
            logger.info(
                "{} 日线合并完成：增量 {} 行，累计 {} 行（{}）", code, len(daily), rows, span
            )
        except Exception as exc:  # noqa: BLE001 - 单指数失败不阻断其余
            failures[code] = f"{type(exc).__name__}: {exc}"
            logger.warning("{} 日线回补失败：{}", code, exc)
    return failures


def _backfill_minutes(
    codes: list[str], period: str, store, *, data_dir, force: bool
) -> dict[str, str]:
    failures: dict[str, str] = {}
    for code in codes:
        try:
            existing = store.read(code)
            if existing is not None and not existing.empty:
                inferred = infer_minute_period(existing)
                if inferred != period:
                    if not force:
                        failures[code] = (
                            f"已有 {inferred} 分钟数据，与 --period {period} 不一致；"
                            "确认要重建请加 --force（会删除该标的旧分钟分区）"
                        )
                        logger.warning("{} 分钟粒度冲突，已跳过", code)
                        continue
                    removed = _purge_minute(data_dir, code, store)
                    logger.warning(
                        "{} 已清理旧分钟分区 {} 个，重建为 {} 分钟", code, removed, period
                    )
            frame = fetch_minute_bars(code, period)
            if frame.empty:
                failures[code] = "源返回空"
                logger.warning("{} {} 分钟线源返回空（滚动窗口内无数据）", code, period)
                continue
            written = store.write(frame)
            span = f"{frame['datetime'].min()} → {frame['datetime'].max()}"
            logger.info("{} {} 分钟线写入 {} 行（{}）", code, period, written, span)
        except Exception as exc:  # noqa: BLE001 - 单指数失败不阻断其余
            failures[code] = f"{type(exc).__name__}: {exc}"
            logger.warning("{} 分钟线回补失败：{}", code, exc)
    return failures


def _report_derived(codes: list[str], data_dir) -> None:
    """用落盘日线现场派生各周期，确认 周/月/年 不是空。"""
    for code in codes:
        raw = load_index_daily(data_dir, code)
        if raw is None or raw.empty:
            logger.warning("{} 无日线，跳过周期校验", code)
            continue
        raw = raw.rename(columns={"trade_date": "date"})
        counts = []
        for period in DERIVED_PERIODS:
            try:
                bars = build_kline(raw, code, period=period, adjust="raw", limit=1500)
                counts.append(f"{period}={len(bars)}")
            except Exception as exc:  # noqa: BLE001 - 仅用于报告
                counts.append(f"{period}=ERR({type(exc).__name__})")
        logger.info("{} 周期可用根数：{}", code, "  ".join(counts))


def main() -> int:
    parser = argparse.ArgumentParser(description="大盘指数 K 线历史回补")
    parser.add_argument(
        "--indexes",
        nargs="+",
        default=list(INDEX_REFRESH_CODES),
        help=f"指数代码，默认 {' '.join(INDEX_REFRESH_CODES)}",
    )
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--period", choices=("1", "5"), default="5", help="分钟线粒度，默认 5")
    parser.add_argument(
        "--force",
        action="store_true",
        help="分钟粒度与存量不一致时，删除该标的旧分钟分区后重建",
    )
    parser.add_argument("--skip-daily", action="store_true")
    parser.add_argument("--skip-minutes", action="store_true")
    args = parser.parse_args()

    if args.start > args.end:
        parser.error("--start 不能晚于 --end")
    codes = [code.upper() for code in args.indexes]

    setup_logger()
    settings = get_settings()
    failures: dict[str, str] = {}

    if not args.skip_daily:
        logger.info("开始回补日线 {} ~ {}，共 {} 个指数", args.start, args.end, len(codes))
        for code, error in _backfill_daily(codes, args.start, args.end, settings.data_dir).items():
            failures[f"daily:{code}"] = error

    if not args.skip_minutes:
        store = create_minute_store(settings, data_dir=settings.data_dir)
        logger.info(
            "开始回补 {} 分钟线（当前存储 {}；新浪只给滚动窗口，历史不可无限回补）",
            args.period,
            getattr(store, "name", "unknown"),
        )
        for code, error in _backfill_minutes(
            codes, args.period, store, data_dir=settings.data_dir, force=args.force
        ).items():
            failures[f"minute:{code}"] = error

    if not args.skip_daily:
        _report_derived(codes, settings.data_dir)

    if failures:
        logger.error("回补结束，{} 项失败：{}", len(failures), failures)
        return 1
    logger.info("回补结束，全部成功")
    return 0


if __name__ == "__main__":
    sys.exit(main())
