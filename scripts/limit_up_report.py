"""打板可行性报告 CLI（票 47）。

读取本地 L2 快照/逐笔文件，重建订单簿并输出封板排队量、封板前可买量、
基于历史观测的成交概率。无 L2 数据时明确输出“未验证”。
真实 L2 数据需另行采购，本地文件格式见 quant/replay/l2.py。
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from quant.replay.l2 import (
    L2DataError,
    LimitUpObservation,
    analyze_limit_up,
    empty_l2_day,
    infer_limit_price,
    limit_ratio_for,
    load_l2_day,
)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="L2 打板可行性报告（只分析，不下单）")
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--snapshots", default=None, help="本地快照 parquet/csv")
    parser.add_argument("--trades", default=None, help="本地逐笔成交 parquet/csv")
    parser.add_argument("--limit-price", type=float, default=None, help="涨停价；缺省用前收推算")
    parser.add_argument("--pre-close", type=float, default=None, help="昨日收盘价")
    parser.add_argument("--ratio", type=float, default=None, help="涨跌停比例，缺省按板块推断")
    parser.add_argument("--is-st", action="store_true")
    parser.add_argument("--depth", type=int, default=None)
    parser.add_argument("--min-samples", type=int, default=5)
    parser.add_argument("--synthetic", action="store_true", help="样本为合成数据时标注")
    parser.add_argument("--history-json", default=None, help="历史 LimitUpObservation 列表")
    parser.add_argument("--out", default=None)
    return parser.parse_args(argv)


def _resolve_limit_price(args: argparse.Namespace) -> float:
    if args.limit_price is not None:
        return args.limit_price
    if args.pre_close is None:
        raise SystemExit("缺少 --limit-price 或 --pre-close")
    ratio = (
        args.ratio
        if args.ratio is not None
        else float(limit_ratio_for(args.symbol, is_st=args.is_st))
    )
    return infer_limit_price(args.pre_close, ratio)


def _load_history(path: str | None) -> list[LimitUpObservation]:
    if not path:
        return []
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise L2DataError("history-json 需为数组")
    return [LimitUpObservation.from_dict(item) for item in payload]


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    limit_price = _resolve_limit_price(args)
    history = _load_history(args.history_json)

    if args.snapshots is None:
        day = empty_l2_day(args.date, args.symbol)
    else:
        day = load_l2_day(
            args.snapshots,
            args.trades,
            symbol=args.symbol,
            trade_date=args.date,
            depth=args.depth,
            synthetic=args.synthetic,
        )

    report = analyze_limit_up(
        day,
        limit_price=limit_price,
        history=history,
        min_samples=args.min_samples,
    )
    payload = report.to_dict()
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
