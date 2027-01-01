"""除权除息事件入库：双源台账、确定性合并、分歧留痕。

事件类型：
- cash_div: 现金分红
- share_div: 送股
- transfer: 转增
- allotment: 配股

去重键：(symbol, ex_date, event_type) —— 一个 key 存的是**该日该类的合计**，不是某一笔方案
（票 58 实测：603259.SH 2025-05-21 同日有年度分红与特别分红两笔，按笔覆盖会吞掉一笔）。

票 58：`corporate_event` 存**生效值**，`corporate_event_source` 存**逐源观测值**。生效值由
台账按源优先级算出来，与谁后写无关；两源金额不一致时生效值照样落库，但分歧必须返回给
调用方并出现在清单里——覆盖不再是「最后写它的是谁」。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, LiteralString, cast

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.adjust import CorporateEvent

# 生效值取舍规则：优先级高者胜（不是写入顺序）。akshare 的分红表实时性好于 baostock
# （票 55 实测：baostock 分红表落后其自家前复权序列约两个月），故排前。
# `ruling` 是人工裁决源，排在最前：票 58 的 603259.SH 2025-05-21 两源都只披露了年度分红
# 一笔（0.98169），官方披露另有特别分红 0.35，任何自动源都拿不到这笔——裁决必须能盖过
# 观测，且重抓不得翻案。
ADJUDICATED_SOURCE = "ruling"
SOURCE_PRIORITY: tuple[str, ...] = (ADJUDICATED_SOURCE, "akshare", "baostock")
# 新鲜度只按供应商源判定：裁决行的除息日必然是历史某天，算进「源落后多少」只会误报。
VENDOR_SOURCES: tuple[str, ...] = ("akshare", "baostock")
# 裁决动作：给出该 key 的生效值 / 确认该标的根本没有这类事件（覆盖率门禁用）/
# 声明该标的落在所有源的覆盖范围之外（已知盲区，不等于「这家公司从不分红」）
RULING_EFFECTIVE_VALUE = "effective_value"
RULING_NO_EVENTS = "confirm_no_events"
RULING_SOURCE_NOT_COVERED = "source_not_covered"
# 标的级裁决（不带 ex_date/event_type）的两种动作
SYMBOL_LEVEL_RULINGS: tuple[str, ...] = (RULING_NO_EVENTS, RULING_SOURCE_NOT_COVERED)
# 抓取尝试状态（票 59）：**返回 0 条也是一次有信息量的尝试**，不落库就和没抓过长得一样
ATTEMPT_OK = "ok"
ATTEMPT_EMPTY = "empty"
ATTEMPT_FAILED = "failed"
ATTEMPT_BANNED = "banned"
ATTEMPT_NOT_COVERED = "not_covered"
ATTEMPT_STATUSES: tuple[str, ...] = (
    ATTEMPT_OK,
    ATTEMPT_EMPTY,
    ATTEMPT_FAILED,
    ATTEMPT_BANNED,
    ATTEMPT_NOT_COVERED,
)
# 「这个源对这个标的是不是给了个确定答复」：ok/empty 是确定答复；
# failed/banned 是没答上来（原因在案）；not_covered 是源声明范围外——三者在门禁里分列。
# 边界（票 59 K 节实测）：`empty` 的信息量上限是该源对该代码的覆盖度。已退市与尚未上市的代码
# 会被记成 `empty`（巨潮 total=0）或 `failed`（EM NoneType 崩），两种都不是"这家公司从不分红"。
CONFIRMING_STATUSES: frozenset[str] = frozenset({ATTEMPT_OK, ATTEMPT_EMPTY})
# 同一笔分红两家源按「每 10 股 X 元」各自四舍五入，每股口径的噪声在 1e-4 量级；
# 大于它才是分歧，小于它算取整差。
AMOUNT_TOLERANCE = 1e-4
_EVENT_FIELDS = ("cash_per_share", "share_ratio", "alloc_price", "alloc_ratio")

EventKey = tuple[str, date, str]
Observations = dict[str, CorporateEvent]


def _rank(source: str | None, priority: tuple[str, ...]) -> tuple[int, str]:
    """源排序键：优先级表内的按表，表外的排到最后并按名字稳定排序。"""
    name = str(source or "")
    if name in priority:
        return (priority.index(name), name)
    return (len(priority), name)


@dataclass(frozen=True)
class EventConflict:
    """同一个事件 key 上，某个字段的两源观测不一致。

    `adjudicated=True` 表示生效值来自人工裁决（`corporate_event_ruling`）：分歧已经有了出处
    和结论，是**已结案**记录，不再算待裁决——门禁放行、清单仍留痕。
    """

    symbol: str
    ex_date: date
    event_type: str
    field: str
    observed: dict[str, float | None]
    effective_source: str | None
    effective_value: float | None
    adjudicated: bool = False

    @property
    def key(self) -> EventKey:
        return (self.symbol, self.ex_date, self.event_type)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "ex_date": self.ex_date.isoformat(),
            "event_type": self.event_type,
            "field": self.field,
            "observed": self.observed,
            "effective_source": self.effective_source,
            "effective_value": self.effective_value,
            "adjudicated": self.adjudicated,
        }


@dataclass
class EventStoreResult:
    """一次落库的结果：生效行数、逐源台账行数、分歧清单、生效值有变的除息日。"""

    written: int = 0
    ledger_rows: int = 0
    conflicts: list[EventConflict] = field(default_factory=list)
    sources: dict[str, int] = field(default_factory=dict)
    changed_dates_by_symbol: dict[str, list[date]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.conflicts


@dataclass
class MergedEvents:
    """双源求并集的结果。"""

    events: list[CorporateEvent] = field(default_factory=list)
    conflicts: list[EventConflict] = field(default_factory=list)
    keys_by_source: dict[str, int] = field(default_factory=dict)
    single_source_keys: int = 0
    both_source_keys: int = 0
    same_key_plans: int = 0
    duplicate_observations: int = 0

    @property
    def union_keys(self) -> int:
        return len(self.events)


def _plan_signature(event: CorporateEvent) -> tuple:
    return (
        event.cash_per_share,
        event.share_ratio,
        event.alloc_price,
        event.alloc_ratio,
        event.announce_date,
    )


def deduped_plans(events: Sequence[CorporateEvent]) -> list[CorporateEvent]:
    """同一 key 下完全重复的观测只留一笔——重复披露不是「第二笔方案」。

    票 58 实测：baostock `query_dividend_data(yearType="report")` 在同一年份里为
    000028.SZ 2021-06-21、000029.SZ 2020-05-21 各返回两条逐字段相同的分红行，
    直接相加会把每股现金 0.8 变成 1.6——除权参考价只用一次当日总额，重复行不配第二次扣减。
    签名取金额、股数、配股价与公告日：只有全部相同才判定为同一方案的重复披露。
    """
    unique: dict[tuple, CorporateEvent] = {}
    for event in events:
        unique.setdefault(_plan_signature(event), event)
    return list(unique.values())


def sum_same_key_events(events: Sequence[CorporateEvent]) -> CorporateEvent:
    """同 key（同标的同除息日同类型）的多笔方案合成一笔：先去重，再把金额与股数相加。

    交易所的除权(息)参考价把**当日全部**现金红利一次从前收里扣掉：
    `ref = (前收 − Σ现金 + Σ配股价×配股比) / (1 + Σ送转 + Σ配股比)`，
    所以一个源在同一天报出的两笔分红是「当日总额的两段」，不是两个可分别连乘的系数，
    也不是「后一笔覆盖前一笔」。票 58 实测：603259.SH 2025-05-21 年度分红与特别分红同日，
    供应商复权序列按总额生效，分红表却只披露一笔。
    """
    if not events:
        raise ValueError("sum_same_key_events 需要至少一条事件")
    plans = deduped_plans(events)
    first = plans[0]
    if len(plans) == 1:
        return first
    cash = sum((event.cash_per_share for event in plans), Decimal("0"))
    shares = sum((event.share_ratio for event in plans), Decimal("0"))
    allotment = sum((event.alloc_ratio or Decimal("0") for event in plans), Decimal("0"))
    prices = [event.alloc_price for event in plans if event.alloc_price is not None]
    return CorporateEvent(
        symbol=first.symbol,
        ex_date=first.ex_date,
        event_type=first.event_type,
        cash_per_share=cash,
        share_ratio=shares,
        alloc_price=prices[0] if prices else None,
        alloc_ratio=allotment if allotment > 0 else None,
        announce_date=next((event.announce_date for event in plans if event.announce_date), None),
        source=first.source,
    )


def events_from_frame(frame: pd.DataFrame) -> list[CorporateEvent]:
    """标准事件 frame（事件解析模块输出）→ CorporateEvent 列表。"""
    events: list[CorporateEvent] = []
    for _, row in frame.iterrows():
        announce = row.get("announce_date")
        if announce is None or pd.isna(announce):
            announce = None
        events.append(
            CorporateEvent(
                symbol=str(row["symbol"]),
                ex_date=cast(date, row["ex_date"]),
                event_type=str(row["event_type"]),
                cash_per_share=Decimal(str(row["cash_per_share"])),
                share_ratio=Decimal(str(row["share_ratio"])),
                alloc_price=None,
                alloc_ratio=None,
                announce_date=announce,
                source=str(row["source"]),
            )
        )
    return events


def _key(event: CorporateEvent) -> EventKey:
    return (event.symbol, event.ex_date, event.event_type)


def _value(event: CorporateEvent, name: str) -> float | None:
    raw = getattr(event, name)
    if raw is None:
        return None
    return round(float(raw), 6)


def _differs(left: float | None, right: float | None, tolerance: float) -> bool:
    if left is None and right is None:
        return False
    if left is None or right is None:
        return True
    return abs(left - right) > tolerance


def resolve_observations(
    observations: Observations,
    *,
    priority: tuple[str, ...] = SOURCE_PRIORITY,
    tolerance: float = AMOUNT_TOLERANCE,
) -> tuple[CorporateEvent, list[EventConflict]]:
    """同一 key 的逐源观测 → (生效事件, 分歧清单)。与观测的写入先后无关。"""
    if not observations:
        raise ValueError("resolve_observations 需要至少一条观测")
    ordered = sorted(observations.items(), key=lambda item: _rank(item[0], priority))
    effective_source, effective = ordered[0]
    adjudicated = effective_source == ADJUDICATED_SOURCE
    conflicts: list[EventConflict] = []
    for name in _EVENT_FIELDS:
        base = _value(effective, name)
        others = {str(source): _value(event, name) for source, event in ordered[1:]}
        diverging = {
            source: value for source, value in others.items() if _differs(base, value, tolerance)
        }
        if diverging:
            conflicts.append(
                EventConflict(
                    symbol=effective.symbol,
                    ex_date=effective.ex_date,
                    event_type=effective.event_type,
                    field=name,
                    observed={str(effective_source): base, **diverging},
                    effective_source=effective_source,
                    effective_value=base,
                    adjudicated=adjudicated,
                )
            )
    return effective, conflicts


def merge_event_lists(
    by_source: dict[str, list[CorporateEvent]],
    *,
    priority: tuple[str, ...] = SOURCE_PRIORITY,
    tolerance: float = AMOUNT_TOLERANCE,
) -> MergedEvents:
    """多源事件求并集：同 key 按优先级定生效值，分歧进清单，单源独有的 key 照收。"""
    grouped: dict[EventKey, Observations] = {}
    plans = 0
    duplicates = 0
    for source, events in by_source.items():
        items, collapsed, repeated = aggregate_by_source(events)
        plans += collapsed
        duplicates += repeated
        for event in items:
            slot = grouped.setdefault(_key(event), {})
            if str(source) in slot:
                raise ValueError(f"同一源重复 key：{source} {_key(event)}")
            slot[str(source)] = event
    merged = MergedEvents(
        keys_by_source={str(s): len(e) for s, e in by_source.items()},
        same_key_plans=plans,
        duplicate_observations=duplicates,
    )
    for key in sorted(grouped, key=lambda item: (item[0], item[1], item[2])):
        observations = grouped[key]
        event, conflicts = resolve_observations(
            observations, priority=priority, tolerance=tolerance
        )
        merged.events.append(event)
        merged.conflicts.extend(conflicts)
        if len(observations) > 1:
            merged.both_source_keys += 1
        else:
            merged.single_source_keys += 1
    return merged


def aggregate_by_source(
    events: Sequence[CorporateEvent],
) -> tuple[list[CorporateEvent], int, int]:
    """把同源同 key 的多笔方案合成一笔（当日总额）。

    返回 `(合成后的事件, 被合成的笔数, 丢弃的重复披露行数)`。台账的 PK 是
    (symbol, ex_date, event_type, source)，一个源一天只能留一行；不合成就会让后一笔覆盖
    前一笔——票 58 的缺陷形状。合成后「当日总额」进台账，一笔都没丢。
    """
    grouped: dict[tuple[str, date, str, str], list[CorporateEvent]] = {}
    for event in events:
        grouped.setdefault(_key(event) + (str(event.source),), []).append(event)
    out: list[CorporateEvent] = []
    collapsed = 0
    duplicates = 0
    for items in grouped.values():
        plans = deduped_plans(items)
        collapsed += len(plans) - 1
        duplicates += len(items) - len(plans)
        out.append(sum_same_key_events(items))
    return out, collapsed, duplicates


def store_event_sources(conn: Connection, events: list[CorporateEvent]) -> dict[str, int]:
    """逐源观测落台账（PK = symbol, ex_date, event_type, source），返回每个源写的行数。"""
    aggregated, collapsed, duplicates = aggregate_by_source(events)
    if collapsed or duplicates:
        logger.info(
            "同源同日多笔方案合成 {} 笔、丢弃重复披露 {} 行"
            "（交易所除息参考价按当日总额扣减，同一方案不重复扣）",
            collapsed,
            duplicates,
        )
    rows = [_event_row(event) for event in aggregated if event.source]
    if not rows:
        return {}
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO corporate_event_source (
                symbol, ex_date, event_type, source, cash_per_share, share_ratio,
                alloc_price, alloc_ratio, announce_date, observed_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (symbol, ex_date, event_type, source) DO UPDATE SET
                cash_per_share = EXCLUDED.cash_per_share,
                share_ratio = EXCLUDED.share_ratio,
                alloc_price = EXCLUDED.alloc_price,
                alloc_ratio = EXCLUDED.alloc_ratio,
                announce_date = COALESCE(EXCLUDED.announce_date,
                                         corporate_event_source.announce_date),
                observed_at = now()
            """,
            rows,
        )
    counts: dict[str, int] = {}
    for event in aggregated:
        if event.source:
            counts[str(event.source)] = counts.get(str(event.source), 0) + 1
    return counts


