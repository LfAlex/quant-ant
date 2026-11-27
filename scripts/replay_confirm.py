"""盘中确认回放 CLI（票 46）。

读取 T 日 next_day_confirm 条件，在 T+1 分钟线上跑确认状态机并落 confirm_event。
分钟线优先来自 MinuteStore；无分钟数据时可用 --synthetic-from-daily 由真实日线
OHLC/成交量生成确定性路径，仅用于打通链路，不代表真实盘中形态。
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from quant.core.db import get_conn
from quant.data.minute_store import MINUTE_COLUMNS, create_minute_store
from quant.data.store import read_daily
from quant.intraday.confirm import (
    ConfirmExecutor,
    ConfirmParams,
    PgConfirmStore,
    SymbolReference,
)


def _session_times() -> list[time]:
    base = datetime(2000, 1, 1)
    morning = [base.replace(hour=9, minute=31) + timedelta(minutes=index) for index in range(120)]
    afternoon = [base.replace(hour=13, minute=1) + timedelta(minutes=index) for index in range(120)]
    return [moment.time() for moment in morning + afternoon]


_TRADING_TIMES: list[time] = _session_times()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="盘中确认回放（只观察，不下单）")
    parser.add_argument("--signal-date", type=date.fromisoformat, required=True)
    parser.add_argument("--trade-date", type=date.fromisoformat, required=True)
    parser.add_argument("--strategy-id", type=int, default=None)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--minute-dir", default=None, help="分钟线根目录，默认同 data-dir")
    parser.add_argument(
        "--synthetic-from-daily",
        action="store_true",
        help="无分钟线时用 T+1 日线 OHLC 生成确定性路径（仅链路验证）",
    )
    parser.add_argument(
        "--min-bars",
        type=int,
        default=1,
        help="判定前的最少快照数；1 = 第一根 bar 就能定生死（默认，噪声大）",
    )
    parser.add_argument(
        "--vwap-tolerance",
        type=float,
        default=0.0,
        help="均价下沿容忍度，0.002 = 允许现价低于 VWAP 0.2%%",
    )
    parser.add_argument("--dry-run", action="store_true", help="不写 confirm_event")
    parser.add_argument("--out", default=None)
    return parser.parse_args(argv)


def _daily_row(daily: pd.DataFrame | None, day: date) -> pd.Series | None:
    if daily is None or daily.empty:
        return None
    frame = daily.copy()
    frame["date"] = frame["date"].map(lambda value: pd.Timestamp(value).date())
    matched = frame[frame["date"] == day]
    return matched.iloc[-1] if not matched.empty else None


def _synthetic_path(symbol: str, row: pd.Series, day: date) -> pd.DataFrame:
    """open → high → low → close 的三段式路径，总量与日线一致。"""
    open_price = float(row["open"])
    high = max(float(row["high"]), open_price)
    low = min(float(row["low"]), open_price, high)
    close = float(row["close"])
    total_volume = float(row["volume"]) * 100.0

    prices: list[float] = []
    anchors = [(0, open_price), (29, high), (149, low), (239, close)]
    for (start_index, start_price), (end_index, end_price) in zip(
        anchors, anchors[1:], strict=False
    ):
        span = end_index - start_index
        for step in range(span):
            prices.append(start_price + (end_price - start_price) * step / span)
    prices.append(close)

    weights = [1.0 + 2.0 * abs(index - 119.5) / 119.5 for index in range(len(prices))]
    total_weight = sum(weights)
    rows = []
    previous = open_price
    for index, (clock, price, weight) in enumerate(
        zip(_TRADING_TIMES, prices, weights, strict=True)
    ):
        bar_open = previous if index else open_price
        rows.append(
            {
                "datetime": datetime.combine(day, clock),
                "symbol": symbol,
                "open": bar_open,
                "high": max(bar_open, price) + 0.002,
                "low": min(bar_open, price) - 0.002,
                "close": price,
                "volume": total_volume * weight / total_weight,
                "amount": price * total_volume * weight / total_weight,
            }
        )
        previous = price
    return pd.DataFrame(rows, columns=MINUTE_COLUMNS)


def _load_minutes(
    *,
    minute_dir: Path,
    symbols: list[str],
    trade_date: date,
    daily_by_symbol: dict[str, pd.Series],
    synthetic: bool,
) -> tuple[pd.DataFrame, set[str]]:
    store = create_minute_store(
        SimpleNamespace(data_dir=minute_dir, clickhouse_host=None, redis_url=None)
    )
    frames = []
    synthetic_symbols: set[str] = set()
    for symbol in symbols:
        bars = store.read(symbols=symbol, start=trade_date, end=trade_date)
        if bars.empty and synthetic and symbol in daily_by_symbol:
            bars = _synthetic_path(symbol, daily_by_symbol[symbol], trade_date)
            synthetic_symbols.add(symbol)
        if not bars.empty:
            frames.append(bars)
    if not frames:
        return pd.DataFrame(columns=MINUTE_COLUMNS), synthetic_symbols
    return pd.concat(frames, ignore_index=True), synthetic_symbols


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.trade_date <= args.signal_date:
        raise SystemExit("--trade-date 必须晚于 --signal-date")
    data_dir = Path(args.data_dir)
    minute_dir = Path(args.minute_dir) if args.minute_dir else data_dir

    with get_conn() as conn:
        store = PgConfirmStore(conn)
        candidates = store.load_candidates(args.signal_date, args.strategy_id)
        if not candidates:
            raise SystemExit(f"{args.signal_date} 没有可回放的确认条件")
        symbols = sorted({candidate.symbol for candidate in candidates})

        references: dict[str, SymbolReference] = {}
        daily_by_symbol: dict[str, pd.Series] = {}
        for symbol in symbols:
            daily = read_daily(data_dir, symbol)
            signal_bar = _daily_row(daily, args.signal_date)
            trade_bar = _daily_row(daily, args.trade_date)
            if signal_bar is not None:
                references[symbol] = SymbolReference(
                    prev_close=float(signal_bar["close"]),
                    prev_amount=float(signal_bar["amount"]),
                )
            if trade_bar is not None:
                daily_by_symbol[symbol] = trade_bar

        bars, synthetic_symbols = _load_minutes(
            minute_dir=minute_dir,
            symbols=symbols,
            trade_date=args.trade_date,
            daily_by_symbol=daily_by_symbol,
            synthetic=args.synthetic_from_daily,
        )
        run = ConfirmExecutor(
            store,
            ConfirmParams(min_bars=args.min_bars, vwap_tolerance=args.vwap_tolerance),
        ).replay(
            signal_date=args.signal_date,
            trade_date=args.trade_date,
            bars=bars,
            references=references,
            strategy_id=args.strategy_id,
            persist=not args.dry_run,
            labels={"synthetic_symbols": sorted(synthetic_symbols)} if synthetic_symbols else None,
        )

    output = run.to_dict()
    output["minute_source"] = "parquet+synthetic" if synthetic_symbols else "parquet"
    output["synthetic_symbols"] = sorted(synthetic_symbols)
    output["params"] = {"min_bars": args.min_bars, "vwap_tolerance": args.vwap_tolerance}
    out_path = (
        Path(args.out)
        if args.out
        else (
            data_dir
            / "reports"
            / "ticket46"
            / f"confirm_replay_{args.signal_date}_{args.trade_date}.json"
        )
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(output, ensure_ascii=False, indent=2), "utf-8")

    print(
        f"replay {args.signal_date} -> {args.trade_date} | "
        f"候选 {run.candidates} | 确认 {run.confirmed} | 放弃 {run.abandoned} | "
        f"写入 {run.persisted} | 模式 {run.mode.value}"
    )
    if synthetic_symbols:
        print(f"注意：{len(synthetic_symbols)} 个标的分钟线由日线合成，仅用于链路验证")
    for event in run.events:
        print(
            f"  {event.symbol} {event.decision.value:9s} {event.rule:20s} "
            f"{event.observed_at.strftime('%H:%M')} {event.reason}"
        )
    print(f"报告：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
