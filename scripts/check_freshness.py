"""数据新鲜度检查 CLI（票 33）。

收盘后 1 小时核对当日日线/因子/榜单；未通过时可选发送钉钉告警。

用法：
  .venv/bin/python -m scripts.check_freshness                    # 最近交易日
  .venv/bin/python -m scripts.check_freshness --date 2026-10-30
  .venv/bin/python -m scripts.check_freshness --notify           # 读 .env webhook 发送

建议 cron（交易日 16:05）：
  5 16 * * 1-5 cd /path/to/quant-ant && .venv/bin/python -m scripts.check_freshness --notify
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.pipeline.freshness import check_and_alert
from quant.pipeline.notify import DingTalkNotifier


def _resolve_trade_date(conn, day: date) -> date:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open = true AND cal_date <= %s",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else day


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--min-coverage", type=float, default=0.9)
    parser.add_argument("--max-files", type=int, default=None, help="日线抽样文件上限")
    parser.add_argument(
        "--min-history-days",
        type=int,
        default=0,
        help="因子值最少历史交易日数；0 = 只报告不卡（当日齐备不等于历史可用）",
    )
    parser.add_argument(
        "--strict-thickness",
        action="store_true",
        help="厚度门禁不豁免注册表标注 coverage_class=structural 的因子（审计用，默认豁免）",
    )
    parser.add_argument(
        "--event-symbols",
        nargs="*",
        default=None,
        help="事件覆盖率检查的标的范围；默认取最近一期 CSI300 成分",
    )
    parser.add_argument(
        "--event-universe",
        choices=["index", "market"],
        default="index",
        help=(
            "事件覆盖门禁用哪份宇宙。market=stock 表全市场：票 59 要回答「全市场里有多少只是"
            "真的没分红」，用成分股问这个问题会把几千只零事件标的排除在门禁之外"
        ),
    )
    parser.add_argument(
        "--event-max-lag-days",
        type=int,
        default=20,
        help="事件台账按源 max(ex_date) 允许落后的交易日数（票 58）",
    )
    parser.add_argument("--notify", action="store_true", help="未通过时发送钉钉告警")
    parser.add_argument("--webhook", default=None, help="覆盖 QUANT_DINGTALK_WEBHOOK_URL")
    parser.add_argument(
        "--news",
        action="store_true",
        help="纳入新闻/公告门禁（票 62 三态：pass/warn/fail）；未配置 provider 时跳过该项",
    )
    args = parser.parse_args()

    if not 0 < args.min_coverage <= 1:
        print("--min-coverage 必须在 (0, 1] 内", file=sys.stderr)
        return 2

    setup_logger()
    settings = get_settings()
    data_dir = args.data_dir or settings.data_dir
    webhook = args.webhook or settings.dingtalk_webhook_url
    notifier = DingTalkNotifier() if args.notify and webhook else None

    with get_conn() as conn:
        trade_date = _resolve_trade_date(conn, args.date or date.today())
        universe = args.event_symbols or None
        if universe is None and args.event_universe == "market":
            with conn.cursor() as cur:
                cur.execute("SELECT symbol FROM stock ORDER BY symbol")
                universe = [str(row[0]) for row in cur.fetchall()]
            logger.info("事件覆盖门禁用全市场宇宙：{} 只", len(universe))
        include_news = args.news
        if args.news and not settings.news_providers:
            logger.warning("--news 已开启但 QUANT_NEWS_PROVIDERS 为空：跳过新闻门禁")
            include_news = False
        report = check_and_alert(
            conn,
            data_dir,
            trade_date,
            notifier=notifier,
            webhook=webhook,
            coverage_threshold=args.min_coverage,
            max_files=args.max_files,
            min_history_days=args.min_history_days,
            thickness_exempt=[] if args.strict_thickness else None,
            event_universe=universe,
            event_max_lag_days=args.event_max_lag_days,
            include_news=include_news,
        )

    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    if report.ok:
        return 0
    if not report.window_open:
        logger.warning("{} 未到收盘后 1 小时检查窗口，仅输出结果不告警", trade_date)
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
