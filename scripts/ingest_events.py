"""除权除息事件入库脚本（双源并集 + 分歧留痕 + 尝试台账，票 58/59）。

`--source auto` 是**并集**，不是「主源有就不问备源」：请求的源全部去抓，同 key 按源优先级定生效值
（`quant/data/events.py::SOURCE_PRIORITY`，与写入顺序无关）；两源数值不一致照部落库，但进可复现的
分歧清单，清单非空时退出码非 0——覆盖不应该是「最后写它的是谁」。单源失败只降级：失败的源与标的
进日志与报告，不静默。

票 59 在千级规模上补的四个洞：

1. **抓过且返回空必须留痕**。每次 标的×源 的尝试都写 `corporate_event_attempt`（含返回 0 条的），
   门禁才能把「两源一致确认无事件」和「压根没抓过」分开——否则 5,250 只零事件标的全被报成待裁决。
2. **封禁不许伪装成单源降级**。`SourceBanned` 走 `status=banned` 并立刻熔断整批：一次封禁 × 几小时
   = 剩下几千只全变单源，而台账上每个 key 都"有 akshare 观测"，门禁三项全绿。
3. **降级不算完成**。进度文件分 `done` / `degraded` 两态，`--resume` 跳过 `done`
   但**重跑 `degraded`** 与未跑标的；降级永久化就是把自己骗成"覆盖完整"。
4. **卡死要有预算，盲区要有名字**。每源每次尝试套 `--fetch-budget-seconds` 硬超时（实测
   baostock `query_dividend_data` 返回 `error_code=0` 后 `rs.next()` 能无限期挂在 socket 上），
   打断后记 `failed` 进熔断计数并作废该源会话；源压根不覆盖的交易所（baostock × 北交所）记
   `not_covered` 而非 `confirm_no_events`——「接口不返回」不能写成「这家公司从不分红」。

用法：
  .venv/bin/python -m scripts.ingest_events --symbols 600519.SH --start 2007-01-01
  .venv/bin/python -m scripts.ingest_events --all --resume --json data/reports/events_ingest.json
  # 全市场分片（每片独立进度与报告，可并行跑）
  .venv/bin/python -m scripts.ingest_events --all --split 1/3 --label sz_main
  .venv/bin/python -m scripts.ingest_events --all --exchange BJ --source akshare
  # 备源逐标的要查 20 个年度，预算给足并单独分片
  .venv/bin/python -m scripts.ingest_events --all --source baostock --split 1/4 --label bs_1 \
      --fetch-budget-seconds 120

退出码：0=干净；1=有源/标的抓取失败；2=存在双源分歧；4=熔断中止（某源整批不可用）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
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
    ATTEMPT_BANNED,
    ATTEMPT_EMPTY,
    ATTEMPT_FAILED,
    ATTEMPT_NOT_COVERED,
    ATTEMPT_OK,
    CONFIRMING_STATUSES,
    SOURCE_PRIORITY,
    EventAttempt,
    EventConflict,
    events_from_frame,
    list_conflicts,
    merge_event_lists,
    record_attempts,
    store_events,
)
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.base import SourceBanned, StalledFetch, fetch_budget

SOURCES = ("akshare", "baostock")
EXIT_FETCH_FAILED = 1
EXIT_CONFLICT = 2
EXIT_ABORTED = 4
DEFAULT_CONSECUTIVE_LIMIT = 25
DEFAULT_FETCH_BUDGET_SECONDS = 60
# 源侧交易所覆盖：不在表里的源按全覆盖处理（akshare 实测覆盖 SH/SZ/BJ）
SOURCE_EXCHANGES: dict[str, frozenset[str]] = {"baostock": frozenset({"SH", "SZ"})}


@dataclass
class SourceHealth:
    """同源连续失败计数（票 59 验收 2）。

    判据是**连续**而不是累计：中间成功一次就说明源恢复了，累计计数会把一天的零星抖动
    也算成整批不可用。达阈值即判定该源整批不可用，调用方必须中止本次回补——继续跑
    只会让剩下的几千只全变成单源，而台账上看起来"每个 key 都有观测"。
    """

    limit: int = DEFAULT_CONSECUTIVE_LIMIT
    consecutive: dict[str, int] = field(default_factory=dict)
    total_failures: dict[str, int] = field(default_factory=dict)
    banned: dict[str, str] = field(default_factory=dict)

    def record(self, source: str, status: str, error: str | None = None) -> str | None:
        """返回熔断原因（None=没到阈值）。"""
        if status == ATTEMPT_BANNED:
            self.banned[source] = error or "SourceBanned"
            return f"{source} 被限流封禁（{error or 'SourceBanned'}）：整批不可用，立刻中止"
        if status in CONFIRMING_STATUSES or status == ATTEMPT_NOT_COVERED:
            self.consecutive[source] = 0
            return None
        self.consecutive[source] = self.consecutive.get(source, 0) + 1
        self.total_failures[source] = self.total_failures.get(source, 0) + 1
        if self.consecutive[source] >= self.limit:
            return (
                f"{source} 连续失败 {self.consecutive[source]} 次（阈值 {self.limit}），"
                f"最后一次错误：{error or '未记录'}"
                "——判定该源整批不可用（限流封禁或接口变更，非瞬时抖动），中止本次回补"
            )
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "consecutive": dict(sorted(self.consecutive.items())),
            "total_failures": dict(sorted(self.total_failures.items())),
            "banned": dict(sorted(self.banned.items())),
        }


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
    attempts: list[EventAttempt] = field(default_factory=list)
    attempt_rows: int = 0
    # 熔断原因：非空时调用方必须中止整批，别把它当"本标的单源"继续跑
    abort: str | None = None

    @property
    def degraded(self) -> bool:
        return bool(self.failures)

    @property
    def blind_spot(self) -> bool:
        """请求的源全部回答「这个标的不归我覆盖」：没有证据，但也不是抓取失败。"""
        return not self.sources and all(
            attempt.status == ATTEMPT_NOT_COVERED for attempt in self.attempts
        )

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
            "attempts": [
                {
                    "source": attempt.source,
                    "status": attempt.status,
                    "event_rows": attempt.event_rows,
                    "duration_ms": attempt.duration_ms,
                    "error": attempt.error,
                }
                for attempt in self.attempts
            ],
            "attempt_rows": self.attempt_rows,
            "abort": self.abort,
        }


class AllSourcesFailed(RuntimeError):
    """请求的源一只都没答上来。单票调用方需要异常，整批调用方需要那张记录。

    只抛字符串的话，调用方为了继续跑就得把 record 丢掉——报告里的「全败 N 只」和熔断计数
    就同时失去样本，于是 211 次连续失败能安静跑完一整夜。
    """

    def __init__(self, record: SymbolIngest) -> None:
        super().__init__(f"{record.symbol} 请求的源全部失败：{record.failures}")
        self.record = record


def _load_progress(path: Path) -> dict[str, list[str]]:
    """进度文件三态：`done` 跳过、`degraded` 重跑、其余=未开始。

    票 58 的进度文件是一个 `done` 集合且无条件 `done.add(symbol)`，那 5 只 akshare 重试 4 次
    仍失败的标的因此被记成已完成，第二轮 `--resume` 再也不会碰它们——单源状态永久化。
    """
    if not path.exists():
        return {"done": [], "degraded": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"done": [], "degraded": []}
    if isinstance(payload, dict):
        return {
            "done": [str(s) for s in payload.get("done", [])],
            "degraded": [str(s) for s in payload.get("degraded", [])],
        }
    # 旧格式（纯 list）不再当已完成：全市场重跑一次比继承"降级即完成"这个谎便宜
    return {"done": [], "degraded": []}


def _save_progress(path: Path, done: set[str], degraded: set[str]) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "done": sorted(done),
        "degraded": sorted(degraded),
        "counts": {"done": len(done), "degraded": len(degraded)},
        "saved_at": date.today().isoformat(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def _attempt(
    symbol: str,
    source: str,
    status: str,
    *,
    start: date,
    end: date,
    event_rows: int = 0,
    duration_ms: int | None = None,
    error: str | None = None,
    batch: str | None = None,
) -> EventAttempt:
    return EventAttempt(
        symbol=symbol,
        source=source,
        status=status,
        start_date=start,
        end_date=end,
        event_rows=event_rows,
        duration_ms=duration_ms,
        error=error,
        batch=batch,
        code_version=code_version(),
    )


def _out_of_scope(source: str, symbol: str) -> str | None:
    """该源连这个交易所都不覆盖时返回原因：是盲区，不是失败。

    baostock 只有 `sh.` / `sz.` 两种代码，北交所 352 只逐只查会得到 352 次「无数据」——
    既不产生证据，又会把连续失败计数器喂满，让熔断把「这个源不覆盖该所」误报成「接口挂了」。
    记 `not_covered` 而不是 `confirm_no_events`：「接口不返回」永远不能写成「这家公司从不分红」。
    """
    allowed = SOURCE_EXCHANGES.get(source)
    if allowed is None:
        return None
    exchange = symbol.rsplit(".", 1)[-1]
    if exchange in allowed:
        return None
    return f"{source} 不覆盖 {exchange}（仅 {'/'.join(sorted(allowed))}）"


def _fetch_by_source(
    symbol: str,
    start: date,
    end: date,
    source: str,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
    batch: str | None = None,
    budget: int = DEFAULT_FETCH_BUDGET_SECONDS,
) -> tuple[dict[str, pd.DataFrame], list[EventAttempt], str | None]:
    """抓该标的的各源事件，返回 (成功的 frame, 逐源尝试台账, 熔断原因)。

    瞬时失败只降级（该源记 `failed`，另一源照常用）；`SourceBanned` **不降级**：它记 `banned`
    并返回熔断原因，调用方必须中止整批——封禁时继续抓只会在黑名单上越陷越深，而票 58 那种
    "本标的降级为单源"的写法会把一次封禁摊成几千只静默单源。

    每源每次尝试都套 `fetch_budget`：baostock 的 `query_dividend_data` 能在 `error_code=0`
    之后把 `rs.next()`  indefinitely 挂在 socket 上，一夜预算会烧在一只票上。卡死记 `failed`
    （进连续失败计数）并作废该源会话，不让下一只票接着挂在同一条死 socket 上。
    """
    wanted = list(SOURCES) if source == "auto" else [source]
    fetchers = {"akshare": ak.fetch_events, "baostock": bs.fetch_events}
    frames: dict[str, pd.DataFrame] = {}
    attempts: list[EventAttempt] = []
    abort: str | None = None

    def _stamp(
        name: str,
        status: str,
        started: float,
        *,
        event_rows: int = 0,
        error: str | None = None,
    ) -> EventAttempt:
        return _attempt(
            symbol,
            name,
            status,
            start=start,
            end=end,
            event_rows=event_rows,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=error,
            batch=batch,
        )

    for name in wanted:
        blind = _out_of_scope(name, symbol)
        if blind:
            attempts.append(_stamp(name, ATTEMPT_NOT_COVERED, time.monotonic(), error=blind))
            logger.info("{} {} 不抓取（源侧盲区）：{}", symbol, name, blind)
            continue
        started = time.monotonic()
        try:
            with fetch_budget(budget):
                frame = fetchers[name](symbol, start, end)
        except SourceBanned as exc:
            attempts.append(
                _stamp(name, ATTEMPT_BANNED, started, error=f"{type(exc).__name__}: {exc}")
            )
            logger.error("{} {} 被限流封禁：{} —— 整批中止，不当作单源降级", symbol, name, exc)
            abort = f"{name} 被限流封禁（{exc}）：整批不可用"
            break
        except StalledFetch as exc:
            attempts.append(
                _stamp(name, ATTEMPT_FAILED, started, error=f"{type(exc).__name__}: {exc}")
            )
            logger.error(
                "{} {} 抓取卡死（{}s 预算用尽）：{} —— 记为失败并作废该源会话，本标的降级为单源",
                symbol,
                name,
                budget,
                exc,
            )
            if name == "baostock":
                bs.logout()
            continue
        except Exception as exc:  # noqa: BLE001 - 单源瞬时失败继续跑另一源
            attempts.append(
                _stamp(name, ATTEMPT_FAILED, started, error=f"{type(exc).__name__}: {exc}")
            )
            logger.warning("{} {} 事件抓取失败，本标的降级为单源：{}", symbol, name, exc)
            continue
        rows = 0 if frame is None else len(frame)
        attempts.append(
            _stamp(name, ATTEMPT_OK if rows else ATTEMPT_EMPTY, started, event_rows=rows)
        )
        frames[name] = frame
    return frames, attempts, abort


def ingest_symbol(
    symbol: str,
    start: date,
    end: date,
    source: str,
    *,
    ak: AkShareAdapter,
    bs: BaostockAdapter,
    dry_run: bool = False,
    batch: str | None = None,
    budget: int = DEFAULT_FETCH_BUDGET_SECONDS,
) -> SymbolIngest:
    """单标的：各源都抓 → 尝试逐条落台账（含空结果）→ 事件落台账 → 由台账重算生效值与分歧。"""
    frames, attempts, abort = _fetch_by_source(
        symbol, start, end, source, ak=ak, bs=bs, batch=batch, budget=budget
    )
    record = SymbolIngest(symbol=symbol, attempts=attempts, abort=abort)
    record.failures = {
        attempt.source: attempt.error or attempt.status
        for attempt in attempts
        if attempt.status in (ATTEMPT_FAILED, ATTEMPT_BANNED)
    }
    if not frames:
        record.sources = []
        # 熔断或全败也先把尝试写进台账：库里得留下「这只票这个源试过、结果是什么」，
        # 否则下一轮只能靠日志猜覆盖到哪。
        if attempts and not dry_run:
            with get_conn() as conn:
                record.attempt_rows = record_attempts(conn, attempts)
        if abort or record.blind_spot:
            return record
        raise AllSourcesFailed(record)
    observations = {name: events_from_frame(frame) for name, frame in frames.items()}
    merged = merge_event_lists(observations)
    record.sources = sorted(frames)
    record.per_source = dict(merged.keys_by_source)
    record.union = merged.union_keys
    record.both_source_keys = merged.both_source_keys
    record.single_source_keys = merged.single_source_keys
    record.same_key_plans = merged.same_key_plans
    record.duplicate_observations = merged.duplicate_observations
    record.conflicts = list(merged.conflicts)
    if dry_run:
        return record
    with get_conn() as conn:
        # 尝试台账先写：**空结果也要留痕**，否则库里无法区分「抓过且空」与「没抓过」。
        record.attempt_rows = record_attempts(conn, attempts)
        if not merged.events:
            return record
        # 落台账的是**每个源的观测**，不是选出来的生效值：只写赢家等于把分歧的另一半丢掉，
        # 台账上的双源新鲜度与分歧清单都会假清白（票 58 实测：000028.SZ 台账只剩 akshare 一行）。
        everything = [event for items in observations.values() for event in items]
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


def summarize(
    records: list[SymbolIngest],
    conflicts: list[EventConflict],
    *,
    universe: int,
    elapsed: float,
    health: SourceHealth,
    aborted: str | None,
    progress: dict[str, Any],
    skipped: int = 0,
) -> dict[str, Any]:
    """汇总：分歧清单、降级明细与只数分桶都是可复现证据，跟着 `code_version` 一起出。

    `conflicts` 是跑完后从台账重算的终态，不是逐票快照：抓取过程中人裁决掉的分歧
    若仍按快照计，退出码会为早已解决的问题报错（票 58 实测 14 项里 3 项跑中已裁决）。
    """
    degraded = [
        {"symbol": record.symbol, **record.failures} for record in records if record.degraded
    ]
    changed_dates = [day for record in records for day in record.changed_dates]
    # 只数分桶：票 59 要的是"5,250 只零事件里有多少被两源一致确认"这种可核对的数，
    # 不是"完成"两个字。
    both_ok = [r for r in records if len(r.sources) > 1]
    single_ok = [r for r in records if len(r.sources) == 1]
    per_single: dict[str, int] = {}
    for record in single_ok:
        for source in record.sources:
            per_single[source] = per_single.get(source, 0) + 1
    empty_both = [r for r in records if r.union == 0 and len(r.sources) > 1 and not r.degraded]
    statuses: dict[str, dict[str, int]] = {}
    for record in records:
        for attempt in record.attempts:
            bucket = statuses.setdefault(attempt.source, {})
            bucket[attempt.status] = bucket.get(attempt.status, 0) + 1
    return {
        "code_version": code_version(),
        "source_priority": list(SOURCE_PRIORITY),
        "universe": universe,
        "symbols": len(records),
        # `--resume` 轮里「本轮没跑」和「上轮已完成所以跳过」是两件事：把两者混成一个数，
        # 一份 25 只的熔断残局就会被读成"1,946 只从没抓过"。
        "skipped_done": skipped,
        "not_attempted": universe - len(records) - skipped,
        "elapsed_seconds": round(elapsed, 1),
        "seconds_per_symbol": round(elapsed / len(records), 2) if records else None,
        # ---- 只数分桶（验收 4）----
        "dual_source_ok": len(both_ok),
        "single_source_ok": len(single_ok),
        "single_source_by_source": dict(sorted(per_single.items())),
        "all_sources_failed": sum(1 for r in records if not r.sources and not r.blind_spot),
        # 源侧盲区单列：它既不是"抓到了空"也不是"抓失败"，混进全败会让熔断误报
        "source_not_covered": sum(1 for r in records if r.blind_spot),
        "both_empty": len(empty_both),
        "with_events": sum(1 for r in records if r.union),
        "attempt_rows": sum(r.attempt_rows for r in records),
        "attempt_status_by_source": {
            source: dict(sorted(bucket.items())) for source, bucket in sorted(statuses.items())
        },
        # ---- 事件量 ----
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
        # 进度三态：done 已跳过、degraded 下轮重跑、其余未开始
        "progress_counts": progress.get("counts", {}),
        "degraded_symbols": progress.get("degraded", []),
        "source_health": health.to_dict(),
        "aborted": aborted,
    }


def exit_code(summary: dict[str, Any], hard_failures: int) -> int:
    code = 0
    if summary["degraded_sources"] or hard_failures:
        code |= EXIT_FETCH_FAILED
    if summary["conflict_count"]:
        code |= EXIT_CONFLICT
    if summary["aborted"]:
        code |= EXIT_ABORTED
    return code


def _report_lines(summary: dict[str, Any]) -> list[str]:
    """把分桶与变更打成几行人能核对的日志（报告 JSON 里是全量，这里是要点）。"""
    return [
        "只数分桶：双源成功 {} / 单源成功 {}（{}）/ 全败 {} / 源不覆盖 {} / 双源皆空 {} "
        "/ 有事件 {}".format(
            summary["dual_source_ok"],
            summary["single_source_ok"],
            summary["single_source_by_source"],
            summary["all_sources_failed"],
            summary["source_not_covered"],
            summary["both_empty"],
            summary["with_events"],
        ),
        "尝试台账状态：{}".format(summary["attempt_status_by_source"]),
        "事件量：并集 {} 条，落库 {} 条；同日多笔合成 {} 次、丢弃重复披露 {} 行；"
        "双源都有 key {} 个、单源 key {} 个".format(
            summary["union_events"],
            summary["written"],
            summary["same_key_plans"],
            summary["duplicate_observations"],
            summary["both_source_keys"],
            summary["single_source_keys"],
        ),
        "生效值变更：{} 只标的共 {} 个 key（重算区间 {} ~ {}）".format(
            summary["changed_symbols"],
            summary["changed_keys"],
            summary["recompute_from"] or "无变更",
            summary["recompute_to"] or "无变更",
        ),
        "分歧 {} 项（{} 只），源降级 {} 只，进度三态 {}".format(
            summary["conflict_count"],
            summary["symbols_with_conflicts"],
            len(summary["degraded_sources"]),
            summary["progress_counts"],
        ),
    ]


def select_universe(
    args: argparse.Namespace,
) -> list[str]:
    """宇宙选择：全市场 / 指定标的，再按交易所、板块与 `--split i/n` 分片。"""
    if args.all:
        clauses: list[str] = []
        params: list[Any] = []
        if args.exchange:
            clauses.append("exchange = %s")
            params.append(args.exchange)
        if args.board:
            clauses.append("board = %s")
            params.append(args.board)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(f"SELECT symbol FROM stock{where} ORDER BY symbol", params)  # noqa: S608
            symbols = [str(row[0]) for row in cur.fetchall()]
    else:
        symbols = list(args.symbols or [])
    if args.split:
        index, parts = (int(part) for part in args.split.split("/", 1))
        if not 1 <= index <= parts:
            raise ValueError(f"--split 需要 1<=i<=n，收到 {args.split}")
        # 按序号取模分片：每只标的恒定落在同一片里，中断续跑与并行都不会互相踩
        symbols = [symbol for i, symbol in enumerate(symbols) if i % parts == index - 1]
    if args.limit:
        symbols = symbols[: args.limit]
    return symbols


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    group.add_argument("--all", action="store_true", help="全市场（从 stock 表读取）")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--source", choices=["auto", *SOURCES], default="auto")
    parser.add_argument("--exchange", choices=["SH", "SZ", "BJ"], default=None, help="按交易所分片")
    parser.add_argument("--board", default=None, help="按板块分片（主板/创业板/科创板/北交所）")
    parser.add_argument("--split", default=None, help="按序号取模分片，形如 2/5")
    parser.add_argument("--label", default=None, help="分片名，用于进度与报告文件名")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=DEFAULT_CONSECUTIVE_LIMIT,
        help="同源连续失败达此值判定整批不可用并中止（票 59 验收 2）",
    )
    parser.add_argument(
        "--fetch-budget-seconds",
        type=int,
        default=DEFAULT_FETCH_BUDGET_SECONDS,
        help="单标的单源的硬超时；卡死的 socket 记为失败并进熔断计数（0=不限制）",
    )
    parser.add_argument("--data-dir", default=None, help="进度/报告根目录（默认取配置 data_dir）")
    parser.add_argument("--progress", type=Path, default=None)
    parser.add_argument("--json", type=Path, default=None, help="分歧与降级清单输出路径")
    args = parser.parse_args(argv)
    setup_logger()

    root = Path(args.data_dir or get_settings().data_dir)
    label = args.label or (args.exchange or "") + (f"_{args.board}" if args.board else "") or "all"
    progress_path = args.progress or (root / f"events_{label}_progress.json")
    report_path = args.json or (root / "reports" / f"events_{label}.json")

    symbols = select_universe(args)
    if not symbols:
        logger.error("宇宙为空：检查 --exchange/--board/--split 组合")
        return 1

    state = _load_progress(progress_path) if args.resume else {"done": [], "degraded": []}
    done = set(state["done"])
    # --resume 重跑 degraded：降级标的库里只有单源观测，跳过它就是把单源状态写成"已完成"
    rerun = set(state["degraded"])
    pending = [symbol for symbol in symbols if symbol not in done or symbol in rerun]
    logger.info(
        "分片 {}：宇宙 {} 只，已完成 {} 只，本轮待跑 {} 只（含降级重跑 {} 只）",
        label,
        len(symbols),
        len(done & set(symbols)),
        len(pending),
        len(rerun & set(symbols)),
    )

    ak = AkShareAdapter()
    bs = BaostockAdapter()
    health = SourceHealth(limit=args.max_consecutive_failures)
    records: list[SymbolIngest] = []
    failed = 0
    aborted: str | None = None
    started = time.monotonic()
    try:
        for index, symbol in enumerate(pending, start=1):
            try:
                record = ingest_symbol(
                    symbol,
                    args.start,
                    args.end,
                    args.source,
                    ak=ak,
                    bs=bs,
                    dry_run=args.dry_run,
                    batch=label,
                    budget=args.fetch_budget_seconds,
                )
            except AllSourcesFailed as exc:
                # 全败必须带着这张记录走后面的公共路径：吞掉它就等于既不上报「全败 N 只」，
                # 也不给熔断计数——单源模式下每只失败票都在这里被丢，实测 211 次失败
                # 一次都没触发熔断。
                record = exc.record
                failed += 1
                logger.error("[{}/{}] {} 事件失败：{}", index, len(pending), symbol, exc)
            except Exception as exc:  # noqa: BLE001 - 单票失败继续，但不得记成已完成
                failed += 1
                done.discard(symbol)
                logger.error("[{}/{}] {} 事件失败：{}", index, len(pending), symbol, exc)
                if index % 20 == 0:
                    _save_progress(progress_path, done, set())
                continue
            records.append(record)
            for attempt in record.attempts:
                reason = health.record(attempt.source, attempt.status, attempt.error)
                if reason:
                    aborted = reason
                    break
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
            if record.degraded:
                done.discard(symbol)
            else:
                done.add(symbol)
            logger.info(
                "[{}/{}] {} 并集 {} 条 / 落库 {} 条（源 {}{}）",
                index,
                len(pending),
                symbol,
                record.union,
                record.written,
                "/".join(record.sources) or "无",
                f"，降级 {record.failures}" if record.failures else "",
            )
            if index % 20 == 0:
                degraded_now = {r.symbol for r in records if r.degraded}
                _save_progress(progress_path, done, degraded_now)
            if aborted:
                logger.error("熔断：{}", aborted)
                break
    finally:
        bs.logout()

    degraded_set = {r.symbol for r in records if r.degraded}
    if args.resume:
        # 上一轮的降级标的若这轮跑成功了，要从 degraded 里摘掉
        degraded_set |= (rerun - done) & set(state["degraded"])
        degraded_set -= {r.symbol for r in records if not r.degraded}
    if aborted and records:
        # 熔断那一票只写了尝试台账，没跑完判定：留在未开始态，下一轮重跑
        last = records[-1].symbol
        done.discard(last)
        degraded_set.discard(last)
    progress: dict[str, Any] = {"counts": {}}
    if not args.dry_run:
        progress = _save_progress(progress_path, done, degraded_set)

    with get_conn() as conn:
        final_conflicts = list_conflicts(conn, symbols=symbols)
    if len(final_conflicts) != sum(len(record.conflicts) for record in records):
        logger.warning(
            "分歧清单以终态重算：抓取过程中 {} 项 → 现在 {} 项（跑中被裁决/新增的都已反映）",
            sum(len(record.conflicts) for record in records),
            len(final_conflicts),
        )
    summary = summarize(
        records,
        final_conflicts,
        universe=len(symbols),
        elapsed=time.monotonic() - started,
        health=health,
        aborted=aborted,
        progress=progress,
        skipped=len(symbols) - len(pending),
    )
    logger.info(
        "完成：分片 {} 本轮跑 {} 只（宇宙 {} 只，未跑 {} 只），尝试台账 {} 行，"
        "耗时 {} 秒（{} 秒/只）",
        label,
        summary["symbols"],
        summary["universe"],
        summary["not_attempted"],
        summary["attempt_rows"],
        summary["elapsed_seconds"],
        summary["seconds_per_symbol"],
    )
    # 只数分桶打全：票面要的是可核对的数，"完成"两个字不算证据
    for line in _report_lines(summary):
        logger.info(line)
    if aborted:
        logger.error("熔断中止：{}", aborted)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    logger.info("清单已写入 {}", report_path)
    return exit_code(summary, failed)


if __name__ == "__main__":
    sys.exit(main())
