"""分钟线入库脚本（票 45 的抓取侧）。

源为新浪，只给当前滚动窗口（1min ≈ 8 个交易日），**历史不可回补**：
漏采的那天永久缺失，所以本脚本要每日收盘后跑。

标的清单默认「待确认候选（最近一个条件日）∪ 当日榜单 ∪ 当日涨停/炸板池」——
盘中确认只对这些标的需要分钟线。

用法：
  .venv/bin/python -m scripts.ingest_minutes --date 2026-10-30
  .venv/bin/python -m scripts.ingest_minutes --symbols 600519.SH 000001.SZ --period 5
  .venv/bin/python -m scripts.ingest_minutes --date 2026-10-30 --workers 6

退出码：0 有入库；1 全部失败或零行（空返回不判定为通过）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.minute_store import create_minute_store
from quant.data.minutes import ingest_minute_bars


def _candidate_symbols(conn, trade_date: date) -> list[str]:
    """待确认候选 ∪ 当日榜单 ∪ 当日涨停/炸板池。

    盘中确认用的是「昨天榜单里那些标的今天的分钟线」，所以候选池必须取
    早于 trade_date 的最近一个确认条件日；只取当日榜单会漏掉今天要确认的标的。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT symbol FROM next_day_confirm
            WHERE trade_date = (
                SELECT max(trade_date) FROM next_day_confirm WHERE trade_date < %s
            )
            UNION
            SELECT DISTINCT symbol FROM strategy_signal WHERE trade_date = %s
            UNION
            SELECT DISTINCT symbol FROM limit_pool WHERE trade_date = %s
            ORDER BY symbol
            """,
            (trade_date, trade_date, trade_date),
        )
        return [row[0] for row in cur.fetchall()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date", type=date.fromisoformat, default=date.today(), help="采集归属交易日"
    )
    parser.add_argument(
        "--symbols", nargs="+", default=None, help="指定标的（默认待确认候选 ∪ 榜单 ∪ 涨停池）"
    )
    parser.add_argument("--period", default="1", choices=("1", "5", "15", "30", "60"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--min-interval", type=float, default=0.2, help="全作业口径的相邻请求间隔")
    parser.add_argument("--limit", type=int, default=None, help="截断标的清单（调试用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 结果")
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()

    with get_conn() as conn:
        symbols = args.symbols or _candidate_symbols(conn, args.date)
    if args.limit:
        symbols = symbols[: args.limit]
    if not symbols:
        logger.error("{} 无候选标的（待确认候选、榜单与涨停池都为空），未入库任何分钟线", args.date)
        return 1

    logger.info(
        "分钟线入库：{} 只标的，period={}，workers={}，窗口 {}",
        len(symbols),
        args.period,
        args.workers,
        args.date,
    )

    store = create_minute_store(settings)
    result = ingest_minute_bars(
        store,
        symbols,
        period=args.period,
        start=args.date,
        end=args.date,
        workers=args.workers,
        min_interval=args.min_interval,
    )
    store.close()

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))

    if result.rows == 0:
        logger.error(
            "零行入库：空 {} 只 / 失败 {} 只——空返回不判定为通过（源只给当前窗口，"
            "确认 --date 是否为最近交易日）",
            len(result.empty),
            len(result.failures),
        )
        return 1
    if result.failures:
        logger.warning("{} 只标的抓取失败（清单见 --json 输出）", len(result.failures))
    return 0


if __name__ == "__main__":
    sys.exit(main())
