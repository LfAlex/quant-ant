"""只回补策略信号历史（signals + publish），不重复拉行情、不跑其余日终步骤。

用途：新策略上线后需要历史 `strategy_signal` 才能回算模拟组合；完整日终链路
单日约 40 分钟，逐日补跑不现实。这里复用 `DefaultBackend` 的面板与
`ConfigurableStrategy` 打分，再走与日终相同的 `augment_reason_codes`/`save_signals`，
保证落库口径一致。

用法：
  .venv/bin/python -m scripts.backfill_signals --days 120 \
      --strategies S19均线趋势低吸 S20箱体突破 ...
  .venv/bin/python -m scripts.backfill_signals --start 2026-06-17 --end 2026-12-04
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.pipeline.feasibility import latest_trade_date
from quant.pipeline.reasons import augment_reason_codes
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.store import list_strategies, save_signals


def _latest_active(conn) -> list:
    latest: dict[str, object] = {}
    for item in list_strategies(conn, status="active"):
        current = latest.get(item.name)
        if current is None or item.version > current.version:  # type: ignore[attr-defined]
            latest[item.name] = item
    return [latest[name] for name in sorted(latest)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--days", type=int, default=120, help="未给 --start 时回补最近 N 个交易日")
    parser.add_argument(
        "--strategies", nargs="+", default=None, help="策略名；缺省为全部 active 非降级"
    )
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--lookback-days", type=int, default=300)
    args = parser.parse_args(argv)

    setup_logger()
    settings = PipelineSettings()
    with get_conn() as conn:
        backend = DefaultBackend(conn, Path(args.data_dir), settings)
        end = args.end or latest_trade_date(conn)
        if args.start is not None:
            start = args.start
        else:
            window = backend._trading_dates(  # noqa: SLF001
                end - timedelta(days=max(args.days * 2, 60)), end
            )
            if not window:
                raise SystemExit(f"{end} 之前没有交易日")
            start = window[-args.days] if len(window) >= args.days else window[0]
        if start > end:
            raise SystemExit("--start 不能晚于 --end")

        dates = backend._trading_dates(start, end)  # noqa: SLF001
        strategies = _latest_active(conn)
        if args.strategies:
            wanted = set(args.strategies)
            unknown = wanted - {item.name for item in strategies}
            if unknown:
                raise SystemExit(f"未找到 active 策略：{sorted(unknown)}")
            strategies = [item for item in strategies if item.name in wanted]
        strategies = [item for item in strategies if not item.config.degraded]
        if not strategies:
            raise SystemExit("没有可回补的 active 非降级策略")
        if not dates:
            raise SystemExit(f"{start}~{end} 没有交易日")

        symbols = backend._backtest_symbols(start, end)  # noqa: SLF001
        data_start = start - timedelta(days=args.lookback_days)
        meta = backend._build_meta(symbols, data_start, end)  # noqa: SLF001
        if meta.empty:
            raise SystemExit("行情为空，无法生成信号")
        available_dates = set(meta.index.get_level_values("trade_date"))
        missing_meta = [day for day in dates if day not in available_dates]
        if missing_meta:
            logger.warning(
                "以下日期缺少行情截面，将跳过：{}", [d.isoformat() for d in missing_meta]
            )

        logger.info(
            "信号回补：{}~{}（{} 个交易日），策略 {} 个：{}",
            start,
            end,
            len(dates),
            len(strategies),
            [item.name for item in strategies],
        )
        panel_cache: dict[tuple[str, date, date], object] = {}
        totals: dict[str, int] = {}
        for index, stored in enumerate(strategies, start=1):
            config = stored.config
            panels = backend._load_panels(config, data_start, end, cache=panel_cache)  # noqa: SLF001
            strategy = ConfigurableStrategy(config, factor_panels=panels, meta=meta)
            written = 0
            for day in dates:
                if day not in available_dates:
                    continue
                generated = strategy.generate_signals(day)
                enriched = augment_reason_codes(conn, day, generated)
                result = save_signals(conn, stored.strategy_id, day, enriched)
                written += result.inserted
            conn.commit()
            totals[stored.name] = written
            logger.info(
                "[{}/{}] {}（#{}）写入 {} 条信号",
                index,
                len(strategies),
                stored.name,
                stored.strategy_id,
                written,
            )
        logger.info("信号回补完成：{}", totals)
    return 0


if __name__ == "__main__":
    sys.exit(main())