def _event_row(event: CorporateEvent) -> tuple[Any, ...]:
    return (
        event.symbol,
        event.ex_date,
        event.event_type,
        event.source,
        float(event.cash_per_share),
        float(event.share_ratio),
        float(event.alloc_price) if event.alloc_price is not None else None,
        float(event.alloc_ratio) if event.alloc_ratio is not None else None,
        event.announce_date,
    )


def load_source_observations(
    conn: Connection,
    symbols: list[str],
) -> dict[EventKey, Observations]:
    """读台账 + 裁决：{事件 key: {源: 观测}}，裁决行以 `ruling` 源参加优先级。"""
    if not symbols:
        return {}
    out: dict[EventKey, Observations] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, ex_date, event_type, source, cash_per_share, share_ratio,
                   alloc_price, alloc_ratio, announce_date
            FROM corporate_event_source
            WHERE symbol = ANY(%s)
            """,
            (list(symbols),),
        )
        for row in cur.fetchall():
            key: EventKey = (row[0], row[1], row[2])
            out.setdefault(key, {})[str(row[3])] = CorporateEvent(
                symbol=row[0],
                ex_date=row[1],
                event_type=row[2],
                cash_per_share=Decimal(str(row[4])) if row[4] is not None else Decimal("0"),
                share_ratio=Decimal(str(row[5])) if row[5] is not None else Decimal("0"),
                alloc_price=Decimal(str(row[6])) if row[6] is not None else None,
                alloc_ratio=Decimal(str(row[7])) if row[7] is not None else None,
                announce_date=row[8],
                source=row[3],
            )
    for (symbol, ex_date, event_type), ruling in load_rulings(conn, symbols).items():
        out.setdefault((symbol, ex_date, event_type), {})[ADJUDICATED_SOURCE] = CorporateEvent(
            symbol=symbol,
            ex_date=ex_date,
            event_type=event_type,
            cash_per_share=ruling.cash_per_share,
            share_ratio=ruling.share_ratio,
            alloc_price=ruling.alloc_price,
            alloc_ratio=ruling.alloc_ratio,
            announce_date=None,
            source=ADJUDICATED_SOURCE,
        )
    return out


@dataclass(frozen=True)
class EventRuling:
    """人工裁决：事件级生效值（ex_date/event_type 非空）或标的级「确认无事件」。"""

    symbol: str
    reason: str
    action: str = RULING_EFFECTIVE_VALUE
    ex_date: date | None = None
    event_type: str | None = None
    cash_per_share: Decimal = Decimal("0")
    share_ratio: Decimal = Decimal("0")
    alloc_price: Decimal | None = None
    alloc_ratio: Decimal | None = None
    evidence: str | None = None

    def __post_init__(self) -> None:
        if self.action == RULING_EFFECTIVE_VALUE:
            if self.ex_date is None or not self.event_type:
                raise ValueError("事件级裁决必须给 ex_date 与 event_type")
        elif self.action in SYMBOL_LEVEL_RULINGS:
            if self.ex_date is not None or self.event_type:
                raise ValueError("标的级裁决不得给 ex_date/event_type")
        else:
            raise ValueError(f"未知裁决动作：{self.action}")


def store_ruling(conn: Connection, ruling: EventRuling) -> None:
    """落裁决。事件级裁决压过所有供应商观测（优先级表首位），重抓不得翻案。"""
    with conn.cursor() as cur:
        if ruling.action == RULING_EFFECTIVE_VALUE:
            cur.execute(
                """
                INSERT INTO corporate_event_ruling (
                    symbol, ex_date, event_type, action, cash_per_share, share_ratio,
                    alloc_price, alloc_ratio, reason, evidence
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (symbol, ex_date, event_type) WHERE ex_date IS NOT NULL DO UPDATE SET
                    action = EXCLUDED.action,
                    cash_per_share = EXCLUDED.cash_per_share,
                    share_ratio = EXCLUDED.share_ratio,
                    alloc_price = EXCLUDED.alloc_price,
                    alloc_ratio = EXCLUDED.alloc_ratio,
                    reason = EXCLUDED.reason,
                    evidence = EXCLUDED.evidence,
                    decided_at = now()
                """,
                (
                    ruling.symbol,
                    ruling.ex_date,
                    ruling.event_type,
                    ruling.action,
                    float(ruling.cash_per_share),
                    float(ruling.share_ratio),
                    float(ruling.alloc_price) if ruling.alloc_price is not None else None,
                    float(ruling.alloc_ratio) if ruling.alloc_ratio is not None else None,
                    ruling.reason,
                    ruling.evidence,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO corporate_event_ruling (symbol, action, reason, evidence)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (symbol) WHERE ex_date IS NULL DO UPDATE SET
                    action = EXCLUDED.action,
                    reason = EXCLUDED.reason,
                    evidence = EXCLUDED.evidence,
                    decided_at = now()
                """,
                (ruling.symbol, ruling.action, ruling.reason, ruling.evidence),
            )
    logger.warning(
        "事件裁决落库 {} {} {}：{}（出处 {}）",
        ruling.symbol,
        ruling.ex_date.isoformat() if ruling.ex_date else "-",
        ruling.event_type or ruling.action,
        f"每股现金 {ruling.cash_per_share}" if ruling.cash_per_share else ruling.action,
        ruling.evidence or "未填",
    )
    if ruling.action == RULING_EFFECTIVE_VALUE:
        refresh_effective(conn, [ruling.symbol])


