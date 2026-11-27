"""实盘网关最小验证通道演练（票 48）。

默认 dry-run：只做前置检查、人工二次确认与复核记录，不连接、不发送。
`--live` 会尝试连接网关；缺 SDK/账户/适配器时明确报错并打印安装前置条件。
没有 `--yes` 之类跳过人工确认的参数。
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

from quant.matcher import Order, OrderSide
from quant.trading.compliance import KillSwitch, TradingHalted
from quant.trading.live import (
    DEFAULT_REVIEW_PATH,
    GatewayUnavailable,
    JsonlReviewStore,
    PTradeGateway,
    QmtGateway,
    ValidationChannel,
    ValidationChannelError,
)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="实盘网关最小验证通道演练（默认 dry-run）")
    parser.add_argument("--gateway", choices=["qmt", "ptrade"], default="qmt")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--side", choices=["buy", "sell"], default="buy")
    parser.add_argument("--quantity", type=int, required=True)
    parser.add_argument("--price", type=float, default=None, help="限价；缺省为市价单")
    parser.add_argument("--reference-price", type=float, default=None, help="市价单估值参考价")
    parser.add_argument("--operator", default=None)
    parser.add_argument("--account-id", default=None)
    parser.add_argument("--qmt-path", default=None)
    parser.add_argument("--server", default=None)
    parser.add_argument("--reviews", default=str(DEFAULT_REVIEW_PATH))
    parser.add_argument("--live", action="store_true", help="关闭 dry-run（会尝试连接网关）")
    return parser.parse_args(argv)


def _build_gateway(args: argparse.Namespace) -> QmtGateway | PTradeGateway:
    if args.gateway == "qmt":
        return QmtGateway(account_id=args.account_id, qmt_path=args.qmt_path)
    return PTradeGateway(account_id=args.account_id, server=args.server)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    gateway = _build_gateway(args)

    if not args.live:
        print(
            f"dry-run：SDK {gateway.sdk_module} "
            f"{'可用' if gateway.sdk_available() else '未安装'}；不连接网关，只记录"
        )
    else:
        try:
            gateway.connect()
        except GatewayUnavailable as exc:
            print(str(exc), file=sys.stderr)
            return 2

    channel = ValidationChannel(
        gateway,
        dry_run=not args.live,
        operator=args.operator,
        store=JsonlReviewStore(args.reviews),
        kill_switch=KillSwitch(),
    )
    order = Order(
        order_id=f"drill-{uuid.uuid4().hex[:12]}",
        symbol=args.symbol,
        side=OrderSide.BUY if args.side == "buy" else OrderSide.SELL,
        quantity=args.quantity,
        price=Decimal(str(args.price)) if args.price is not None else None,
        order_date=date.today(),
    )
    try:
        review = channel.submit(
            order,
            reference_price=Decimal(str(args.reference_price))
            if args.reference_price is not None
            else None,
        )
    except TradingHalted as exc:
        print(f"Kill Switch 生效，订单未发送：{exc}", file=sys.stderr)
        return 3
    except ValidationChannelError as exc:
        print(f"订单未发送：{exc}", file=sys.stderr)
        return 2

    print(json.dumps(review.to_dict(), ensure_ascii=False, indent=2))
    print(f"复核记录：{Path(args.reviews)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
