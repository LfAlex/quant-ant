"""换手率口径修复（票 56）：阶段 A 离线换算越界行，阶段 B 按主源重抓锚不到的歪块。

默认全部 dry-run，只报数不落盘：

  # 阶段 A：看有多少 >1 的行要换算（不写）
  .venv/bin/python -m scripts.repair_turnover_units
  # 阶段 A：真正写回，并留改前/改后明细
  .venv/bin/python -m scripts.repair_turnover_units --apply --log logs/turnover_repair_a.jsonl
  # 阶段 B：对阶段 A 之后仍判不出/仍自相矛盾的标的按库里区间重抓
  .venv/bin/python -m scripts.repair_turnover_units --refetch --workers 6
  # 阶段 B 单独跑（候选取自审计 JSON，不再重扫全库）；冒烟可加 --symbols
  .venv/bin/python -m scripts.repair_turnover_units \
      --targets logs/turnover_audit.json --refetch --workers 4
  # 只读复核：剩下的跨年歪块到底是单位没修好，还是流通股本真变过——逐日对照主源
  .venv/bin/python -m scripts.repair_turnover_units \
      --targets logs/turnover_audit.json --verify 300
  # 单只重试（对照失败/抽查）
  .venv/bin/python -m scripts.repair_turnover_units --verify 1 --symbols 000671.SZ

退出码：0 = 无需修复且对照无异常；1 = 还有越界行 / 重抓或对照有失败 / 口径未修复 / 有未验证。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.data.turnover_audit import repair_targets, scan_store, summarize
from quant.data.turnover_repair import (
    refetch_symbols,
    repair_fraction_ceiling,
    verify_symbols_units,
)


def _load_targets(path: Path, *, wanted: str | None) -> dict[str, tuple[date, date]]:
    """从既有审计 JSON 取阶段 B 候选，省掉每次重扫全库（13,523,733 行）。"""
    raw = json.loads(path.read_text())["repair_targets"]
    if wanted:
        keep = {item.strip() for item in wanted.split(",") if item.strip()}
        missing = keep - set(raw)
        if missing:
            raise SystemExit(f"这些标的不在候选里：{sorted(missing)}")
        raw = {symbol: block for symbol, block in raw.items() if symbol in keep}
    return {
        symbol: (date.fromisoformat(block[0]), date.fromisoformat(block[1]))
        for symbol, block in raw.items()
    }


def _flagged_symbols(path: Path) -> list[str]:
    """审计 JSON 里被判「跨年歪块」的标的——阶段 B 之后仍要用主源定性的那一批。"""
    audit = json.loads(path.read_text())["audit"]
    if audit.get("year_block_symbols"):
        return list(audit["year_block_symbols"])
    out: list[str] = []
    seen: set[str] = set()
    for item in audit.get("flagged", []):  # 旧审计文件没有该字段，从明细回推
        symbol = item["symbol"]
        if symbol not in seen:
            seen.add(symbol)
            out.append(symbol)
    return out


def _run_verify(data_dir: Path, pool: list[str], limit: int, *, label: str) -> int:
    """把歪块标的逐日对照主源：剩下的歪块是单位没修好，还是流通股本真变过。"""
    symbols = pool if limit >= len(pool) else pool[:limit]
    print(f"主源对照 {len(symbols)} 只（{label}共 {len(pool)} 只）")
    results = verify_symbols_units(data_dir, symbols)
    broken = [item for item in results if item.rows_unit_break]
    failed = [item for item in results if item.error]
    void = [item for item in results if item.verdict == "未验证"]
    same = len(results) - len(broken) - len(failed) - len(void)
    print(
        f"对照结论：与主源同口径 {same}｜口径未修复 {len(broken)}｜"
        f"未验证 {len(void)}｜对照失败 {len(failed)}"
    )
    print(
        f"逐日比对 {sum(item.rows_compared for item in results):,} 行｜"
        f"其中微小差异 {sum(item.rows_minor_diff for item in results):,} 行｜"
        f"最大 store/main 倍数 {max((item.worst_ratio for item in results), default=1.0):.4f}×"
    )
    for item in broken[:20]:
        print(
            f"  未修复 {item.symbol}：{item.rows_unit_break} 行差 ≥30×，"
            f"最大 {item.worst_ratio:.1f}×，样本 {item.breaks[:2]}"
        )
    for item in void[:20]:
        print(f"  未验证 {item.symbol}：库里 {item.rows_stored} 行，主源在该区间无返回")
    for item in failed[:20]:
        print(f"  失败 {item.symbol}：{item.error}")
    if void:
        print("  （未验证不许算成干净：主源没给参照，就不能声称该标的口径已证实）")
    return 1 if broken or failed or void else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=get_settings().data_dir)
    parser.add_argument("--years", action="append", type=int, default=None)
    parser.add_argument("--apply", action="store_true", help="阶段 A：真正写回")
    parser.add_argument("--refetch", action="store_true", help="阶段 B：主源重抓")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=None, help="阶段 B 只重抓前 N 只（冒烟）")
    parser.add_argument("--log", type=Path, default=None, help="阶段 A 改前/改后明细落盘")
    parser.add_argument(
        "--targets", type=Path, default=None, help="阶段 B：候选取自该审计 JSON，跳过阶段 A 与重扫"
    )
    parser.add_argument(
        "--symbols", type=str, default=None, help="阶段 B：只重抓这些标的（逗号分隔，冒烟/重试）"
    )
    parser.add_argument(
        "--verify",
        type=int,
        default=None,
        metavar="N",
        help="只读：把审计 JSON 里的跨年歪块标的逐日对照主源，最多 N 只，不写库",
    )
    args = parser.parse_args()

    if args.verify is not None:
        if args.symbols:
            pool = [item.strip() for item in args.symbols.split(",") if item.strip()]
            label = "指定标的"
        elif args.targets:
            pool = _flagged_symbols(args.targets)
            label = "歪块标的"
        else:
            raise SystemExit("--verify 需要 --targets <审计 JSON> 或 --symbols <逗号标的>")
        # --symbols 是点名，不该再被 --verify 的条数截断
        return _run_verify(
            args.data_dir, pool, len(pool) if args.symbols else args.verify, label=label
        )

    if args.targets:
        targets = _load_targets(args.targets, wanted=args.symbols)
        print(f"阶段 B 候选标的 {len(targets)} 只（取自 {args.targets}，未重扫全库）")
        if not args.refetch:
            print("（未加 --refetch：阶段 B 只列候选，不触网）")
            return 0
        summary = refetch_symbols(
            args.data_dir, targets, workers=args.workers, log_dir=Path("logs")
        )
        print(f"阶段 B：{summary.status_text()}")
        for symbol, reason in list(summary.failures.items())[:20]:
            print(f"  失败 {symbol}：{reason}")
        return 1 if summary.failures else 0

    stage_a = repair_fraction_ceiling(
        args.data_dir, years=args.years, apply=args.apply, log_path=args.log
    )
    print(
        f"阶段 A（越界行 ÷100，{'已写回' if args.apply else 'dry-run'}）：{stage_a.status_text()}"
    )
    for item in stage_a.changes[:10]:
        print(f"  {item['symbol']} {item['year']}：{item['rows']} 行")

    exit_code = 1 if stage_a.rows else 0

    stats = scan_store(args.data_dir, years=args.years)
    audit = summarize(stats)
    targets = repair_targets(stats, audit.needs_refetch_symbols)
    print(
        f"重扫审计：>1 行 {audit.rows_over_ceiling:,}｜"
        f"年内离群 {audit.rows_within_year_outlier:,}｜"
        f"跨年歪块 {audit.year_blocks_flagged}｜需外部锚 {audit.symbols_needing_external_anchor}"
    )
    print(f"阶段 B 候选标的 {len(targets)} 只")

    if not args.refetch:
        print("（未加 --refetch：阶段 B 只列候选，不触网）")
        return exit_code
    symbols = list(targets.items())[: args.limit] if args.limit else list(targets.items())
    summary = refetch_symbols(
        args.data_dir, dict(symbols), workers=args.workers, log_dir=Path("logs")
    )
    print(f"阶段 B：{summary.status_text()}")
    return exit_code if not summary.failures else 1


if __name__ == "__main__":
    sys.exit(main())