def load_rulings(conn: Connection, symbols: Sequence[str]) -> dict[EventKey, EventRuling]:
    """事件级裁决（只回 ex_date 非空的行）。"""
    names = [str(symbol) for symbol in symbols]
    if not names:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, ex_date, event_type, cash_per_share, share_ratio,
                   alloc_price, alloc_ratio, reason, evidence
            FROM corporate_event_ruling
            WHERE symbol = ANY(%s) AND ex_date IS NOT NULL
            """,
            (names,),
        )
        out: dict[EventKey, EventRuling] = {}
        for row in cur.fetchall():
            key: EventKey = (str(row[0]), row[1], str(row[2]))
            out[key] = EventRuling(
                symbol=key[0],
                reason=str(row[7]),
                ex_date=key[1],
                event_type=key[2],
                cash_per_share=Decimal(str(row[3])) if row[3] is not None else Decimal("0"),
                share_ratio=Decimal(str(row[4])) if row[4] is not None else Decimal("0"),
                alloc_price=Decimal(str(row[5])) if row[5] is not None else None,
                alloc_ratio=Decimal(str(row[6])) if row[6] is not None else None,
                evidence=str(row[8]) if row[8] is not None else None,
            )
    return out


def no_event_symbols(conn: Connection) -> set[str]:
    """已裁决「确认无事件」的标的（票 58 验收 3：不接受「没数据当没事件」，但接受显式裁决）。"""
    return symbol_rulings(conn, RULING_NO_EVENTS)


def not_covered_symbols(conn: Connection) -> set[str]:
    """已裁决「源不覆盖该标的」的已知盲区（不许把「接口不返回」写成「这家公司从不分红」）。"""
    return symbol_rulings(conn, RULING_SOURCE_NOT_COVERED)


def symbol_rulings(conn: Connection, action: str) -> set[str]:
    if action not in SYMBOL_LEVEL_RULINGS:
        raise ValueError(f"{action} 不是标的级裁决动作")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol FROM corporate_event_ruling WHERE ex_date IS NULL AND action = %s",
            (action,),
        )
        return {str(row[0]) for row in cur.fetchall()}


# ---- 抓取尝试台账（票 59）----------------------------------------------------


@dataclass(frozen=True)
class EventAttempt:
    """一次 标的 × 源 的抓取尝试。**返回 0 条也要落这一行**。

    票 58 只在有事件时写台账，于是「两源都抓过、都返回空」与「压根没抓过」在库里长得一样；
    全市场 5,250 只零事件标的因此被门禁报成 5,250 只待裁决——门禁在规模下失效而不是变严。
    """

    symbol: str
    source: str
    status: str
    start_date: date
    end_date: date
    event_rows: int = 0
    duration_ms: int | None = None
    error: str | None = None
    batch: str | None = None
    code_version: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ATTEMPT_STATUSES:
            raise ValueError(f"未知尝试状态：{self.status}")
        if self.start_date > self.end_date:
            raise ValueError(f"{self.symbol} 抓取区间倒挂：{self.start_date} > {self.end_date}")


def record_attempts(conn: Connection, attempts: Sequence[EventAttempt]) -> int:
    """尝试逐条 append：同一标的同一源跑过几次就留几行，判定覆盖时取最新一行。

    覆盖判定要的是「最后一次尝试是什么结果」，历史行是审计线索（哪一轮被封禁、哪一轮改了口径），
    所以不 upsert。
    """
    if not attempts:
        return 0
    rows = [
        (
            attempt.symbol,
            attempt.source,
            attempt.status,
            int(attempt.event_rows),
            attempt.start_date,
            attempt.end_date,
            attempt.duration_ms,
            attempt.error,
            attempt.batch,
            attempt.code_version,
        )
        for attempt in attempts
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO corporate_event_attempt (
                symbol, source, status, event_rows, start_date, end_date,
                duration_ms, error, batch, code_version, attempted_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            """,
            rows,
        )
    return len(rows)


