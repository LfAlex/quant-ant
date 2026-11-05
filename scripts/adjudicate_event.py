"""事件裁决落库（票 58 验收 4）：把人工结论写成可复现的裁决，而不是改一行 SQL 就没人知道为什么。

裁决以 `ruling` 源参加优先级（`SOURCE_PRIORITY` 首位），因此**重抓不得翻案**；生效表仍由
「台账 ∪ 裁决」整体重算，裁决错了改这一行再重算即可，不需要回滚数据。

用法：
  # 事件级：603259.SH 2025-05-21 两源分红表都漏记同日特别分红，按公告合计生效
  .venv/bin/python -m scripts.adjudicate_event --symbol 603259.SH \\
      --ex-date 2025-05-21 --event-type cash_div --cash-per-share 1.33169 \\
      --reason "两源分红表整笔漏记同日特别分红，交易所参考价只反映 1.33169 的合计" \\
      --evidence "巨潮 2025-05-15 实施方案公告：年度 10 派 9.8169 + 一季度 10 派 3.5"

  # 标的级：有 bar 但确实没有任何公司行为，不接受「没数据当没事件」
  .venv/bin/python -m scripts.adjudicate_event --symbol 688981.SH --confirm-no-events \\
      --reason "上市至今未实施任何分红送转" --evidence "上交所公告检索 2026-11-04 人工核对"

退出码：0=裁决已生效；1=参数/标的非法；2=裁决后该标的仍有未裁决分歧。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from decimal import Decimal, InvalidOperation

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.events import (
    RULING_EFFECTIVE_VALUE,
    RULING_NO_EVENTS,
    EventRuling,
    list_conflicts,
    load_events,
    load_source_observations,
    store_ruling,
)

EVENT_TYPES = ("cash_div", "share_div", "transfer", "allotment")


def _decimal(value: str | None, name: str) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise SystemExit(f"--{name} 必须是十进制数值：{value!r}") from exc


def build_ruling(args: argparse.Namespace) -> EventRuling:
    """参数 → 裁决；事件级与标的级互斥，必填项在 `EventRuling` 里再校验一次。"""
    action = RULING_NO_EVENTS if args.confirm_no_events else RULING_EFFECTIVE_VALUE
    return EventRuling(
        symbol=args.symbol,
        reason=args.reason,
        action=action,
        ex_date=args.ex_date,
        event_type=args.event_type,
        cash_per_share=_decimal(args.cash_per_share, "cash-per-share") or Decimal("0"),
        share_ratio=_decimal(args.share_ratio, "share-ratio") or Decimal("0"),
        alloc_price=_decimal(args.alloc_price, "alloc-price"),
        alloc_ratio=_decimal(args.alloc_ratio, "alloc-ratio"),
        evidence=args.evidence,
    )


def report_key_observations(conn, ruling: EventRuling) -> None:
    """落库前把各源观测打出来——裁决是在推翻谁，得先看清。"""
    if ruling.ex_date is None:
        return
    key = (ruling.symbol, ruling.ex_date, ruling.event_type or "")
    observations = load_source_observations(conn, [ruling.symbol]).get(key, {})
    for source in sorted(observations):
        event = observations[source]
        logger.info(
            "  台账观测 {}：现金 {}/股、送转 {}/股",
            source,
            event.cash_per_share,
            event.share_ratio,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True)
    parser.add_argument(
        "--reason", required=True, help="为什么这么判（写进台账，别留给下一个人猜）"
    )
    parser.add_argument("--evidence", required=True, help="出处：公告/接口/人工核对记录")
    parser.add_argument(
        "--confirm-no-events", action="store_true", help="标的级：确认无任何公司行为"
    )
    parser.add_argument("--ex-date", type=date.fromisoformat, default=None)
    parser.add_argument("--event-type", choices=EVENT_TYPES, default=None)
    parser.add_argument("--cash-per-share", default=None, help="当日全部方案的每股现金红利合计")
    parser.add_argument("--share-ratio", default=None, help="每股送转合计")
    parser.add_argument("--alloc-price", default=None)
    parser.add_argument("--alloc-ratio", default=None)
    args = parser.parse_args(argv)

    setup_logger()
    try:
        ruling = build_ruling(args)
    except ValueError as exc:
        logger.error("裁决参数不合法：{}", exc)
        return 1

    try:
        with get_conn() as conn:
            report_key_observations(conn, ruling)
            store_ruling(conn, ruling)
            conflicts = list_conflicts(conn, symbols=[ruling.symbol])
            effective = [
                event
                for event in load_events(conn, ruling.symbol)
                if ruling.ex_date is None or event.ex_date == ruling.ex_date
            ]
    except Exception as exc:  # noqa: BLE001 - 建表缺失/外键不满足都要显式回给人看，事务已回滚
        logger.error("裁决落库失败：{}", f"{type(exc).__name__}: {exc}")
        return 1

    scope = f"{ruling.symbol} {ruling.ex_date.isoformat()}" if ruling.ex_date else ruling.symbol
    for event in effective:
        logger.info(
            "  生效值 {}：{} 每股现金 {}、送转 {}（源 {}）",
            event.ex_date.isoformat(),
            event.event_type,
            event.cash_per_share,
            event.share_ratio,
            event.source,
        )
    if conflicts:
        logger.error(
            "{} 仍有 {} 条未裁决分歧（已留档，需逐条裁决）",
            scope,
            len(conflicts),
        )
        for conflict in conflicts[:5]:
            logger.error("  {}", conflict.to_dict())
        return 2
    logger.info("{} 裁决完成，无未裁决分歧", scope)
    return 0


if __name__ == "__main__":
    sys.exit(main())
