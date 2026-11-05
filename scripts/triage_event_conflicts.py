"""双源分歧按影响分级，高影响的用第三源（巨潮）裁决（票 59 验收 5）。

门禁里的 `events_conflicts` 只回答「有没有分歧」；全市场回补后分歧会到几百条，逐条人肉裁决
不现实。这里的规则是**按影响分级**：把两源的取值各自换算成调整系数，取两者之间的断点幅度，
除以除息前收盘价——

- 断点 ≥ 阈值（默认 1% 前收盘）：能真正扭曲 qfq 序列，必须第三源裁决；
- 断点 < 阈值：留档可见、不阻塞；
- 断点**算不出来**（没有日线、除息日前没有 bar、配股字段单值不成系数）：按高风险走——
  判不出影响不等于影响小。

第三源只用巨潮的分红方案接口（`stock_dividend_cninfo`，不引入常驻第三供应商），口径是**每 10
股**派息/送股/转增，换算成每股要除以 10；`除权日` 与事件日期对齐才算证据。巨潮的值必须与两源
之一**在容差内一致**才可裁决（`--apply` 才落 `corporate_event_ruling`）；两源都不等于巨潮时，
那是三个口径互斥，交给人，不由脚本挑一个数字写进库。配股（price/ratio）巨潮表里没有列，
`no_third_value` 报出来等人工。

  .venv/bin/python -m scripts.triage_event_conflicts                    # 只分级、只出报告
  .venv/bin/python -m scripts.triage_event_conflicts --sample-keys 40    # 高影响 key 等距抽样探测
  .venv/bin/python -m scripts.triage_event_conflicts --apply             # 第三源一致的落裁决

退出码：0=没有待裁决的高影响分歧；1=有（需要第三源答案或人工）。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.adjust import CorporateEvent
from quant.data.events import (
    AMOUNT_TOLERANCE,
    IMPACT_BLOCKING_RATIO,
    RULING_EFFECTIVE_VALUE,
    TIER_HIGH,
    EventConflict,
    EventRuling,
    conflict_impact,
    conflict_tier,
    list_conflicts,
    load_source_observations,
    store_ruling,
)
from quant.data.ingestion.base import (
    RateLimiter,
    SourceBanned,
    StalledFetch,
    call_with_backoff,
    fetch_budget,
)
from quant.data.store import last_close_before

THIRD_SOURCE = "cninfo"
EventKey = tuple[str, date, str]
# 巨潮分红方案的列名。列值是每 10 股口径，换算每股要除以 10。
_CNINFO_CASH_COLUMN = "派息比例"
_CNINFO_SEND_COLUMN = "送股比例"
_CNINFO_TRANSFER_COLUMN = "转增比例"
_CNINFO_DATE_COLUMN = "除权日"
_PER_TEN_SHARES = 10.0
# 这些状态都说明高影响分歧还没结案
UNRESOLVED_STATES = (
    "third_disagrees",
    "no_third_value",
    "mixed_winners",
    "fetch_failed",
    "no_ledger_row",
    "third_agrees_both",
)


@dataclass(frozen=True)
class GradedConflict:
    """一条分歧 + 它的 qfq 断点影响与分级结论。"""

    conflict: EventConflict
    close_before_ex: float | None
    impact: float | None
    tier: str

    @property
    def key(self) -> EventKey:
        return self.conflict.key

    @property
    def observed_values(self) -> list[float]:
        return [float(value) for value in self.conflict.observed.values() if value is not None]

    @property
    def abs_diff(self) -> float | None:
        values = self.observed_values
        return max(values) - min(values) if len(values) >= 2 else None

    def to_dict(self) -> dict[str, Any]:
        item = self.conflict.to_dict()
        item.update(
            {
                "close_before_ex": self.close_before_ex,
                "impact": self.impact,
                "tier": self.tier,
                "abs_diff": self.abs_diff,
            }
        )
        return item


def grade_conflicts(
    conn: Connection,
    data_dir: Path | str,
    *,
    threshold: float = IMPACT_BLOCKING_RATIO,
    symbols: list[str] | None = None,
) -> list[GradedConflict]:
    """从台账重算未裁决分歧，逐条算断点并分级。已裁决的不进来——那是结案记录。"""
    conflicts = [
        item
        for item in list_conflicts(conn, symbols=symbols, include_adjudicated=True)
        if not item.adjudicated
    ]
    root = Path(data_dir)
    cache: dict[str, pd.DataFrame | None] = {}
    graded: list[GradedConflict] = []
    for item in conflicts:
        close = last_close_before(root, item.symbol, item.ex_date, cache)
        impact = conflict_impact(item, close)
        graded.append(
            GradedConflict(
                conflict=item,
                close_before_ex=close,
                impact=impact,
                tier=conflict_tier(impact, threshold),
            )
        )
    return graded


def _percentiles(values: list[float], cuts: tuple[int, ...] = (50, 90)) -> dict[str, float]:
    if not values:
        return {}
    if len(values) == 1:
        return {f"p{cut}": values[0] for cut in cuts}
    marks = statistics.quantiles(sorted(values), n=100, method="inclusive")
    return {f"p{cut}": float(marks[cut - 1]) for cut in cuts}


def distribution(graded: list[GradedConflict]) -> dict[str, dict[str, Any]]:
    """按字段的金额分布。差价量级与「占前收盘比例」分开看：派息差 0.05 元在 3 元的票上是
    1.7%、在 60 元的票上是 0.08%，只看元会把两类混成一堆。"""
    out: dict[str, dict[str, Any]] = {}
    for field_name in dict.fromkeys(item.conflict.field for item in graded):
        items = [item for item in graded if item.conflict.field == field_name]
        diffs = [item.abs_diff for item in items if item.abs_diff is not None]
        impacts = [item.impact for item in items if item.impact is not None]
        out[field_name] = {
            "conflicts": len(items),
            "abs_diff_min": min(diffs) if diffs else None,
            "abs_diff_max": max(diffs) if diffs else None,
            **{f"abs_diff_{key}": value for key, value in _percentiles(diffs).items()},
            "impact_unmeasurable": len(items) - len(impacts),
            "impact_max": max(impacts) if impacts else None,
            **{f"impact_{key}": value for key, value in _percentiles(impacts).items()},
        }
    return out


def _code6(symbol: str) -> str:
    return str(symbol).split(".")[0]


def cninfo_frame(symbol: str, *, budget: int) -> pd.DataFrame:
    """巨潮分红方案原表（每 10 股口径）。"""
    import akshare as ak

    with fetch_budget(budget):
        return call_with_backoff(ak.stock_dividend_cninfo, symbol=_code6(symbol))


def _cninfo_column(field: str, event_type: str) -> str | None:
    """本系统字段 → 巨潮列名。送股与转增都是 `share_ratio`，按事件类型分流；配股没有列。"""
    if field == "cash_per_share":
        return _CNINFO_CASH_COLUMN
    if field == "share_ratio":
        return _CNINFO_TRANSFER_COLUMN if event_type == "transfer" else _CNINFO_SEND_COLUMN
    return None


def third_value(
    frame: pd.DataFrame | None, ex_date: date, field: str, event_type: str
) -> float | None:
    """巨潮在该除权日、该事件类型上的每股值；无对应行、无该列或该列为空返回 None。"""
    if frame is None or frame.empty or _CNINFO_DATE_COLUMN not in frame.columns:
        return None
    column = _cninfo_column(field, event_type)
    if column is None or column not in frame.columns:
        return None
    days = pd.to_datetime(frame[_CNINFO_DATE_COLUMN], errors="coerce").dt.date
    values = pd.to_numeric(frame[days == ex_date][column], errors="coerce").dropna()
    if values.empty:
        return None
    return float(values.iloc[0]) / _PER_TEN_SHARES


def _agreed_source(observed: dict[str, float | None], value: float) -> list[str]:
    return [
        source
        for source, item in observed.items()
        if item is not None and abs(float(item) - value) <= AMOUNT_TOLERANCE
    ]


@dataclass(frozen=True)
class ThirdSourceDecision:
    """一个事件 key 的第三源结论。"""

    symbol: str
    ex_date: date
    event_type: str
    state: str
    winner: str | None = None
    evidence: str = ""

    @property
    def key(self) -> EventKey:
        return (self.symbol, self.ex_date, self.event_type)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "ex_date": self.ex_date.isoformat(),
            "event_type": self.event_type,
            "state": self.state,
            "winner": self.winner,
            "evidence": self.evidence,
        }


def decide_key(
    key: EventKey,
    items: list[GradedConflict],
    observations: dict[str, CorporateEvent],
    frame: pd.DataFrame | None,
    *,
    fetch_error: str | None = None,
) -> ThirdSourceDecision:
    """高影响 key 上每个冲突字段都要拿到巨潮值，且都指向同一个源，才允许整行裁决。"""
    symbol, ex_date, event_type = key
    if frame is None:
        return ThirdSourceDecision(
            symbol, ex_date, event_type, "fetch_failed", evidence=fetch_error or "第三源无返回"
        )
    winners: list[str] = []
    notes: list[str] = []
    for item in items:
        field = item.conflict.field
        third = third_value(frame, ex_date, field, event_type)
        if third is None:
            return ThirdSourceDecision(
                symbol,
                ex_date,
                event_type,
                "no_third_value",
                evidence=f"巨潮无 {field} 可用值（{event_type} {ex_date.isoformat()}）",
            )
        agreed = _agreed_source(item.conflict.observed, third)
        if not agreed:
            return ThirdSourceDecision(
                symbol,
                ex_date,
                event_type,
                "third_disagrees",
                evidence=f"巨潮 {field}={third:g} 与两源都不同：{item.conflict.observed}",
            )
        if len(agreed) > 1:
            # 两个供应商都在容差内与巨潮一致（每 10 股四位小数的舍入差正好会造成这种半区）：
            # 挑哪个都是脚本替市场挑的，不是证据挑的，留给人。
            return ThirdSourceDecision(
                symbol,
                ex_date,
                event_type,
                "third_agrees_both",
                evidence=f"巨潮 {field}={third:g} 与 {agreed} 在容差内都一致，无单一胜出源",
            )
        winners.append(agreed[0])
        notes.append(f"{field}={third:g}←{agreed[0]}")
    if len(set(winners)) > 1:
        # 派息上 akshare 对、送股上 baostock 对：整行裁决会拼出供应商都没给过的组合
        return ThirdSourceDecision(
            symbol, ex_date, event_type, "mixed_winners", evidence="; ".join(notes)
        )
    if observations.get(winners[0]) is None:
        return ThirdSourceDecision(
            symbol,
            ex_date,
            event_type,
            "no_ledger_row",
            evidence=f"台账缺 {winners[0]} 的该事件行",
        )
    return ThirdSourceDecision(
        symbol, ex_date, event_type, "agree", winner=winners[0], evidence="; ".join(notes)
    )


def probe_third_source(
    graded: list[GradedConflict],
    conn: Connection,
    keys: list[EventKey],
    *,
    budget: int,
) -> tuple[list[ThirdSourceDecision], dict[EventKey, dict[str, CorporateEvent]]]:
    """逐个高影响 key 查巨潮（同标的只查一次，1 req/s），并带回台账观测供裁决取值。"""
    if not keys:
        return [], {}
    high = [item for item in graded if item.tier == TIER_HIGH]
    observations = load_source_observations(conn, list(dict.fromkeys(key[0] for key in keys)))
    limiter = RateLimiter(1.0)
    frames: dict[str, pd.DataFrame | None] = {}
    errors: dict[str, str] = {}
    decisions: list[ThirdSourceDecision] = []
    for key in keys:
        symbol = key[0]
        if symbol not in frames:
            began = time.monotonic()
            limiter.wait()
            try:
                frames[symbol] = cninfo_frame(symbol, budget=budget)
            except (SourceBanned, StalledFetch, RuntimeError) as exc:
                frames[symbol] = None
                errors[symbol] = f"{type(exc).__name__}: {exc}"
            logger.info(
                "巨潮 {}：{}（{} 毫秒）",
                symbol,
                "OK" if frames[symbol] is not None else errors.get(symbol, "?"),
                int((time.monotonic() - began) * 1000),
            )
        decisions.append(
            decide_key(
                key,
                [item for item in high if item.key == key],
                observations.get(key, {}),
                frames[symbol],
                fetch_error=errors.get(symbol),
            )
        )
    return decisions, observations


def rule_agreed(
    conn: Connection,
    decisions: list[ThirdSourceDecision],
    observations: dict[EventKey, dict[str, CorporateEvent]],
    impacts: dict[EventKey, float | None],
) -> dict[str, int]:
    """把「第三源与某一源一致」的高影响分歧按该源整行落裁决（同 key 多字段合并成一条）。"""
    counts = {"rulings": 0, "symbols": 0}
    touched: set[str] = set()
    for decision in decisions:
        if decision.state != "agree" or decision.winner is None:
            continue
        source_row = observations.get(decision.key, {}).get(decision.winner)
        if source_row is None:
            continue
        impact = impacts.get(decision.key)
        store_ruling(
            conn,
            EventRuling(
                symbol=decision.symbol,
                ex_date=decision.ex_date,
                event_type=decision.event_type,
                action=RULING_EFFECTIVE_VALUE,
                cash_per_share=source_row.cash_per_share,
                share_ratio=source_row.share_ratio,
                alloc_price=source_row.alloc_price,
                alloc_ratio=source_row.alloc_ratio,
                reason=(
                    "票 59 验收 5：qfq 断点 "
                    + (f"{impact:.2%}" if impact is not None else "影响不可测")
                    + " ≥ 阈值，第三源与单一供应商一致"
                ),
                evidence=f"{THIRD_SOURCE}: {decision.evidence}",
            ),
        )
        counts["rulings"] += 1
        touched.add(decision.symbol)
    counts["symbols"] = len(touched)
    # `with conn:` 在 psycopg3 里退出即 close()（非池连接），这里只要提交
    conn.commit()
    return counts


def _spread(items: list[Any], size: int) -> list[Any]:
    """等距取 size 个：覆盖整个 key 列表，且同一集合每次抽到同一批（可复现）。"""
    if size <= 0 or len(items) <= size:
        return list(items)
    step = len(items) / size
    return [items[int(index * step)] for index in range(size)]


def build_report(
    graded: list[GradedConflict],
    decisions: list[ThirdSourceDecision],
    *,
    threshold: float,
    probed_keys: list[EventKey],
    high_keys: list[EventKey],
) -> dict[str, Any]:
    high = [item for item in graded if item.tier == TIER_HIGH]
    low = [item for item in graded if item.tier != TIER_HIGH]
    states: dict[str, int] = {}
    for decision in decisions:
        states[decision.state] = states.get(decision.state, 0) + 1
    agreed = sum(1 for decision in decisions if decision.state == "agree")
    pending = sum(1 for decision in decisions if decision.state in UNRESOLVED_STATES) + max(
        0, len(high_keys) - len(probed_keys)
    )
    return {
        "code_version": code_version(),
        "threshold_of_pre_ex_close": threshold,
        "conflicts": len(graded),
        "symbols": len({item.conflict.symbol for item in graded}),
        "high_tier": {
            "conflicts": len(high),
            "symbols": len({item.conflict.symbol for item in high}),
            "keys": len(high_keys),
            "impact_unmeasurable": sum(1 for item in high if item.impact is None),
        },
        "low_tier": {"conflicts": len(low), "symbols": len({item.conflict.symbol for item in low})},
        "distribution": distribution(graded),
        "third_source": {
            "name": THIRD_SOURCE,
            "api": "ak.stock_dividend_cninfo",
            "unit": "每 10 股 → 每股除以 10",
            "probed_symbols": len({key[0] for key in probed_keys}),
            "probed_keys": len(probed_keys),
            "agree_keys": agreed,
            "states": states,
            "sampling_basis": (
                "高影响 key 按 (标的, 除权日, 类型) 排序后等距抽样；"
                f"本次抽 {len(probed_keys)} 个 / 共 {len(high_keys)} 个，"
                "未抽到的只报数不探测"
            ),
        },
        "pending_high_tier_keys": pending,
        "items": [item.to_dict() for item in graded],
        "decisions": [decision.to_dict() for decision in decisions],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--data-dir", type=Path, default=Path("data"), help="日线根目录（算除息前收盘价）"
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=IMPACT_BLOCKING_RATIO,
        help="断点占前收盘的比例阈值（默认 0.01 = 1%%）；≥ 阈值必须第三源裁决",
    )
    parser.add_argument("--symbols", nargs="*", default=None, help="只看这些标的")
    parser.add_argument(
        "--sample-keys",
        type=int,
        default=0,
        help="高影响 key 等距抽 N 个去探测第三源（0=全部）；口径写进报告",
    )
    parser.add_argument("--budget-seconds", type=int, default=60)
    parser.add_argument(
        "--apply", action="store_true", help="第三源与单一供应商一致的落 corporate_event_ruling"
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=Path("data/reports/event_conflict_triage.json"),
        help="分级与裁决报告输出路径",
    )
    args = parser.parse_args(argv)
    setup_logger()

    # 分级阶段读库+读 parquet，不握连接做网络 IO：几百次巨潮调用能让空闲连接被服务端掐掉
    with get_conn() as conn:
        graded = grade_conflicts(
            conn, args.data_dir, threshold=args.threshold, symbols=args.symbols
        )
    high_keys = list(dict.fromkeys(item.key for item in graded if item.tier == TIER_HIGH))
    probed = _spread(high_keys, args.sample_keys)
    if len(probed) < len(high_keys):
        logger.warning(
            "按 --sample-keys {} 等距抽了 {} 个高影响 key（共 {} 个），未抽到的只报数",
            args.sample_keys,
            len(probed),
            len(high_keys),
        )
    impacts = {item.key: item.impact for item in graded}
    decisions: list[ThirdSourceDecision] = []
    observations: dict[EventKey, dict[str, CorporateEvent]] = {}
    if probed:
        with get_conn() as conn:
            decisions, observations = probe_third_source(
                graded, conn, probed, budget=args.budget_seconds
            )
    report = build_report(
        graded,
        decisions,
        threshold=args.threshold,
        probed_keys=probed,
        high_keys=high_keys,
    )
    logger.info(
        "分歧 {} 条 / {} 只：高影响 {} 条（{} 个 key，影响测不出 {} 条）、低影响 {} 条留档不阻塞；"
        "阈值 {:.2%} 前收盘",
        report["conflicts"],
        report["symbols"],
        report["high_tier"]["conflicts"],
        report["high_tier"]["keys"],
        report["high_tier"]["impact_unmeasurable"],
        report["low_tier"]["conflicts"],
        args.threshold,
    )
    for field_name, info in report["distribution"].items():
        logger.info("  {} 金额分布：{}", field_name, info)

    if args.apply:
        agreed = [item for item in decisions if item.state == "agree"]
        if not agreed:
            logger.warning("--apply 但没有「第三源与单一供应商一致」的分歧可落")
        with get_conn() as conn:
            report["persisted"] = rule_agreed(conn, agreed, observations, impacts)
        logger.info(
            "落裁决 {} 条，涉及 {} 只标的",
            report["persisted"]["rulings"],
            report["persisted"]["symbols"],
        )

    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    logger.info("报告已写入 {}", args.json)
    for decision in decisions:
        if decision.state != "agree":
            logger.warning(
                "待人工：{} {} {} → {}（{}）",
                decision.symbol,
                decision.ex_date.isoformat(),
                decision.event_type,
                decision.state,
                decision.evidence,
            )
    if report["pending_high_tier_keys"]:
        logger.error(
            "高影响分歧仍有 {} 个 key 未结案，门禁继续卡", report["pending_high_tier_keys"]
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