@dataclass(frozen=True)
class AttemptView:
    """某标的某源的最新一次尝试（覆盖判定读的就是这个形状）。"""

    symbol: str
    source: str
    status: str
    event_rows: int
    start_date: date
    end_date: date
    error: str | None
    attempted_at: Any


def _attempt_sql(symbols: list[str] | None) -> tuple[LiteralString, list[Any]]:
    # `id DESC` 不是装饰：一批 executemany 里的多行共用同一个 `now()`（事务时间），
    # 只按 attempted_at 排会让「最新一次尝试」在同刻并列时随机取一条——覆盖判定就变成不可复现的。
    order = " ORDER BY symbol, source, attempted_at DESC, id DESC"
    base = """
        SELECT DISTINCT ON (symbol, source)
               symbol, source, status, event_rows, start_date, end_date, error, attempted_at
        FROM corporate_event_attempt
    """
    if symbols:
        return base + " WHERE symbol = ANY(%s)" + order, [symbols]
    return base + order, []


def latest_attempts(
    conn: Connection,
    symbols: Sequence[str] | None = None,
    *,
    sources: Sequence[str] = VENDOR_SOURCES,
) -> dict[str, dict[str, AttemptView]]:
    """{标的: {源: 最新尝试}}。没抓过的源不会出现在内层字典里——「缺席」和「抓过但空」是两件事。"""
    query, params = _attempt_sql(list(symbols) if symbols else None)
    wanted = {str(source) for source in sources}
    out: dict[str, dict[str, AttemptView]] = {}
    with conn.cursor() as cur:
        cur.execute(query, params)
        for row in cur.fetchall():
            source = str(row[1])
            if source not in wanted:
                continue
            out.setdefault(str(row[0]), {})[source] = AttemptView(
                symbol=str(row[0]),
                source=source,
                status=str(row[2]),
                event_rows=int(row[3]),
                start_date=row[4],
                end_date=row[5],
                error=str(row[6]) if row[6] is not None else None,
                attempted_at=row[7],
            )
    return out


