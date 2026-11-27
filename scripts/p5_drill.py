"""P5 报备材料生成与演练 CLI（票 50）。

默认 dry-run：本地仿真网关执行 Kill Switch/断线/红线演练，不连接实盘、
不提交报备。`--live` 只尝试建立网关连接以验证前置条件；即使连接成功，
演练仍使用本地仿真网关，不产生真实委托。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from quant import __version__
from quant.trading.filing import (
    DEFAULT_DEVELOPER,
    DEFAULT_EXECUTION,
    DEFAULT_STRATEGY_TYPE,
    PLACEHOLDER,
    ContactInfo,
    FundsInfo,
    StrategyProfile,
    build_filing_material,
    default_server_info,
    export_materials,
    missing_material_fields,
    run_drills,
)
from quant.trading.live import GatewayUnavailable, PTradeGateway, QmtGateway


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="生成程序化交易报备材料并执行 P5 演练（默认 dry-run）"
    )
    parser.add_argument("--strategy", default="quant-ant 多因子策略")
    parser.add_argument("--version", default=__version__)
    parser.add_argument("--strategy-type", default=DEFAULT_STRATEGY_TYPE)
    parser.add_argument("--execution", default=DEFAULT_EXECUTION)
    parser.add_argument("--developer", default=DEFAULT_DEVELOPER)
    parser.add_argument("--max-rate", type=int, default=1, help="最高申报速率（笔/秒）")
    parser.add_argument("--max-daily-orders", type=int, default=100)
    parser.add_argument("--server-host", default=None)
    parser.add_argument("--server-location", default="境内")
    parser.add_argument("--broker", default=PLACEHOLDER)
    parser.add_argument("--gateway", choices=["qmt", "ptrade"], default="qmt")
    parser.add_argument("--account-id", default=None, help="仅用于脱敏展示，不会明文写入输出")
    parser.add_argument("--qmt-path", default=None)
    parser.add_argument("--funds-scale", default=PLACEHOLDER)
    parser.add_argument("--funds-source", default=PLACEHOLDER)
    parser.add_argument("--leverage", default=PLACEHOLDER)
    parser.add_argument("--contact-name", default=PLACEHOLDER)
    parser.add_argument("--contact-phone", default=PLACEHOLDER)
    parser.add_argument("--contact-email", default=PLACEHOLDER)
    parser.add_argument("--operator", default=None)
    parser.add_argument("--note", action="append", default=[], help="附加备注，可重复")
    parser.add_argument("--out-dir", default=None, help="导出 Markdown/JSON 的目录")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出材料与报告")
    parser.add_argument(
        "--live",
        action="store_true",
        help="尝试连接实盘网关验证前置条件；演练仍使用本地仿真",
    )
    return parser.parse_args(argv)


def _operator(explicit: str | None) -> str:
    return (explicit or os.environ.get("QUANT_OPERATOR") or getpass.getuser() or "p5-drill").strip()


def _build_gateway(args: argparse.Namespace) -> QmtGateway | PTradeGateway:
    if args.gateway == "qmt":
        return QmtGateway(account_id=args.account_id, qmt_path=args.qmt_path)
    return PTradeGateway(account_id=args.account_id)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    gateway_label = "QMT" if args.gateway == "qmt" else "PTrade"

    if args.live:
        gateway = _build_gateway(args)
        try:
            gateway.connect()
        except GatewayUnavailable as exc:
            print(str(exc), file=sys.stderr)
            return 2
        gateway.close()
        print("实盘网关连接已建立；演练仍使用本地仿真网关，不产生真实委托", file=sys.stderr)
    else:
        print(
            "dry-run：本地仿真演练，不连接实盘、不发送委托、不提交报备",
            file=sys.stderr,
        )

    strategy = StrategyProfile(
        name=args.strategy,
        version=args.version,
        strategy_type=args.strategy_type,
        execution=args.execution,
        max_order_rate_per_second=args.max_rate,
        max_daily_orders=args.max_daily_orders,
        developer=args.developer,
    )
    server = default_server_info(
        host=args.server_host,
        location=args.server_location,
        broker=args.broker,
        gateway=gateway_label,
        account_id=args.account_id,
    )
    material = build_filing_material(
        strategy,
        server=server,
        funds=FundsInfo(
            scale=args.funds_scale,
            source=args.funds_source,
            leverage=args.leverage,
        ),
        contacts=ContactInfo(
            name=args.contact_name,
            phone=args.contact_phone,
            email=args.contact_email,
        ),
        notes=tuple(args.note),
    )
    report = run_drills(
        strategy,
        dry_run=not args.live,
        operator=_operator(args.operator),
    )

    missing = missing_material_fields(material)
    if missing:
        print(f"报备材料缺少字段：{', '.join(missing)}", file=sys.stderr)
    if strategy.high_frequency:
        print(
            "提示：申报速率/单日笔数触及高频档位，需额外报告服务器所在地、测试报告与应急方案",
            file=sys.stderr,
        )
    print(
        f"演练：{'通过' if report.passed else '失败'} "
        f"({sum(1 for step in report.steps if step.passed)}/{len(report.steps)})，"
        f"策略 {strategy.name} v{strategy.version}",
        file=sys.stderr,
    )

    if args.out_dir:
        paths = export_materials(material, report, args.out_dir)
        for label, path in paths.items():
            print(f"导出 {label}: {Path(path)}", file=sys.stderr)

    if args.json:
        print(
            json.dumps(
                {"material": material.to_dict(), "report": report.to_dict()},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(material.render_markdown())
        print()
        print(report.render_markdown())

    if missing or not report.passed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
