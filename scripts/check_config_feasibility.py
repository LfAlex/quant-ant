"""出厂/入库配置的阈值可满足性体检（票 53）：逐个实测「硬过滤 + 因子阈值」还剩几只。

只读，不落库。三种 0 分得很清楚：
`threshold_infeasible`（阈值组合全市场无交集 ⇒ 配置写死，必须改）、
`data_unavailable` / `not_measured`（没数据，判不了 ⇒ 不能算体检通过）、
`market_state`（全市场可满足，只是当日候选与之无交集 ⇒ 行情/收窄，允许空榜）。

用法：
  .venv/bin/python -m scripts.check_config_feasibility                       # 同名最新 active
  .venv/bin/python -m scripts.check_config_feasibility --factory --date 2026-10-30
  .venv/bin/python -m scripts.check_config_feasibility --name 机构抱团 --json /tmp/feas.json

退出码：0 = 全部可出榜或仅市场状态；1 = 有配置阈值不可满足；2 = 有配置没测成（缺数据）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from quant.core.db import get_conn
from quant.pipeline.feasibility import FeasibilityChecker, latest_trade_date
from quant.strategy.factory import factory_configs
from quant.strategy.feasibility import (
    VERDICT_DATA,
    VERDICT_NOT_MEASURED,
    FeasibilityReport,
    sweep_threshold_feasibility,
)
from quant.strategy.store import list_strategies


def latest_active_per_name(conn: Any) -> list[Any]:
    """同名只取最新 active 版本——与主链路出榜口径一致（票 51 不一致 2）。"""
    stored: dict[str, Any] = {}
    for item in list_strategies(conn, status="active"):
        current = stored.get(item.name)
        if current is None or item.version > current.version:
            stored[item.name] = item
    return [stored[name] for name in sorted(stored)]


def report_line(label: str, report: FeasibilityReport) -> str:
    return (
        f"[{label}] {report.verdict}｜宇宙 {report.universe} → 候选 {report.candidates} "
        f"→ 阈值后 {report.final}｜全市场阈值交集 {report.market_intersection}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--factory", action="store_true", help="体检源码里的出厂配置")
    parser.add_argument("--name", default=None, help="只看某个配置（按名称）")
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="把阈值摊成分位数组合，实测哪种组合能让候选 > 0（配合 --name）",
    )
    parser.add_argument("--sweep-top", type=int, default=25)
    parser.add_argument("--json", type=Path, default=None, help="把报告落盘")
    args = parser.parse_args()

    with get_conn() as conn:
        td = args.date or latest_trade_date(conn)
        checker = FeasibilityChecker(conn)
        targets: list[tuple[str, Any]] = []
        if args.factory:
            for config in factory_configs():
                if args.name and config.name != args.name:
                    continue
                targets.append((f"{config.name}(出厂)", config))
        else:
            active = latest_active_per_name(conn)
            if args.name:
                active = [item for item in active if item.name == args.name]
            targets = [
                (f"{item.name}#{item.strategy_id} v{item.version}", item.config) for item in active
            ]

        if not targets:
            print("没有匹配的配置（--name / --factory 用对了吗？）", file=sys.stderr)
            return 1

        if args.sweep:
            if len(targets) != 1:
                print("--sweep 需要 --name 指定唯一配置", file=sys.stderr)
                return 1
            label, config = targets[0]
            data = checker.inputs(config, td)
            if data.blocker is not None:
                print(f"{label} 无法体检：{data.blocker}（未测量 ≠ 通过）", file=sys.stderr)
                return 2
            rows = sweep_threshold_feasibility(
                config, data.meta_day, data.factor_day, top=args.sweep_top
            )
            print(f"阈值可达性扫描 {label}｜基准日 {td}｜全市场截面 {data.meta_day.shape[0]} 只")
            for row in rows:
                print(f"  候选 {row['pool']:>5} / 全市场 {row['market']:>5}  {row['constraints']}")
            return 0 if any(row["pool"] for row in rows) else 1

        print(f"基准日 {td}，体检 {len(targets)} 个配置")
        reports: dict[str, dict[str, Any]] = {}
        code = 0
        for label, config in targets:
            report = checker.check(config, td)
            reports[label] = report.to_dict()
            print()
            print(report_line(label, report))
            print(report.describe())
            if report.infeasible:
                code = max(code, 1)
            elif report.verdict in {VERDICT_NOT_MEASURED, VERDICT_DATA}:
                code = max(code, 2)

    if args.json is not None:
        args.json.write_text(
            json.dumps(
                {"trade_date": td.isoformat(), "reports": reports}, ensure_ascii=False, indent=2
            ),
            encoding="utf-8",
        )
        print(f"\n报告已落盘 {args.json}")

    summary: dict[str, int] = {}
    for report in reports.values():
        summary[report["verdict"]] = summary.get(report["verdict"], 0) + 1
    print(f"\n汇总：{summary}（退出码 {code}）")
    if code == 1:
        print("存在 threshold_infeasible：阈值组合在全市场无交集 ⇒ 改到可达区间并另存新版本")
    elif code == 2:
        print("存在未测量/不可判定：不能算体检通过，先补数据")
    return code


if __name__ == "__main__":
    sys.exit(main())