COVERAGE_HAS_EVENTS = "has_events"
COVERAGE_CONFIRMED_NONE = "confirmed_no_events"
COVERAGE_SINGLE_SOURCE = "single_source_confirmed"
COVERAGE_BLIND_SPOT = "source_not_covered"
COVERAGE_RULED_NONE = "ruled_no_events"
COVERAGE_UNCONFIRMED = "unconfirmed"
COVERAGE_NEVER_ATTEMPTED = "never_attempted"
# 待办 = 库里没有任何确定答复。`unconfirmed`（抓过但所有源都没答上来）也算待办：
# 把它放过去等于让一次封禁把整批伪装成「已核查」。
COVERAGE_PENDING = (COVERAGE_UNCONFIRMED, COVERAGE_NEVER_ATTEMPTED)


@dataclass
class CoverageAudit:
    """宇宙按「事件覆盖到什么程度」分桶的结果（票 59 验收 1 的可核对形态）。"""

    universe: int = 0
    buckets: dict[str, list[str]] = field(default_factory=dict)
    # symbol -> {"akshare": "ok", "baostock": "banned: 黑名单用户"}，缺席/降级原因在案
    shapes: dict[str, dict[str, str]] = field(default_factory=dict)
    # source -> 该源回答「这个标的不归我覆盖」的名单（北交所 × baostock 这类源侧盲区按源计数：
    # 它们不降级判定，但把「只有一个源适用」的确认和「两个源都确认」分开写才不留盲区）
    out_of_scope_by_source: dict[str, list[str]] = field(default_factory=dict)

    def count(self, klass: str) -> int:
        return len(self.buckets.get(klass, []))

    @property
    def pending(self) -> list[str]:
        return sorted(item for klass in COVERAGE_PENDING for item in self.buckets.get(klass, []))

    @property
    def confirmed_zero(self) -> int:
        """双源（或全部可用源）一致确认无事件的标的数：回答「零事件里有多少是真的没分红」。"""
        return self.count(COVERAGE_CONFIRMED_NONE)

    @property
    def single_applicable_confirmed(self) -> int:
        """「确认无事件」里只有一个源适用的那部分（其余源在案声明不覆盖）。

        它和双源一致确认不是一回事：北交所只由 akshare 确认，baostock 从不覆盖该所，
        所以这个「确认」只有一层证据——计数要单独给，别让它冒充双源。
        """
        return sum(
            1
            for symbol in self.buckets.get(COVERAGE_CONFIRMED_NONE, [])
            if ATTEMPT_NOT_COVERED in self.shapes[symbol].values()
        )

    @property
    def ok(self) -> bool:
        return not self.pending

    def to_dict(self) -> dict[str, Any]:
        return {
            "universe": self.universe,
            "counts": {klass: len(items) for klass, items in sorted(self.buckets.items())},
            "pending": len(self.pending),
            "pending_sample": self.pending[:20],
            "zero_event_confirmed": self.confirmed_zero,
            "zero_event_confirmed_single_applicable": self.single_applicable_confirmed,
            "single_source": self.count(COVERAGE_SINGLE_SOURCE),
            "blind_spots": self.count(COVERAGE_BLIND_SPOT),
            "out_of_scope_by_source": {
                source: len(items) for source, items in sorted(self.out_of_scope_by_source.items())
            },
            "shapes": {symbol: self.shapes[symbol] for symbol in self.pending[:20]},
        }


