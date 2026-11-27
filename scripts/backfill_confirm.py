"""次日确认回填：按交易日生成确认条件并回填次日结果（票 36）。

用法：
  .venv/bin/python -m scripts.backfill_confirm --start 2026-08-17 --end 2026-10-29
  .venv/bin/python -m scripts.backfill_confirm --start 2026-08-17 --end 2026-10-29 \
      --strategies 涨停洗盘 趋势跌停反包 "RPS 动量突破"

逐日执行：生成信号 → 落 strategy_signal → 生成 next_day_confirm →
下一交易日回填 realized。最后一日的回填会利用 end 之后的一个交易日完成。

`--warmup-days` 会在 start 之前额外生成 N 个交易日的信号（只落 strategy_signal，
不生成确认行），用于给条件统计积累最小样本；否则前若干个交易日会因
历史候选不足而跳过。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineContext, PipelineSettings
from quant.strategy.confirm import confirm_payload, process_confirm_day
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.store import StoredStrategy, list_strategies, save_signals


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="次日确认条件生成与回填")
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--strategies", nargs="+", default=None)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--report", default="data/reports/ticket36/confirm_backfill.json")
    parser.add_argument(
        "--warmup-days",
        type=int,
        default=30,
        help="start 之前额外生成信号的交易日数（只预热历史，不产出确认行）",
    )
    return parser.parse_args(argv)


def _confirm_configs(
    conn,
    selected: list[str] | None,
) -> list[StoredStrategy]:
    latest: dict[str, StoredStrategy] = {}
    for item in list_strategies(conn, status="active"):
        current = latest.get(item.name)
        if current is None or item.version > current.version:
            latest[item.name] = item
    configs = [item for item in latest.values() if item.config.confirm is not None]
    if selected:
        unknown = set(selected) - {item.name for item in configs}
        if unknown:
            raise SystemExit(f"未配置确认规则或不存在：{sorted(unknown)}")
        configs = [item for item in configs if item.name in selected]
    return sorted(configs, key=lambda item: item.name)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.end < args.start:
        raise SystemExit("--end 不能早于 --start")
    setup_logger()

    with get_conn() as conn:
        backend = DefaultBackend(conn, Path(args.data_dir), PipelineSettings())
        configs = _confirm_configs(conn, args.strategies)
        if not configs:
            raise SystemExit("没有启用 confirm 规则的 active 策略")

        start = args.start
        end = args.end
        lookback_days = max(
            item.config.confirm.lookback_days for item in configs if item.config.confirm
        )
        price_start = start - timedelta(days=lookback_days * 2 + 30)
        price_end = end + timedelta(days=15)
        symbols = backend._backtest_symbols(start, end)  # noqa: SLF001
        if not symbols:
            raise SystemExit("股票池为空")
        long = backend._load_long_prices(symbols, price_start, price_end)  # noqa: SLF001
        if long.empty:
            raise SystemExit("行情为空，无法回填")
        meta = backend._build_meta(symbols, price_start, price_end, long=long)  # noqa: SLF001
        if meta.empty:
            raise SystemExit("截面元数据为空")

        warmup_days = max(args.warmup_days, 0)
        warmup_dates: list[date] = []
        if warmup_days:
            window_start = start - timedelta(days=warmup_days * 2 + 10)
            warmup_dates = backend._trading_dates(  # noqa: SLF001
                window_start, start - timedelta(days=1)
            )[-warmup_days:]
        panels_start = warmup_dates[0] if warmup_dates else start

        strategies: list[tuple[StoredStrategy, ConfigurableStrategy, set[date]]] = []
        for item in configs:
            item_warmup = warmup_dates
            try:
                panels = backend._load_panels(item.config, panels_start, end)  # noqa: SLF001
            except ValueError as exc:
                logger.warning("{} 预热区间因子不足，跳过预热：{}", item.name, exc)
                panels = backend._load_panels(item.config, start, end)  # noqa: SLF001
                item_warmup = []
            strategy = ConfigurableStrategy(item.config, factor_panels=panels, meta=meta)
            strategies.append((item, strategy, set(item_warmup)))

        dates = backend._trading_dates(start, end)  # noqa: SLF001
        if not dates:
            raise SystemExit("区间内无交易日")
        next_days = backend._trading_dates(end + timedelta(days=1), price_end)  # noqa: SLF001
        backfill_only = next_days[0] if next_days else None

        totals = {"generated": 0, "backfilled": 0}
        failures: dict[str, str] = {}
        per_day: list[dict[str, object]] = []
        processed_days: list[dict[str, object]] = []
        skipped_days: dict[str, dict[str, str]] = {}

        def generate(day: date, entries) -> PipelineContext:
            ctx = PipelineContext(trade_date=day, data_snapshot_date=day, symbols=symbols)
            for item, strategy, _ in entries:
                try:
                    signals = strategy.generate_signals(day)
                except Exception as exc:  # noqa: BLE001 - 单策略失败继续
                    failures[f"{item.name}@{day}"] = f"{type(exc).__name__}: {exc}"
                    signals = []
                save_signals(conn, item.strategy_id, day, signals)
                ctx.signals[item.strategy_id] = signals
                ctx.strategy_names[item.strategy_id] = item.name
            return ctx

        for day in warmup_dates:
            entries = [(item, strategy, days) for item, strategy, days in strategies if day in days]
            if entries:
                generate(day, entries)
                conn.commit()

        if warmup_dates:
            logger.info(
                "预热 {} 个交易日（{} ~ {}），区间内统计从 {} 起算",
                len(warmup_dates),
                warmup_dates[0],
                warmup_dates[-1],
                start,
            )

        for day in [*dates, *([backfill_only] if backfill_only else [])]:
            if day != backfill_only:
                ctx = generate(day, strategies)
            else:
                ctx = PipelineContext(trade_date=day, data_snapshot_date=day, symbols=symbols)

            detail = process_confirm_day(
                conn,
                trade_date=day,
                strategies=[
                    (item.strategy_id, item.name, item.config) for item, _, _ in strategies
                ],
                signals_by_strategy=ctx.signals,
                prices=long,
            )
            conn.commit()
            generated = sum(detail["generated"].values())
            backfilled = sum(detail["backfilled"].values())
            totals["generated"] += generated
            totals["backfilled"] += backfilled
            for name, error in detail["failures"].items():
                failures[f"{name}@{day}"] = error
            if day != backfill_only:
                processed_days.append(
                    {
                        "trade_date": day.isoformat(),
                        "generated": detail["generated"],
                        "backfilled": detail["backfilled"],
                        "skipped": detail["skipped"],
                    }
                )
            if detail["skipped"]:
                skipped_days[day.isoformat()] = detail["skipped"]
            if generated or backfilled:
                per_day.append(
                    {
                        "trade_date": day.isoformat(),
                        "generated": detail["generated"],
                        "backfilled": detail["backfilled"],
                    }
                )
                logger.info(
                    "{}：生成 {} 条，回填 {} 条",
                    day,
                    generated,
                    backfilled,
                )

        coverage = _coverage(conn, start, end)
        last_payload = confirm_payload(conn, dates[-1])
        report = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "backfill_only_date": backfill_only.isoformat() if backfill_only else None,
            "strategies": [
                {
                    "strategy_id": item.strategy_id,
                    "name": item.name,
                    "version": item.version,
                    "confirm": item.config.confirm.model_dump(mode="json")
                    if item.config.confirm
                    else None,
                }
                for item, _, _ in strategies
            ],
            "warmup": {
                "days": len(warmup_dates),
                "start": warmup_dates[0].isoformat() if warmup_dates else None,
                "end": warmup_dates[-1].isoformat() if warmup_dates else None,
            },
            "trading_days": len(dates),
            "days_processed": len(processed_days),
            "days_with_candidates": sum(
                1 for entry in processed_days if sum(entry["generated"].values()) > 0
            ),
            "skipped_days": skipped_days,
            "totals": totals,
            "coverage": coverage,
            "failures": failures,
            "daily": processed_days,
            "last_day_summary": last_payload["summary"],
        }
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        logger.info("回填报告：{}", path)
        logger.info("结果：{}；覆盖 {}", totals, coverage)
    return 0 if not failures else 1


def _coverage(conn, start: date, end: date) -> list[dict[str, object]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT strategy_id,
                   count(*) AS candidates,
                   count(realized) AS backfilled,
                   count(*) FILTER (
                       WHERE realized IS NOT NULL AND (realized->>'passed')::boolean
                   ) AS passed,
                   count(*) FILTER (
                       WHERE realized IS NOT NULL
                         AND (realized->>'conditional_hit')::boolean
                   ) AS hits,
                   count(DISTINCT trade_date) AS days
            FROM next_day_confirm
            WHERE trade_date BETWEEN %s AND %s
            GROUP BY strategy_id
            ORDER BY strategy_id
            """,
            (start, end),
        )
        rows = cur.fetchall()
    return [
        {
            "strategy_id": int(row[0]),
            "candidates": int(row[1]),
            "backfilled": int(row[2]),
            "passed": int(row[3]),
            "hits": int(row[4]),
            "condition_hit_rate": (row[4] / row[3]) if row[3] else None,
            "days": int(row[5]),
        }
        for row in rows
    ]


if __name__ == "__main__":
    sys.exit(main())
