"""社区舆情采集脚本（票 67）。

与日终链路共用 `run_social_discover`：每次 (platform, quotes, symbol, biz_date) 落一条尝试台账，
`empty`（抓过且确认没有）与 `failed`（抓取失败）分开记；连续 blocked 达阈值后本轮熔断，
剩余目标记 `skipped`，不把整批标成失败。

用法：
  .venv/bin/python -m scripts.ingest_social --date 2026-11-27 --symbols 000001.SZ
  .venv/bin/python -m scripts.ingest_social --platforms taoguba --pages 3 --resume
  .venv/bin/python -m scripts.ingest_social --platforms taoguba --dry-run

退出码：0=正常；2=空/失败占比超阈值（报告用）；3=请求的平台全部不可用（零网络调用）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.social import (
    PROVIDER_NAMES,
    SHANGHAI,
    build_providers,
    load_authors,
    load_watches,
)
from quant.data.social.pool import resolve_symbol_pool
from quant.data.social.runner import (
    run_social_discover,
    run_social_snapshot,
    run_social_track,
    run_social_watch,
)
from quant.data.social.score import score_authors
from quant.data.social.signals import compute_stock_signals
from quant.notify import build_router

EXIT_OK = 0
EXIT_DEGRADED = 2
EXIT_NO_PROVIDERS = 3
DEFAULT_MAX_FAILURE_RATIO = 0.5


def _resolve_trade_date(conn, day: date) -> date:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open = true AND cal_date <= %s",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else day


def _all_symbols(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol")
        return [str(row[0]) for row in cur.fetchall()]


def _parse_platforms(raw: str | None, configured: list[str]) -> list[str]:
    if not raw:
        return list(configured)
    names = [item.strip().lower() for item in raw.split(",") if item.strip()]
    unknown = [name for name in names if name not in PROVIDER_NAMES]
    if unknown:
        raise ValueError(f"未知平台：{unknown}（可选 {PROVIDER_NAMES}）")
    return names


def within_window(now: datetime, window: str) -> bool:
    """采集时间窗（默认 08:00–23:30），深夜请求是明显的机器特征。"""
    try:
        left, right = window.split("-", 1)
        start = dtime.fromisoformat(left.strip())
        end = dtime.fromisoformat(right.strip())
    except ValueError:
        return True
    current = now.astimezone(ZoneInfo("Asia/Shanghai")).time()
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


def _summary(report) -> dict[str, Any]:
    payload = report.to_dict()
    payload["code_version"] = code_version()
    return payload


def _write_report(summary: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    logger.info("报告已写入 {}", path)


def _score_main(args, settings, root: Path, providers) -> int:
    """票 69：日频博主评分。"""
    score_date = args.date or date.today()
    with get_conn() as conn:
        platforms = [p.platform for p in providers]
        rows = []
        for name in dict.fromkeys(platforms):
            rows.extend(score_authors(conn, score_date=score_date, platform=name))
        signals = compute_stock_signals(conn, trade_date=score_date)
        if args.dry_run:
            conn.rollback()
        else:
            conn.commit()
    logger.info("博主评分 {}：共 {} 位作者入榜", score_date, len(rows))
    summary = {
        "score_date": score_date.isoformat(),
        "authors": len(rows),
        "tiers": {t: sum(1 for r in rows if r["tier"] == t) for t in ("A", "B", "C")},
        "signals": signals,
        "code_version": code_version(),
    }
    path = args.json or (root / "reports" / f"social_score_{score_date.isoformat()}.json")
    _write_report(summary, path)
    return EXIT_OK


def _track_main(args, settings, root: Path, providers) -> int:
    """票 69 骨架：Provider 未实现 timeline 时明确报 unimplemented，不发请求。"""
    score_date = args.date or date.today()
    with get_conn() as conn:
        report = run_social_track(conn, providers[0], score_date=score_date, dry_run=args.dry_run)
        if not args.dry_run:
            conn.commit()
    summary = _summary(report)
    logger.info(
        "作者跟踪 {}：作者 {}，ok {} / empty {} / failed {}，新入库 {}，未实现 {}",
        report.score_date,
        report.authors,
        report.ok,
        report.empty,
        report.failed,
        report.inserted,
        report.unimplemented,
    )
    path = args.json or (root / "reports" / f"social_track_{score_date.isoformat()}.json")
    _write_report(summary, path)
    return EXIT_OK


def _snapshot_main(args, settings, root: Path, providers) -> int:
    """票 68：周频粉丝快照。榜单先来，再逐作者补主页（两个平台都跑）。"""
    stat_date = args.date or date.today()
    reports = []
    with get_conn() as conn:
        for provider in providers:
            rows = load_authors(conn, platform=provider.platform)
            report = run_social_snapshot(
                conn,
                provider,
                stat_date=stat_date,
                author_ids=[str(row["author_id"]) for row in rows],
                include_rank=hasattr(provider, "rank_authors"),
                profile_urls={
                    str(row["author_id"]): str(row.get("profile_url") or "") for row in rows
                },
                dry_run=args.dry_run,
            )
            reports.append(report)
            logger.info(
                "粉丝快照 {} {}：榜单 {} 人，主页 {} 人（已知 {} / 未知 {}），失败 {}，落库 {} 行",
                stat_date,
                provider.platform,
                report.rank_authors,
                report.profiles,
                report.known,
                report.unknown,
                report.failed,
                report.written,
            )
        if not args.dry_run:
            conn.commit()
    summary = {
        "stat_date": stat_date.isoformat(),
        "reports": {report.platform: report.to_dict() for report in reports},
        "code_version": code_version(),
    }
    path = args.json or (root / "reports" / f"social_fans_{stat_date.isoformat()}.json")
    _write_report(summary, path)
    return EXIT_DEGRADED if any(report.failed > 0 for report in reports) else EXIT_OK


def _watch_main(args, settings, root: Path, providers) -> int:
    """博主发言监听：首轮建基线，之后有新帖才发提醒（走配置的通知通道）。"""
    biz_date = args.date or date.today()
    with get_conn() as conn:
        targets = load_watches(conn, platforms=[p.platform for p in providers])
        logger.info("监听名单：{} 位博主", len(targets))
        notify = None if args.dry_run else build_router(settings, conn=conn).send
        report = run_social_watch(
            conn,
            providers,
            biz_date=biz_date,
            authors=targets,
            pages=args.pages or 1,
            lookback_days=settings.social_lookback_days,
            max_consecutive_failures=args.max_consecutive_failures,
            dry_run=args.dry_run,
            notify=notify,
        )
        if not args.dry_run:
            conn.commit()
    summary = _summary(report)
    logger.info(
        "博主监听 {}：{} 人，ok {} / empty {} / failed {}，首检基线 {}，"
        "新发言 {} 条（入库 {}），提醒 {} 条",
        report.biz_date,
        report.authors,
        report.ok,
        report.empty,
        report.failed,
        report.baseline,
        report.new_items,
        report.inserted,
        report.notified,
    )
    path = args.json or (root / "reports" / f"social_watch_{biz_date.isoformat()}.json")
    _write_report(summary, path)
    return EXIT_DEGRADED if report.failed > 0 else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date", type=date.fromisoformat, default=None, help="交易日，默认最近交易日"
    )
    parser.add_argument("--symbols", nargs="+", default=None, help="显式标的列表")
    parser.add_argument("--all", action="store_true", help="全市场（慎用，会显著增加请求量）")
    parser.add_argument(
        "--task",
        choices=("discover", "snapshot-fans", "score", "track", "watch"),
        default="discover",
        help=(
            "discover=讨论采集；snapshot-fans=粉丝快照；score=博主评分；"
            "track=头部作者跟踪；watch=监听博主新发言"
        ),
    )
    parser.add_argument("--platforms", default=None, help="逗号分隔，覆盖 QUANT_SOCIAL_PLATFORMS")
    parser.add_argument("--pages", type=int, default=None, help="每只股翻页数")
    parser.add_argument("--symbols-limit", type=int, default=None, help="股票池上限")
    parser.add_argument(
        "--max-consecutive-failures", type=int, default=5, help="连续 blocked 熔断阈值"
    )
    parser.add_argument(
        "--max-failure-ratio",
        type=float,
        default=DEFAULT_MAX_FAILURE_RATIO,
        help="空/失败占比超过此值退出码 2（报告用，不阻断下游）",
    )
    parser.add_argument("--resume", action="store_true", help="跳过当日已确定答复的组合")
    parser.add_argument("--dry-run", action="store_true", help="照常抓取但不写库")
    parser.add_argument("--ignore-window", action="store_true", help="忽略采集时间窗限制")
    parser.add_argument("--json", type=Path, default=None, help="报告输出路径")
    parser.add_argument("--data-dir", default=None, help="数据根目录（默认取配置 data_dir）")
    args = parser.parse_args(argv)
    setup_logger()

    settings = get_settings()
    try:
        wanted = _parse_platforms(args.platforms, list(settings.social_platforms or []))
    except ValueError as exc:
        logger.error("{}", exc)
        return EXIT_DEGRADED
    if not settings.social_crawl_enabled and not args.platforms:
        logger.warning(
            "社区采集默认关闭：设置 QUANT_SOCIAL_CRAWL_ENABLED=true 或显式传 --platforms"
        )
        return EXIT_NO_PROVIDERS
    in_window = within_window(datetime.now(tz=SHANGHAI), settings.social_crawl_window)
    if not args.ignore_window and not in_window:
        logger.warning("当前不在采集时间窗 {} 内，跳过", settings.social_crawl_window)
        return EXIT_OK

    providers = build_providers(settings, names=wanted)
    if not providers:
        logger.warning("请求的社区平台全部不可用或未配置：{}", wanted or "默认列表为空")
        return EXIT_NO_PROVIDERS

    root = Path(args.data_dir or settings.data_dir)
    if args.task == "snapshot-fans":
        return _snapshot_main(args, settings, root, providers)
    if args.task == "score":
        return _score_main(args, settings, root, providers)
    if args.task == "track":
        return _track_main(args, settings, root, providers)
    if args.task == "watch":
        return _watch_main(args, settings, root, providers)
    pages = args.pages or settings.social_pages
    cap = args.symbols_limit or settings.social_symbols_limit
    started = time.monotonic()

    with get_conn() as conn:
        trade_date = _resolve_trade_date(conn, args.date or date.today())
        if args.symbols:
            symbols = list(dict.fromkeys(args.symbols))
        elif args.all:
            symbols = _all_symbols(conn)
        else:
            symbols = resolve_symbol_pool(
                conn, trade_date, limit=cap, data_dir=root if root.exists() else None
            )
            logger.info("股票池：自选/信号池 + 成交额补足，共 {} 只", len(symbols))
        report = run_social_discover(
            conn,
            providers,
            biz_date=trade_date,
            symbols=symbols,
            pages=pages,
            lookback_days=settings.social_lookback_days,
            batch=f"social_{trade_date.isoformat()}",
            resume=args.resume,
            max_consecutive_failures=args.max_consecutive_failures,
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            conn.commit()

    summary = _summary(report)
    summary["elapsed_seconds"] = round(time.monotonic() - started, 1)
    logger.info(
        "社区采集 {}：平台 {}，标的 {}，尝试 {}（ok {} / empty {} / failed {} / skipped {}），"
        "抓回 {} 条，新入库 {} 条，blocked {}",
        report.biz_date,
        "/".join(report.platforms),
        report.symbols,
        report.attempts,
        report.ok,
        report.empty,
        report.failed,
        report.skipped,
        report.fetched,
        report.inserted,
        report.blocked,
    )
    for failure in report.failures[:5]:
        logger.warning(
            "采集失败 {} {}：{}｜{}",
            failure["platform"],
            failure["symbol"],
            failure["error_kind"],
            failure["error"],
        )

    report_path = args.json or (root / "reports" / f"social_{trade_date.isoformat()}.json")
    _write_report(summary, report_path)

    if args.dry_run:
        return EXIT_OK
    if report.failure_ratio > args.max_failure_ratio:
        return EXIT_DEGRADED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
