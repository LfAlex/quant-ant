"""按日期区间重算因子并落盘（含血缘与数据修正记录）。

用法：
  .venv/bin/python -m scripts.recompute_factors --start 2024-01-01 --end 2026-10-30
  .venv/bin/python -m scripts.recompute_factors --start 2026-10-30 --end 2026-10-30 \
      --names sector_strength leader_rank turnover_agg
  .venv/bin/python -m scripts.recompute_factors --start 2024-01-01 --end 2026-10-30 \
      --strategies 龙头战法 机构抱团
  .venv/bin/python -m scripts.recompute_factors --start 2023-01-03 --end 2026-10-30 \
      --correction-type adjust_event --reason "复权事件回补（票 58）"

回看长度取 `factor_lookback_days` 与因子 metadata.history_days 的较大值，
确保 roe_stable_8q / pe_pct_3y 等长窗口因子有足够历史。
输入哈希与同快照日的旧血缘不一致时，按票 15 写一条 `data_correction_log`：
重算必须留下「哪一份结果因为什么过期」的记录，不然旧回测照样能被人当新结论用。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data_correction import DataCorrection, record_data_correction
from quant.factor.engine import LocalFactorEngine
from quant.factor.registry import list_factors, load_factor_spec
from quant.factor.storage import store_factor_values
from quant.lineage import (
    FactorLineage,
    compute_dataframe_hash,
    get_factor_lineage,
    record_factor_lineage,
)
from quant.pipeline.backend import DefaultBackend, _as_date_value, _factor_data_hash
from quant.pipeline.daily import PipelineSettings
from quant.strategy.store import list_strategies


def _resolve_names(conn, names: list[str] | None, strategies: list[str] | None) -> list[str]:
    if names:
        return sorted(set(names))
    wanted = {item.config.name for item in list_strategies(conn)}
    selected = strategies or sorted(wanted)
    unknown = set(selected) - wanted
    if unknown:
        raise SystemExit(f"未知策略：{sorted(unknown)}")
    factor_names: set[str] = set()
    for item in list_strategies(conn):
        if item.config.name in selected:
            factor_names.update(item.config.factor_names)
            factor_names.update(item.config.filters.factor_min)
            factor_names.update(item.config.filters.factor_max)
    return sorted(factor_names)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--names", nargs="+", default=None)
    parser.add_argument("--strategies", nargs="+", default=None)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--lookback-days", type=int, default=300)
    parser.add_argument(
        "--correction-type",
        choices=("adjust_event", "data_source", "recalculation"),
        default="recalculation",
        help="输入哈希变化时写进 data_correction_log 的修正类型（票 15）",
    )
    parser.add_argument("--reason", default=None, help="修正原因，默认取输入哈希前后值")
    args = parser.parse_args(argv)

    if args.end < args.start:
        raise SystemExit("--end 不能早于 --start")

    setup_logger()
    with get_conn() as conn:
        specs = list_factors(conn)
        spec_by_name = {spec.name: spec for spec in specs}
        names = _resolve_names(conn, args.names, args.strategies)
        missing = [name for name in names if name not in spec_by_name]
        if missing:
            raise SystemExit(f"因子未注册：{missing}")
        inactive = [name for name in names if spec_by_name[name].status != "active"]
        if inactive:
            raise SystemExit(f"因子非 active：{inactive}")

        lookback = max(
            [args.lookback_days]
            + [
                int(load_factor_spec(spec_by_name[name]).metadata.get("history_days", 0))
                for name in names
            ]
        )
        backend = DefaultBackend(conn, Path(args.data_dir), PipelineSettings())
        symbols = backend._backtest_symbols(args.start, args.end)  # noqa: SLF001
        data_start = args.start - timedelta(days=lookback)
        logger.info(
            "重算 {} 个因子：{}~{}（回看 {} 天，{} 只标的）",
            len(names),
            args.start,
            args.end,
            lookback,
            len(symbols),
        )
        data = backend._build_factor_data(symbols, data_start, args.end)  # noqa: SLF001
        if data.qfq_close.empty:
            raise SystemExit("行情为空，无法重算")
        input_hash = _factor_data_hash(data)
        engine = LocalFactorEngine(conn)

        failures: dict[str, str] = {}
        corrections: list[str] = []
        for name in names:
            try:
                # 先取旧血缘：新血缘按 (因子, 快照日) upsert，算完就查不到「改之前是什么」了。
                prev = get_factor_lineage(conn, name, args.end)
                values = engine.compute_with_preprocess(name, data)
                if values is None or values.empty:
                    failures[name] = "empty"
                    continue
                mask = [args.start <= _as_date_value(idx) <= args.end for idx in values.index]
                subset = values.loc[mask]
                if subset.empty:
                    failures[name] = "empty_in_window"
                    continue
                rows = store_factor_values(Path(args.data_dir), name, subset)
                spec = spec_by_name[name]
                record_factor_lineage(
                    conn,
                    FactorLineage(
                        factor_name=name,
                        factor_version=spec.version,
                        data_snapshot_date=args.end,
                        preprocess_params={"steps": list(spec.preprocess)},
                        compute_params=dict(spec.params),
                        input_hash=input_hash,
                        output_hash=compute_dataframe_hash(subset),
                    ),
                )
                if prev is not None and prev.input_hash != input_hash:
                    record_data_correction(
                        conn,
                        DataCorrection(
                            correction_id=0,
                            factor_name=name,
                            correction_date=date.today(),
                            affected_date_range=(args.start, args.end),
                            correction_type=args.correction_type,
                            old_version=prev.factor_version,
                            new_version=spec.version,
                            reason=args.reason
                            or f"因子输入数据变化：{prev.input_hash[:8]}→{input_hash[:8]}",
                            created_at=datetime.now(),
                        ),
                    )
                    corrections.append(name)
                logger.info(
                    "{}：{} 日 × {} 列，落盘 {} 行",
                    name,
                    len(subset),
                    int(subset.notna().any(axis=0).sum()),
                    rows,
                )
            except Exception as exc:  # noqa: BLE001 - 单因子失败继续
                failures[name] = f"{type(exc).__name__}: {exc}"
                logger.error("{} 重算失败：{}", name, exc)

        if failures:
            logger.error("失败 {} 个：{}", len(failures), failures)
            return 1
        if corrections:
            logger.info(
                "输入哈希变化，已按票 15 写 data_correction_log {} 条（类型 {}，区间 {}~{}）",
                len(corrections),
                args.correction_type,
                args.start,
                args.end,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
