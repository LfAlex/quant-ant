"""票 72 社区正文/多股/观点的一次性入口。

- `details`：按 Top 作者与互动白名单限额补采正文，写 `social_post_symbol`；
  同一天重跑依赖 `social_fetch_attempt(target_kind='post')` 幂等。
- `annotate`：不触网，按库内正文/标题重标注（详情补采后兜底）。
- `opinions`：LLM 观点抽取，默认关闭；`QUANT_SOCIAL_OPINION_ENABLED=1`
  且配置 `DEEPSEEK_API_KEY` 才真正调用，`quote` 必须能在正文中逐字命中。

示例：
  .venv/bin/python -m scripts.social_content details --limit 50 --since 2026-11-06
  .venv/bin/python -m scripts.social_content annotate --limit 5000
  QUANT_SOCIAL_OPINION_ENABLED=1 .venv/bin/python -m scripts.social_content opinions --limit 50
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.social.content import annotate_posts, backfill_details
from quant.data.social.opinion import OpinionSettings, PostOpinionExtractor
from quant.data.social.providers import build_providers

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _as_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed


def _parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time.min, tzinfo=SHANGHAI)
    return _as_datetime(value)


def _parse_until(value: str | None) -> datetime | None:
    if not value:
        return None
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time(23, 59, 59), tzinfo=SHANGHAI)
    return _as_datetime(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    details = sub.add_parser("details", help="限额补采帖子正文")
    details.add_argument("--limit", type=int, default=50)
    details.add_argument("--since", default=None)
    details.add_argument("--until", default=None)
    details.add_argument("--platforms", nargs="+", default=["taoguba", "ths"])
    details.add_argument("--author-top-n", type=int, default=50)
    details.add_argument("--min-views", type=int, default=1000)
    details.add_argument("--min-useful", type=int, default=5)
    details.add_argument("--min-replies", type=int, default=5)
    details.add_argument("--dedupe-hours", type=float, default=6.0)

    annotate = sub.add_parser("annotate", help="按库内正文重标注一帖多股")
    annotate.add_argument("--limit", type=int, default=5000)
    annotate.add_argument("--since", default=None)
    annotate.add_argument("--until", default=None)
    annotate.add_argument("--platforms", nargs="+", default=["taoguba", "ths"])

    opinions = sub.add_parser("opinions", help="LLM 观点抽取（默认关闭）")
    opinions.add_argument("--limit", type=int, default=50)
    opinions.add_argument("--since", default=None)
    opinions.add_argument("--until", default=None)
    opinions.add_argument("--platforms", nargs="+", default=["taoguba", "ths"])

    args = parser.parse_args(argv)
    setup_logger()
    settings = get_settings()

    if args.command == "details":
        providers = {
            provider.platform: provider
            for provider in build_providers(settings, names=args.platforms)
        }
        with get_conn() as conn:
            report = backfill_details(
                conn,
                providers,
                limit=args.limit,
                since=_parse_since(args.since),
                author_top_n=args.author_top_n,
                min_views=args.min_views,
                min_useful=args.min_useful,
                min_replies=args.min_replies,
                dedupe_hours=args.dedupe_hours,
            )
        print(json.dumps(report.to_dict(), ensure_ascii=False))
        return 0

    if args.command == "annotate":
        with get_conn() as conn:
            result = annotate_posts(
                conn,
                platforms=args.platforms,
                since=_parse_since(args.since),
                until=_parse_until(args.until),
                limit=args.limit,
            )
            conn.commit()
        print(json.dumps(result, ensure_ascii=False))
        return 0

    opinion_settings = OpinionSettings(max_posts=args.limit)
    extractor = PostOpinionExtractor(settings=opinion_settings)
    with get_conn() as conn:
        report = extractor.run(
            conn,
            since=_parse_since(args.since),
            until=_parse_until(args.until),
            platforms=args.platforms,
            limit=args.limit,
        )
    if report.status == "disabled":
        logger.info("观点抽取未启用：设置 QUANT_SOCIAL_OPINION_ENABLED=1 且提供密钥")
    print(json.dumps(report.to_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
