"""除权除息事件入库脚本（双源并集 + 分歧留痕，票 58）。

`--source auto` 是**并集**，不是「主源有就不问备源」：请求的源全部去抓，同 key 按源优先级定生效值
（`quant/data/events.py::SOURCE_PRIORITY`，与写入顺序无关）；两源数值不一致照部落库，但进可复现的
分歧清单，清单非空时退出码非 0——覆盖不应该是「最后写它的是谁」。单源失败只降级：失败的源与标的
进日志与报告，不静默。

用法：
  .venv/bin/python -m scripts.ingest_events --symbols 600519.SH --start 2007-01-01
  .venv/bin/python -m scripts.ingest_events --all --resume --json data/reports/events_ingest.json

退出码：0=干净；1=有源/标的抓取失败；2=存在双源分歧；3=两者都有。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.events import (
    SOURCE_PRIORITY,
    EventConflict,
    events_from_frame,
    list_conflicts,
    merge_event_lists,
    store_events,
)
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter

SOURCES = ("akshare", "baostock")
PROGRESS_NAME = "events_progress.json"
EXIT_FETCH_FAILED = 1
EXIT_CONFLICT = 2


@dataclass
class SymbolIngest:
    """单标的的双源事件入库结果。"""

    symbol: str
    sources: list[str] = field(default_factory=list)
    per_source: dict[str, int] = field(default_factory=dict)
    union: int = 0
    written: int = 0
    changed_keys: int = 0
    changed_dates: list[date] = field(default_factory=list)
    both_source_keys: int = 0
    single_source_keys: int = 0
    same_key_plans: int = 0
    duplicate_observations: int = 0
    conflicts: list[EventConflict] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "sources": self.sources,
            "per_source": self.per_source,
            "union": self.union,
            "written": self.written,
            "changed_keys": self.changed_keys,
            "changed_dates": [day.isoformat() for day in self.changed_dates],
            "both_source_keys": self.both_source_keys,
            "single_source_keys": self.single_source_keys,
            "same_key_plans": self.same_key_plans,
            "duplicate_observations": self.duplicate_observations,
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "failures": self.failures,
        }


def _load_progress(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return set(payload) if isinstance(payload, list) else set()


def _save_progress(path: Path, done: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(done), ensure_ascii=False, indent=2), encoding="utf-8")


def _fetch_by_source(
    symbol: str,
    start: date,
    end: date,
    source: str,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """抓该标的的各源事件，返回 (成功的 frame, 失败原因)。单源抛错只降级，不吞。"""
    wanted = list(SOURCES) if source == "auto" else [source]
    fetchers = {"akshare": ak.fetch_events, "baostock": bs.fetch_events}
    frames: dict[str, pd.DataFrame] = {}
    failures: dict[str, str] = {}
    for name in wanted:
        try:
            frames[name] = fetchers[name](symbol, start, end)
        except Exception as exc:  # noqa: BLE001 - 单源失败继续跑另一源
            failures[name] = f"{type(exc).__name__}: {exc}"
            logger.warning("{} {} 事件抓取失败，本标的降级为单源：{}", symbol, name, exc)
    return frames, failures


def ingest_symbol(
    symbol: str,
    start: date,
    end: date,
    source: str,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
    dry_run: bool = False,
) -> SymbolIngest:
    """单标的：各源都抓 → 逐源观测全落台账 → 由台账重算生效值与分歧。"""
    frames, failures = _fetch_by_source(symbol, start, end, source, ak=ak, bs=bs)
    if not frames:
        raise RuntimeError(f"{symbol} 请求的源全部失败：{failures}")
    observations = {name: events_from_frame(frame) for name, frame in frames.items()}
    merged = merge_event_lists(observations)
    record = SymbolIngest(
        symbol=symbol,
        sources=sorted(frames),
        per_source=dict(merged.keys_by_source),
        union=merged.union_keys,
        both_source_keys=merged.both_source_keys,
        single_source_keys=merged.single_source_keys,
        same_key_plans=merged.same_key_plans,
        duplicate_observations=merged.duplicate_observations,
        conflicts=list(merged.conflicts),
        failures=failures,
    )
    if dry_run or not merged.events:
        return record
    # 落台账的是**每个源的观测**，不是选出来的生效值：只写赢家等于把分歧的另一半丢掉，
    # 台账上的双源新鲜度与分歧清单都会假清白（票 58 实测：000028.SZ 台账只剩 akshare 一行）。
    everything = [event for items in observations.values() for event in items]
    with get_conn() as conn:
        result = store_events(conn, everything)
        record.written = result.written
        record.changed_dates = list(result.changed_dates_by_symbol.get(symbol, []))
        record.changed_keys = sum(len(dates) for dates in result.changed_dates_by_symbol.values())
        if record.changed_dates:
            # 变更日期要打出来：重算区间由它定，只留个数字等于让下一个人重新猜
            logger.warning(
                "{} 生效事件变更 {} 个除息日：{}",
                symbol,
                len(record.changed_dates),
                ", ".join(day.isoformat() for day in record.changed_dates),
            )
        # 分歧以台账重算出的那份为准：它可复现，也是门禁与裁决要读的那一份
        record.conflicts = list(result.conflicts)
    return record


def summarize(records: list[SymbolIngest], conflicts: list[EventConflict]) -> dict[str, Any]:
    """汇总：分歧清单与降级明细都是可复现证据，跟着 `code_version` 一起出。

    `conflicts` 是跑完后从台账重算的终态，不是逐票快照：抓取过程中人裁决掉的分歧
    若仍按快照计，退出码会为早已解决的问题报错（票 58 实测 14 项里 3 项跑中已裁决）。
    """
    degraded = [
        {"symbol": record.symbol, **record.failures} for record in records if record.failures
    ]
    changed_dates = [day for record in records for day in record.changed_dates]
    return {
        "code_version": code_version(),
        "source_priority": list(SOURCE_PRIORITY),
        "symbols": len(records),
        "union_events": sum(record.union for record in records),
        "written": sum(record.written for record in records),
        "changed_keys": sum(record.changed_keys for record in records),
        "changed_symbols": sum(1 for record in records if record.changed_dates),
        # 生效事件变更的最早除息日：qfq 因子从这天起与旧序列分岔，重算区间下界
        "recompute_from": min(changed_dates).isoformat() if changed_dates else None,
        "both_source_keys": sum(record.both_source_keys for record in records),
        "single_source_keys": sum(record.single_source_keys for record in records),
        "same_key_plans": sum(record.same_key_plans for record in records),
        # 重复披露不是第二笔方案：被丢弃的行数要留痕，否则求和规则看起来像在凭空加钱
        "duplicate_observations": sum(record.duplicate_observations for record in records),
        "recompute_to": max(changed_dates).isoformat() if changed_dates else None,
        "changed_by_symbol": {
            record.symbol: [day.isoformat() for day in record.changed_dates]
            for record in records
            if record.changed_dates
        },
        "conflict_count": len(conflicts),
        "symbols_with_conflicts": len({conflict.symbol for conflict in conflicts}),
        "conflicts": [conflict.to_dict() for conflict in conflicts],
        "degraded_sources": degraded,
    }


def exit_code(summary: dict[str, Any], hard_failures: int) -> int:
    code = 0
    if summary["degraded_sources"] or hard_failures:
        code |= EXIT_FETCH_FAILED
    if summary["conflict_count"]:
        code |= EXIT_CONFLICT
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    group.add_argument("--all", action="store_true", help="全市场（从 stock 表读取）")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--source", choices=["auto", *SOURCES], default="auto")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--data-dir", default=None, help="进度/报告根目录（默认取配置 data_dir）")
    parser.add_argument("--progress", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None, help="分歧与降级清单输出路径")
    args = parser.parse_args(argv)
    setup_logger()

    root = Path(args.data_dir or get_settings().data_dir)
    progress_path = args.progress or (root / PROGRESS_NAME)

    if args.all:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol FROM stock ORDER BY symbol")
            symbols = [str(row[0]) for row in cur.fetchall()]
    else:
        symbols = list(args.symbols or [])
    if args.limit:
        symbols = symbols[: args.limit]

    done = _load_progress(progress_path) if args.resume else set()
    ak = AkShareAdapter()
    bs = BaostockAdapter()
    records: list[SymbolIngest] = []
    failed = 0
    try:
        for index, symbol in enumerate(symbols, start=1):
            if symbol in done:
                continue
            try:
                record = ingest_symbol(
                    symbol,
                    args.start,
                    args.end,
                    args.source,
                    ak=ak,
                    bs=bs,
                    dry_run=args.dry_run,
                )
            except Exception as exc:  # noqa: BLE001 - 单票失败继续
                failed += 1
                logger.error("[{}/{}] {} 事件失败：{}", index, len(symbols), symbol, exc)
                continue
            records.append(record)
            for conflict in record.conflicts:
                logger.warning(
                    "双源分歧 {} {} {} {}：{}（生效 {} 取自 {}）",
                    conflict.symbol,
                    conflict.ex_date,
                    conflict.event_type,
                    conflict.field,
                    conflict.observed,
                    conflict.effective_value,
                    conflict.effective_source,
                )
            done.add(symbol)
            logger.info(
                "[{}/{}] {} 并集 {} 条 / 落库 {} 条（源 {}{}）",
                index,
                len(symbols),
                symbol,
                record.union,
                record.written,
                "/".join(record.sources),
                f"，降级 {record.failures}" if record.failures else "",
            )
            if index % 20 == 0:
                _save_progress(progress_path, done)
    finally:
        bs.logout()
        if not args.dry_run:
            _save_progress(progress_path, done)

    with get_conn() as conn:
        final_conflicts = list_conflicts(conn, symbols=symbols)
    if len(final_conflicts) != sum(len(record.conflicts) for record in records):
        logger.warning(
            "分歧清单以终态重算：抓取过程中 {} 项 → 现在 {} 项（跑中被裁决/新增的都已反映）",
            sum(len(record.conflicts) for record in records),
            len(final_conflicts),
        )
    summary = summarize(records, final_conflicts)
    logger.info(
        "完成：{} 只标的，并集 {} 条，落库 {} 条，{} 只标的共 {} 个 key 变更（重算区间 {} ~ {}），"
        "同日多笔合成 {} 次、丢弃重复披露 {} 行，双源都有 key {} 个、单源 key {} 个，"
        "分歧 {} 项（{} 只），源降级 {} 只，全败 {} 只",
        summary["symbols"],
        summary["union_events"],
        summary["written"],
        summary["changed_symbols"],
        summary["changed_keys"],
        summary["recompute_from"] or "无变更",
        summary["recompute_to"] or "无变更",
        summary["same_key_plans"],
        summary["duplicate_observations"],
        summary["both_source_keys"],
        summary["single_source_keys"],
        summary["conflict_count"],
        summary["symbols_with_conflicts"],
        len(summary["degraded_sources"]),
        failed,
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        logger.info("清单已写入 {}", args.json)
    return exit_code(summary, failed)


if __name__ == "__main__":
    sys.exit(main())
