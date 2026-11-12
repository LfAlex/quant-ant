"""新闻/公告抓取脚本（票 62）。

与日终链路共用 `run_news_ingest`：每次 (scope, symbol, provider, until) 落一条尝试台账，
`empty`（抓过且确认没有）与 `failed`（抓取失败）分开记；同一 provider 连续失败达阈值后
本轮熔断，剩余组合记 `skipped`，不把整批标成失败。

用法：
  .venv/bin/python -m scripts.ingest_news --date 2026-10-30 --symbols 600519.SH
  .venv/bin/python -m scripts.ingest_news --all --providers serpapi,tavily --resume
  .venv/bin/python -m scripts.ingest_news --date 2026-10-30 --symbols 600519.SH --dry-run

退出码：0=正常；2=空/失败占比超阈值（报告用）；3=请求的 provider 全部未配置（零网络调用）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import Any

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.news import (
    build_providers,
    day_window,
    news_freshness,
    run_news_ingest,
)
from quant.data.news.base import PROVIDER_NAMES, SHANGHAI

EXIT_OK = 0
EXIT_DEGRADED = 2
EXIT_NO_PROVIDERS = 3
DEFAULT_LOOKBACK_DAYS = 3
DEFAULT_MAX_FAILURE_RATIO = 0.5


def _resolve_trade_date(conn, day: date) -> date:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open = true AND cal_date <= %s",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else day


def _signal_symbols(conn, trade_date: date) -> list[str]:
    """默认样本：当日策略信号池（没有显式 --symbols/--all 时）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT symbol FROM strategy_signal WHERE trade_date = %s ORDER BY symbol",
            (trade_date,),
        )
        return [str(row[0]) for row in cur.fetchall()]


def _all_symbols(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol")
        return [str(row[0]) for row in cur.fetchall()]


def _parse_providers(raw: str | None, configured: list[str]) -> list[str]:
    """`--providers` 覆盖配置；未知名字直接报错，避免拼错后静默退出码 3。"""
    if not raw:
        return list(configured)
    names = [item.strip().lower() for item in raw.split(",") if item.strip()]
    unknown = [name for name in names if name not in PROVIDER_NAMES]
    if unknown:
        raise ValueError(f"未知 provider：{unknown}（可选 {PROVIDER_NAMES}）")
    return names


def _summary(report, gate: dict[str, Any] | None) -> dict[str, Any]:
    payload = report.to_dict()
    payload["code_version"] = code_version()
    payload["gate"] = gate
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="交易日，默认最近交易日"
    )
    parser.add_argument("--symbols", nargs="+", default=None, help="显式标的列表")
    parser.add_argument(
        "--all", action="store_true", help="全市场；缺省时用当日策略信号池，两者都没有则只抓市场级"
    )
    parser.add_argument(
        "--since",
        type=date.fromisoformat,
        default=None,
        help=f"抓取下界（默认 交易日-{DEFAULT_LOOKBACK_DAYS} 天）",
    )
    parser.add_argument("--providers", default=None, help="逗号分隔，覆盖 QUANT_NEWS_PROVIDERS")
    parser.add_argument("--limit", type=int, default=None, help="每个组合最多保留条数")
    parser.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=3,
        help="同一 provider 连续失败达此值后本轮熔断（剩余记 skipped）",
    )
    parser.add_argument(
        "--max-failure-ratio",
        type=float,
        default=DEFAULT_MAX_FAILURE_RATIO,
        help="空/失败占比超过此值退出码 2（报告用，不阻断下游）",
    )
    parser.add_argument("--resume", action="store_true", help="跳过当日已确定答复的组合")
    parser.add_argument("--dry-run", action="store_true", help="照常抓取但不写库")
    parser.add_argument("--json", type=Path, default=None, help="报告输出路径")
    parser.add_argument("--data-dir", default=None, help="报告根目录（默认取配置 data_dir）")
    args = parser.parse_args(argv)
    setup_logger()

    settings = get_settings()
    try:
        wanted = _parse_providers(args.providers, list(settings.news_providers or []))
    except ValueError as exc:
        logger.error("{}", exc)
        return EXIT_DEGRADED
    providers = build_providers(settings, names=wanted)
    if not providers:
        # 未配置不是故障：不读库、不发网络请求，直接正常跳过
        logger.warning(
            "请求的新闻 provider 全部未配置：{}（QUANT_NEWS_PROVIDERS + 对应 key/base URL）",
            wanted or "默认列表为空",
        )
        return EXIT_NO_PROVIDERS

    root = Path(args.data_dir or settings.data_dir)
    limit = args.limit or settings.news_max_items
    started = time.monotonic()

    with get_conn() as conn:
        trade_date = _resolve_trade_date(conn, args.date or date.today())
        if args.symbols:
            symbols = list(dict.fromkeys(args.symbols))
        elif args.all:
            symbols = _all_symbols(conn)
        else:
            symbols = _signal_symbols(conn, trade_date)
            if symbols:
                logger.info("未指定 --symbols/--all：使用当日策略信号池 {} 只", len(symbols))
            else:
                logger.warning("当日策略信号池为空：本轮只抓市场级新闻")
        since_day = args.since or (trade_date - timedelta(days=DEFAULT_LOOKBACK_DAYS))
        since = datetime.combine(since_day, dtime.min, tzinfo=SHANGHAI)
        _, until = day_window(trade_date)

        report = run_news_ingest(
            conn,
            providers,
            trade_date=trade_date,
            symbols=symbols,
            since=since,
            limit=limit,
            batch=f"news_{trade_date.isoformat()}",
            resume=args.resume,
            max_consecutive_failures=args.max_consecutive_failures,
            dry_run=args.dry_run,
        )
        gate = None if args.dry_run else news_freshness(conn, trade_date).to_dict()
        if not args.dry_run:
            conn.commit()

    summary = _summary(report, gate)
    summary["elapsed_seconds"] = round(time.monotonic() - started, 1)
    logger.info(
        "新闻抓取 {}：provider {}，标的 {}，尝试 {}（ok {} / empty {} / failed {} / skipped {}），"
        "抓回 {} 条，新入库 {} 条，空/失败占比 {:.0%}",
        report.trade_date,
        "/".join(report.providers),
        report.symbols,
        report.attempts,
        report.ok,
        report.empty,
        report.failed,
        report.skipped,
        report.fetched,
        report.inserted,
        report.failure_ratio,
    )
    for failure in report.failures[:5]:
        logger.warning(
            "抓取失败 {} {} {}：{}",
            failure["provider"],
            failure["scope"],
            failure["symbol"] or "-",
            failure["error"],
        )
    if gate:
        logger.info("新闻门禁：{}｜{}", gate["status"], gate["detail"])

    report_path = args.json or (root / "reports" / f"news_{trade_date.isoformat()}.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    logger.info("报告已写入 {}", report_path)

    if args.dry_run:
        return EXIT_OK
    if report.failure_ratio > args.max_failure_ratio:
        return EXIT_DEGRADED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
