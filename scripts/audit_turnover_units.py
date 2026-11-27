"""换手率单位审计（票 56）：日线 `turnover_rate` 是否还在小数口径上。

只读。判据与盲区说明都在 `quant/data/turnover_audit.py`：
反算流通股本 = amount/(turnover_rate×close)，与标的自身其余年份/年内中位差 ≥30× ⇒ 单位破了；
整只序列都歪（内部无参照）按换手率绝对区间分类成「需要外部锚」，不算通过。

用法：
  .venv/bin/python -m scripts.audit_turnover_units                     # 全库
  .venv/bin/python -m scripts.audit_turnover_units --years 2025 --years 2026 --json logs/x.json

退出码：0 = 无异常；1 = 有异常（>1 行 / 年内离群 / 跨年歪块 / 需外部锚）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from quant.core.config import get_settings
from quant.data.turnover_audit import repair_targets, scan_store, summarize, yearly_summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=get_settings().data_dir)
    parser.add_argument("--years", action="append", type=int, default=None)
    parser.add_argument("--limit", type=int, default=None, help="只扫前 N 个标的-年分区（冒烟）")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()

    stats = scan_store(args.data_dir, years=args.years, limit=args.limit)
    audit = summarize(stats)

    print(f"扫描 {audit.files} 个标的-年分区 / {audit.symbols} 只标的 / {audit.rows:,} 行")
    print(
        f"turnover_rate>1 的行 {audit.rows_over_ceiling:,}｜"
        f"年内 100× 离群行 {audit.rows_within_year_outlier:,}｜"
        f"跨年歪块 {audit.year_blocks_flagged}｜"
        f"整只序列需外部锚 {audit.symbols_needing_external_anchor}"
        f"（另有 {audit.symbols_ambiguous_anchor} 只落在两种口径都可能的光谱段，内部判不了）"
    )

    print("\n按年：")
    print(f"{'year':>6} {'symbols':>8} {'rows':>10} {'>1 行':>8} {'离群行':>8}")
    for row in yearly_summary(stats):
        print(
            f"{row['year']:>6} {row['symbols']:>8} {row['rows']:>10,} "
            f"{row['over_ceiling']:>8,} {row['outlier']:>8,}"
        )

    if audit.samples:
        print("\n最脏的标的-年分区（前 20）：")
        for row in audit.samples:
            print(
                f"  {row['symbol']} {row['year']} 行 {row['rows']:>4} "
                f"换手中位 {row['median_turnover']} max {row['max_turnover']} "
                f">1 行 {row['rows_over_ceiling']} 离群 {row['rows_outlier']} "
                f"反算股本中位 {row['median_shares_yi']} 亿股"
            )
    if audit.flagged:
        print(f"\n跨年对照标出 {len(audit.flagged)} 个年份块（前 20）：")
        for row in audit.flagged[:20]:
            print(
                f"  {row['symbol']} {row['year']} 反算股本 {row['median_shares_yi']} 亿股 "
                f"vs 其余年份 {row['other_years_median_yi']} 亿股（{row['ratio']}×）"
            )

    targets = repair_targets(stats, audit.needs_refetch_symbols)
    print(f"\n需修复标的 {len(targets)} 只（重抓范围 = 库里覆盖的日期区间）")

    if args.json is not None:
        payload = {
            "audit": audit.to_dict(),
            "yearly": yearly_summary(stats),
            "repair_targets": {
                symbol: [start.isoformat(), end.isoformat()]
                for symbol, (start, end) in targets.items()
            },
        }
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(f"报告已落盘 {args.json}")

    return 1 if audit.anomalies else 0


if __name__ == "__main__":
    sys.exit(main())