def classify_coverage(
    conn: Connection,
    universe: Sequence[str],
    *,
    sources: Sequence[str] = VENDOR_SOURCES,
) -> CoverageAudit:
    """把宇宙分成：有事件 / 全源一致确认无事件 / 单源确认（缺席原因在案）/ 已知盲区 / 待办。

    判据是**尝试台账**而不是生效表行数：`corporate_event` 行数为 0 既可能是「两源都查过都没有」，
    也可能是「压根没查过」，只看它就把 5,250 只待办和 5,250 只清白混成一堆。
    """
    names = sorted({str(symbol) for symbol in universe})
    audit = CoverageAudit(universe=len(names))
    if not names:
        return audit
    with conn.cursor() as cur:
        cur.execute(
            "SELECT symbol, count(*) FROM corporate_event WHERE symbol = ANY(%s) GROUP BY symbol",
            (names,),
        )
        rows_by_symbol = {str(row[0]): int(row[1]) for row in cur.fetchall()}
    attempts = latest_attempts(conn, names, sources=list(sources))
    ruled_blind = not_covered_symbols(conn) & set(names)
    ruled_none = no_event_symbols(conn) & set(names)
    vendor = [str(source) for source in sources]

    for symbol in names:
        per_source = attempts.get(symbol, {})
        status_by_source = {source: view.status for source, view in per_source.items()}
        shape = {
            source: (
                f"{view.status}:{view.error}"
                if view.error and view.status in (ATTEMPT_FAILED, ATTEMPT_BANNED)
                else view.status
            )
            for source, view in sorted(per_source.items())
        }
        for source in vendor:
            shape.setdefault(source, COVERAGE_NEVER_ATTEMPTED)
        audit.shapes[symbol] = shape

        confirming = [s for s in vendor if status_by_source.get(s) in CONFIRMING_STATUSES]
        out_of_scope = [s for s in vendor if status_by_source.get(s) == ATTEMPT_NOT_COVERED]
        for source in out_of_scope:
            audit.out_of_scope_by_source.setdefault(source, []).append(symbol)
        # 没给确定答复的源：抓过但失败/被封禁，或压根没抓过——它们让「确认无事件」降级为「单源确认」
        unanswered = [s for s in vendor if s not in confirming and s not in out_of_scope]

        if rows_by_symbol.get(symbol, 0) > 0:
            klass = COVERAGE_HAS_EVENTS
        elif symbol in ruled_blind or (out_of_scope and len(out_of_scope) == len(vendor)):
            klass = COVERAGE_BLIND_SPOT
        elif not confirming:
            # 抓过但没有任何源给出确定答复（全失败/全封禁）——仍是待办，不许伪装成「已核查」
            klass = COVERAGE_UNCONFIRMED if per_source else COVERAGE_NEVER_ATTEMPTED
        elif unanswered:
            klass = COVERAGE_SINGLE_SOURCE
        else:
            klass = COVERAGE_CONFIRMED_NONE
        # 人工裁决是证据缺失时的兜底，不覆盖证据：库里已经查到「两源都空」的标的，
        # 不需要再用裁决把它从待办里捞出来（裁决行与观测行在门禁里分列才看得出谁在补谁的洞）
        if klass in COVERAGE_PENDING and symbol in ruled_none:
            klass = COVERAGE_RULED_NONE
        audit.buckets.setdefault(klass, []).append(symbol)
    return audit


