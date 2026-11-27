"""选股漏斗体检：逐配置打印当日「宇宙 → 硬过滤 → 因子约束 → 榜单」的 counts。

票 52 用它复跑 #15 漏斗，票 53 用它做出厂阈值的可满足性体检。只读，不落库。

用法：
  .venv/bin/python -m scripts.audit_filter_funnel --date 2026-10-30
  .venv/bin/python -m scripts.audit_filter_funnel --date 2026-10-30 \
      --strategy 价值低估值v1 --show-list 10
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date, timedelta
from typing import Any

from quant.core.db import get_conn
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.store import list_strategies

META_COLUMNS = ("debt_ratio", "roe", "circ_mv", "industry", "tradestatus", "is_st")


def latest_active_per_name(conn: Any) -> dict[str, Any]:
    """同名只取最新 active 版本——与主链路出榜口径一致（票 51 不一致 2）。"""
    stored: dict[str, Any] = {}
    for item in list_strategies(conn, status="active"):
        current = stored.get(item.name)
        if current is None or item.version > current.version:
            stored[item.name] = item
    return stored


def report_day(conn: Any, td: date, *, only: str | None, show_list: int) -> int:
    backend = DefaultBackend(conn, "data", PipelineSettings())
    stored = latest_active_per_name(conn)
    if only:
        stored = {name: item for name, item in stored.items() if name == only}
    if not stored:
        print(f"没有匹配的同名最新 active 配置（--strategy {only!r}？）", file=sys.stderr)
        return 1

    symbols = [info.symbol for info in backend._trading_symbols(td)]
    if not symbols:
        print(f"{td} 当日无行情宇宙（日线没跑？）", file=sys.stderr)
        return 1
    start = td - timedelta(days=backend.settings.factor_lookback_days)
    meta = backend._build_meta(symbols, start, td)
    if meta.empty or td not in set(meta.index.get_level_values("trade_date")):
        print(f"meta 缺少 {td} 截面", file=sys.stderr)
        return 1
    row = meta.xs(td, level="trade_date")

    print(f"基准日 {td}：宇宙 {len(symbols)} 只，截面 {len(row)} 行")
    for column in META_COLUMNS:
        if column in row.columns:
            print(f"  {column} 非空 {int(row[column].notna().sum())} / {len(row)}")

    total_lists = 0
    for name in sorted(stored):
        item = stored[name]
        try:
            panels = backend._load_panels(item.config, start, td)
        except Exception as exc:  # noqa: BLE001 - 面板缺失逐配置打印，不中断体检
            print(f"\n[{name}#{item.strategy_id} v{item.version}] 因子面板不可用：{exc}")
            continue
        strategy = ConfigurableStrategy(item.config, factor_panels=panels, meta=meta)
        result = strategy.filter_universe(td)
        signals = strategy.generate_signals(td)
        total_lists += len(signals)
        print(
            f"\n[{name}#{item.strategy_id} v{item.version}] "
            f"候选 {len(result.eligible)} → 榜 {len(signals)} 条"
        )
        print(f"  排除分布 {dict(Counter(result.excluded.values()).most_common())}")
        if result.unavailable:
            print(f"  整列无值而跳过的硬过滤（榜单宽于配置，不可直接采信）：{result.unavailable}")
        for factor_name in item.config.factor_names:
            frame = strategy._panels[factor_name]
            width = int(frame.loc[td].notna().sum()) if td in frame.index else 0
            in_pool = (
                int(frame.loc[td].reindex(result.eligible).notna().sum())
                if td in frame.index
                else 0
            )
            print(f"  打分项 {factor_name}：当日全市场宽度 {width} / 候选中有值 {in_pool}")
        for name_key in list(
            dict.fromkeys([*item.config.filters.factor_min, *item.config.filters.factor_max])
        ):
            frame = strategy._panels.get(name_key)
            values = frame.loc[td] if frame is not None and td in frame.index else None
            if values is None:
                print(f"  硬约束 {name_key}：当日无截面")
                continue
            print(
                f"  硬约束 {name_key}：当日有值 {int(values.notna().sum())}，"
                f"min {float(values.min()) if values.notna().any() else float('nan'):.4g} / "
                f"max {float(values.max()) if values.notna().any() else float('nan'):.4g}，"
                f"阈值 min={item.config.filters.factor_min.get(name_key)} "
                f"max={item.config.filters.factor_max.get(name_key)}"
            )
        for signal in signals[:show_list]:
            print(
                f"    #{signal.rank} {signal.symbol} score={signal.score:.4f} {signal.reason_codes}"
            )
    print(f"\n合计榜单 {total_lists} 条（{len(stored)} 个配置）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="基准交易日 YYYY-MM-DD")
    parser.add_argument("--strategy", help="只看某个配置（按名称）")
    parser.add_argument("--show-list", type=int, default=0, help="每配置打印前 N 条榜单")
    args = parser.parse_args()
    td = date.fromisoformat(str(args.date))
    with get_conn() as conn:
        return report_day(conn, td, only=args.strategy, show_list=args.show_list)


if __name__ == "__main__":
    sys.exit(main())