def daily_universe(conn: Connection) -> list[str]:
    """有日线的标的宇宙（`stock` ∩ 日线覆盖），门禁与回补都以它为分母。"""
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock ORDER BY symbol")
        return [str(row[0]) for row in cur.fetchall()]


def store_events(
    conn: Connection,
    events: list[CorporateEvent],
    *,
    priority: tuple[str, ...] = SOURCE_PRIORITY,
    tolerance: float = AMOUNT_TOLERANCE,
) -> EventStoreResult:
    """落库：先写逐源台账，再由台账（含裁决）算生效值写 `corporate_event`。

    生效值只取决于台账里的源优先级，不取决于这批事件是谁写的、上次是谁写的——
    备源覆盖主源这类「写入顺序定胜负」在这里不可能发生。分歧不阻塞落库，但要返回。
    """
    if not events:
        return EventStoreResult()

    ledger = store_event_sources(conn, events)
    symbols = sorted({event.symbol for event in events})
    written, conflicts, changes = refresh_effective(
        conn, symbols, priority=priority, tolerance=tolerance
    )

    result = EventStoreResult(
        written=written,
        ledger_rows=sum(ledger.values()),
        conflicts=conflicts,
        sources=ledger,
        changed_dates_by_symbol=changes,
    )
    logger.info(
        "corporate_event 落库生效 {} 条 / 台账 {} 行（{}）",
        written,
        result.ledger_rows,
        ", ".join(f"{source}:{count}" for source, count in sorted(ledger.items())) or "无源标注",
    )
    pending = [item for item in conflicts if not item.adjudicated]
    if pending:
        logger.warning(
            "双源事件分歧 {} 项（生效值按源优先级 {} 取，清单非空需人工裁决）",
            len(pending),
            "/".join(priority),
        )
    return result


def refresh_effective(
    conn: Connection,
    symbols: Sequence[str],
    *,
    priority: tuple[str, ...] = SOURCE_PRIORITY,
    tolerance: float = AMOUNT_TOLERANCE,
) -> tuple[int, list[EventConflict], dict[str, list[date]]]:
    """由台账 + 裁决重算这些标的的全部生效行，返回 (生效行数, 分歧清单, 生效值有变的除息日)。

    生效表是台账的纯函数：重抓、裁决、人工改台账之后都可以整体重算，不需要知道「上次是谁写的」。
    变更日以生效值为基准算出来，直接就是因子重算区间的依据。
    """
    names = sorted({str(symbol) for symbol in symbols})
    if not names:
        return 0, [], {}
    observations = load_source_observations(conn, names)
    if not observations:
        return 0, [], {}

    effective: list[CorporateEvent] = []
    conflicts: list[EventConflict] = []
    for key in sorted(observations, key=lambda item: (item[0], item[1], item[2])):
        event, key_conflicts = resolve_observations(
            observations[key], priority=priority, tolerance=tolerance
        )
        effective.append(event)
        conflicts.extend(item for item in key_conflicts if not item.adjudicated)

    rows = [
        (
            event.symbol,
            event.ex_date,
            event.event_type,
            float(event.cash_per_share),
            float(event.share_ratio),
            float(event.alloc_price) if event.alloc_price is not None else None,
            float(event.alloc_ratio) if event.alloc_ratio is not None else None,
            event.announce_date,
            event.source,
        )
        for event in effective
    ]
    changes = detect_event_changes(conn, effective)
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO corporate_event (
                symbol, ex_date, event_type, cash_per_share, share_ratio,
                alloc_price, alloc_ratio, announce_date, source
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (symbol, ex_date, event_type) DO UPDATE SET
                cash_per_share = EXCLUDED.cash_per_share,
                share_ratio = EXCLUDED.share_ratio,
                alloc_price = EXCLUDED.alloc_price,
                alloc_ratio = EXCLUDED.alloc_ratio,
                announce_date = EXCLUDED.announce_date,
                source = EXCLUDED.source
            """,
            rows,
        )
    return len(rows), conflicts, changes


def list_conflicts(
    conn: Connection,
    *,
    symbols: list[str] | None = None,
    priority: tuple[str, ...] = SOURCE_PRIORITY,
    tolerance: float = AMOUNT_TOLERANCE,
    include_adjudicated: bool = False,
) -> list[EventConflict]:
    """从台账重算分歧清单——不落额外表，任何时候都能从数据本身复现。

    默认只回**待裁决**分歧；已裁决（生效值来自 `ruling`）的记录用 `include_adjudicated=True`
    取出来看，否则裁决过的标的会永远卡在门禁里，等于用「一直报错」掩盖「已经处理完」。
    """
    with conn.cursor() as cur:
        if symbols:
            cur.execute(
                "SELECT DISTINCT symbol FROM corporate_event_source WHERE symbol = ANY(%s)",
                (list(symbols),),
            )
        else:
            cur.execute("SELECT DISTINCT symbol FROM corporate_event_source")
        rows = [str(row[0]) for row in cur.fetchall()]
    if not rows:
        return []
    observations = load_source_observations(conn, rows)
    conflicts: list[EventConflict] = []
    for key in sorted(observations, key=lambda item: (item[0], item[1], item[2])):
        _, key_conflicts = resolve_observations(
            observations[key], priority=priority, tolerance=tolerance
        )
        conflicts.extend(key_conflicts)
    if include_adjudicated:
        return conflicts
    return [item for item in conflicts if not item.adjudicated]


def load_events(conn: Connection, symbol: str | None = None) -> list[CorporateEvent]:
    """从 corporate_event 表加载事件列表。"""
    with conn.cursor() as cur:
        if symbol:
            cur.execute(
                """
                SELECT symbol, ex_date, event_type, cash_per_share, share_ratio,
                       alloc_price, alloc_ratio, announce_date, source
                FROM corporate_event
                WHERE symbol = %s
                ORDER BY ex_date
                """,
                (symbol,),
            )
        else:
            cur.execute(
                """
                SELECT symbol, ex_date, event_type, cash_per_share, share_ratio,
                       alloc_price, alloc_ratio, announce_date, source
                FROM corporate_event
                ORDER BY symbol, ex_date
                """
            )

        events = []
        for row in cur.fetchall():
            events.append(
                CorporateEvent(
                    symbol=row[0],
                    ex_date=row[1],
                    event_type=row[2],
                    cash_per_share=Decimal(str(row[3])) if row[3] is not None else Decimal("0"),
                    share_ratio=Decimal(str(row[4])) if row[4] is not None else Decimal("0"),
                    alloc_price=Decimal(str(row[5])) if row[5] is not None else None,
                    alloc_ratio=Decimal(str(row[6])) if row[6] is not None else None,
                    announce_date=row[7],
                    source=row[8],
                )
            )

    return events


def _amount_tuple(cash: Any, share: Any, alloc_price: Any, alloc_ratio: Any) -> tuple:
    return (
        Decimal(str(cash)) if cash is not None else Decimal("0"),
        Decimal(str(share)) if share is not None else Decimal("0"),
        Decimal(str(alloc_price)) if alloc_price is not None else None,
        Decimal(str(alloc_ratio)) if alloc_ratio is not None else None,
    )


def detect_event_changes(
    conn: Connection,
    new_events: Sequence[CorporateEvent],
) -> dict[str, list[date]]:
    """对比「将要生效的事件」与本地生效表，返回受影响的 (symbol, [除息日])，用于触发因子重算。

    基准是生效值而不是供应商观测：裁决过的 key 生效值来自 `ruling`，拿观测去比会把每一轮重抓
    都记成变更、把重算区间虚报到最后一次裁决之前。落库是 upsert，只覆盖 `new_events` 里的 key，
    所以「本地有、这批没有」的行不算变更。
    """
    symbols = sorted({str(event.symbol) for event in new_events})
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, ex_date, event_type, cash_per_share, share_ratio,
                   alloc_price, alloc_ratio
            FROM corporate_event
            WHERE symbol = ANY(%s)
            """,
            (symbols,),
        )
        before = {
            (row[0], row[1], row[2]): _amount_tuple(row[3], row[4], row[5], row[6])
            for row in cur.fetchall()
        }
    after = {
        (event.symbol, event.ex_date, event.event_type): _amount_tuple(
            event.cash_per_share,
            event.share_ratio,
            event.alloc_price,
            event.alloc_ratio,
        )
        for event in new_events
    }
    post = dict(before)
    post.update(after)

    changed: dict[str, set[date]] = {}
    for key in set(before) | set(after):
        if before.get(key) != post.get(key):
            changed.setdefault(key[0], set()).add(key[1])
    out = {symbol: sorted(dates) for symbol, dates in sorted(changed.items())}
    if out:
        logger.warning("检测到 {} 只股票事件变更：{}", len(out), list(out.keys()))
    return out


# ---- 分歧影响分级（票 59 验收 5）----

# 「≥ 前收盘 1%」这条线是票面给的判据：能造成 >1% qfq 断点的分歧才值得占用人去查第三源，
# 剩下的留档可见。金额本身不可比——0.1 元对 3 元的票是 3.3% 的断点，对 100 元的票只有 0.1%。
IMPACT_BLOCKING_RATIO = 0.01
TIER_HIGH = "high"
TIER_LOW = "low"


def _field_factor(field: str, value: float, close: float | None) -> float | None:
    """该字段取值对应的调整系数（与 `calculate_adjustment_factor` 同一套定义）。"""
    if field == "cash_per_share":
        if close is None or close <= 0:
            return None
        return 1.0 - value / close
    if field == "share_ratio":
        return 1.0 / (1.0 + value)
    # 配股的 price/ratio 单看一个字段算不出系数（要两者同时）：返回 None 让调用方按高风险走
    return None


def conflict_impact(conflict: EventConflict, close_before_ex: float | None) -> float | None:
    """分歧在两源之间造成的 qfq 断点比例；判不出来返回 None（不得当成 0）。"""
    values = [float(value) for value in conflict.observed.values() if value is not None]
    if len(values) < 2:
        return None
    factors = [_field_factor(conflict.field, value, close_before_ex) for value in values]
    if any(factor is None or factor <= 0 for factor in factors):
        return None
    valid = [factor for factor in factors if factor is not None]
    low, high = min(valid), max(valid)
    return (high - low) / low


def conflict_tier(impact: float | None, threshold: float = IMPACT_BLOCKING_RATIO) -> str:
    """分级：`high` 必须第三源裁决，`low` 留档可见不阻塞。影响判不出来的按 high 走。"""
    return TIER_LOW if impact is not None and impact < threshold else TIER_HIGH
