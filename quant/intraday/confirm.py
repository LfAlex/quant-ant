"""盘中确认执行器（票 46）。

读取 T 日 `next_day_confirm` 条件表，在 T+1 分钟快照上判定确认/放弃，
并把输入快照、规则检查与结果写入 `confirm_event`。

边界：
- 只观察，不下单；下单由 P3 网关负责；
- replay 只用历史分钟线，live 必须显式注入可用实时源，未配置即禁用；
- 实时判定只使用观察时点之前的盘中累计指标，不读取 T+1 收盘或 realized 字段。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any, Protocol, cast
from zoneinfo import ZoneInfo

import pandas as pd
from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.data.minute_store import empty_minute_frame, normalize_minute_frame
from quant.intraday.strategy import (
    IntradayContext,
    IntradayFrequency,
    IntradaySnapshot,
    frame_to_snapshots,
    resample_bars,
)

_LOCAL_TZ = ZoneInfo("Asia/Shanghai")


class ConfirmMode(StrEnum):
    REPLAY = "replay"
    LIVE = "live"


class Decision(StrEnum):
    CONFIRMED = "confirmed"
    ABANDONED = "abandoned"


class LiveSourceUnavailable(RuntimeError):
    """实时源未配置或不可用：live 模式明确禁用。"""


@dataclass(frozen=True)
class SymbolReference:
    """T 日收盘后已知的参考值，盘中判定只允许使用这些值。"""

    prev_close: float
    prev_amount: float

    def __post_init__(self) -> None:
        if self.prev_close <= 0:
            raise ValueError("prev_close 必须为正")
        if self.prev_amount < 0:
            raise ValueError("prev_amount 不能为负")


@dataclass(frozen=True)
class Candidate:
    signal_date: date
    strategy_id: int
    symbol: str
    conditions: dict[str, Any]
    stats: dict[str, Any] = field(default_factory=dict)
    candidate_reason: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> Candidate:
        signal_date = row["trade_date"]
        if isinstance(signal_date, str):
            signal_date = date.fromisoformat(signal_date)
        return cls(
            signal_date=signal_date,
            strategy_id=int(row["strategy_id"]),
            symbol=str(row["symbol"]).upper(),
            conditions=dict(row.get("conditions") or {}),
            stats=dict(row.get("stats") or {}),
            candidate_reason=list(row.get("candidate_reason") or []),
        )


@dataclass(frozen=True)
class ConfirmParams:
    observation_start: time = time(9, 30)
    decision_deadline: time = time(10, 0)
    observation_end: time = time(14, 57)
    vwap_tolerance: float = 0.0
    require_vwap_hold: bool = True
    min_bars: int = 1
    frequency: IntradayFrequency = IntradayFrequency.M1

    def __post_init__(self) -> None:
        if not (self.observation_start <= self.decision_deadline <= self.observation_end):
            raise ValueError("时间需满足 观察开始 <= 决策截止 <= 观察结束")
        if self.vwap_tolerance < 0:
            raise ValueError("vwap_tolerance 不能为负")
        if self.min_bars < 1:
            raise ValueError("min_bars 至少为 1")


@dataclass(frozen=True)
class ConfirmEvent:
    signal_date: date
    trade_date: date
    strategy_id: int
    symbol: str
    mode: ConfirmMode
    decision: Decision
    rule: str
    observed_at: datetime
    snapshot: dict[str, Any]
    checks: dict[str, Any]
    reason: str

    @property
    def key(self) -> tuple[date, int, str, str]:
        return (self.trade_date, self.strategy_id, self.symbol, self.mode.value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "trade_date": self.trade_date.isoformat(),
            "strategy_id": self.strategy_id,
            "symbol": self.symbol,
            "mode": self.mode.value,
            "decision": self.decision.value,
            "rule": self.rule,
            "observed_at": self.observed_at.isoformat(),
            "snapshot": jsonable(self.snapshot),
            "checks": jsonable(self.checks),
            "reason": self.reason,
        }


def _check(
    rule: str,
    passed: bool | None,
    observed: float | None,
    threshold: Any,
    detail: str,
) -> dict[str, Any]:
    return {
        "rule": rule,
        "passed": passed,
        "observed": observed,
        "threshold": threshold,
        "detail": detail,
    }


def check_open_gap(context: IntradayContext, conditions: Mapping[str, Any]) -> dict[str, Any]:
    bounds = conditions.get("open_gap_range")
    gap = context.open_gap
    if not bounds or len(bounds) != 2 or gap is None:
        return _check("open_gap", None, gap, bounds, "缺少跳空区间或前收")
    low, high = float(bounds[0]), float(bounds[1])
    passed = low <= gap <= high
    return _check(
        "open_gap",
        passed,
        gap,
        [low, high],
        f"开盘跳空 {gap:.4%} 是否落在 [{low:.2%}, {high:.2%}]",
    )


def check_money_rate(context: IntradayContext, conditions: Mapping[str, Any]) -> dict[str, Any]:
    threshold = conditions.get("money_rate_min")
    projected = context.projected_money_rate
    if threshold is None or projected is None:
        return _check("money_rate", None, projected, threshold, "缺少量比阈值或前日成交额")
    minimum = float(threshold)
    passed = projected >= minimum
    return _check(
        "money_rate",
        passed,
        projected,
        minimum,
        f"盘中量比投影 {projected:.4f} 是否不低于 {minimum:.4f}",
    )


def check_intraday_hold(context: IntradayContext, conditions: Mapping[str, Any]) -> dict[str, Any]:
    enabled = bool(conditions.get("intraday_confirm", True))
    price = context.last.close if context.last is not None else None
    prev_close = context.prev_close
    if not enabled:
        return _check("intraday_hold", True, price, prev_close, "条件未要求收盘不破前收")
    if price is None or prev_close is None:
        return _check("intraday_hold", None, price, prev_close, "缺少现价或前收")
    passed = price >= prev_close
    return _check(
        "intraday_hold",
        passed,
        price,
        prev_close,
        f"现价 {price:.3f} 是否不低于前收 {prev_close:.3f}",
    )


def check_vwap(context: IntradayContext, params: ConfirmParams) -> dict[str, Any]:
    price = context.last.close if context.last is not None else None
    vwap = context.vwap
    if not params.require_vwap_hold:
        return _check("vwap_hold", True, price, vwap, "未要求均价确认")
    if price is None or vwap is None:
        return _check("vwap_hold", None, price, vwap, "缺少现价或均价")
    floor = vwap * (1 - params.vwap_tolerance)
    passed = price >= floor
    return _check(
        "vwap_hold",
        passed,
        price,
        floor,
        f"现价 {price:.3f} 是否不低于均价下沿 {floor:.3f}",
    )


def evaluate_checks(
    context: IntradayContext,
    conditions: Mapping[str, Any],
    params: ConfirmParams,
) -> dict[str, Any]:
    return {
        "open_gap": check_open_gap(context, conditions),
        "money_rate": check_money_rate(context, conditions),
        "intraday_hold": check_intraday_hold(context, conditions),
        "vwap_hold": check_vwap(context, params),
    }


@dataclass
class _CandidateState:
    candidate: Candidate
    reference: SymbolReference | None
    context: IntradayContext
    checks: dict[str, Any] = field(default_factory=dict)
    decided: ConfirmEvent | None = None

    @property
    def decided_bool(self) -> bool:
        return self.decided is not None


class ConfirmSession:
    """逐快照推进的确认状态机；replay 与 live 共用。"""

    def __init__(
        self,
        candidates: Sequence[Candidate],
        references: Mapping[str, SymbolReference],
        *,
        trade_date: date,
        params: ConfirmParams | None = None,
        mode: ConfirmMode = ConfirmMode.REPLAY,
        labels: Mapping[str, Any] | None = None,
    ) -> None:
        self.trade_date = trade_date
        self.params = params or ConfirmParams()
        self.mode = mode
        self.labels = dict(labels or {})
        self._states: dict[tuple[int, str], _CandidateState] = {}
        for candidate in candidates:
            reference = references.get(candidate.symbol)
            context = IntradayContext(
                candidate.symbol,
                prev_close=reference.prev_close if reference else None,
                prev_amount=reference.prev_amount if reference else None,
            )
            state = _CandidateState(candidate, reference, context)
            self._states[(candidate.strategy_id, candidate.symbol)] = state
        self._events: list[ConfirmEvent] = []

    @property
    def events(self) -> list[ConfirmEvent]:
        return list(self._events)

    def feed(self, snapshot: IntradaySnapshot) -> list[ConfirmEvent]:
        new_events: list[ConfirmEvent] = []
        moment = snapshot.datetime
        if moment.date() != self.trade_date:
            return new_events
        if not (self.params.observation_start <= moment.time() <= self.params.observation_end):
            return new_events
        symbol = snapshot.symbol.upper()
        for state in self._states.values():
            if state.candidate.symbol != symbol or state.decided_bool:
                continue
            if state.context.last is not None and moment <= state.context.last.datetime:
                continue
            state.context.update(snapshot)
            if state.context.bars_seen < self.params.min_bars:
                continue
            state.checks = evaluate_checks(state.context, state.candidate.conditions, self.params)
            event = self._decide(state, snapshot)
            if event is not None:
                state.decided = event
                self._events.append(event)
                new_events.append(event)
        return new_events

    def _decide(self, state: _CandidateState, snapshot: IntradaySnapshot) -> ConfirmEvent | None:
        checks = state.checks
        gap = checks["open_gap"]
        hold = checks["intraday_hold"]
        vwap = checks["vwap_hold"]
        money = checks["money_rate"]

        if state.reference is None:
            return self._event(
                state,
                Decision.ABANDONED,
                "missing_reference",
                "缺少 T 日收盘参考值，无法确认",
                snapshot,
            )
        if gap["passed"] is False:
            return self._event(
                state,
                Decision.ABANDONED,
                "open_gap",
                f"开盘跳空 {gap['observed']:.4%} 不在条件区间",
                snapshot,
            )
        if vwap["passed"] is False:
            return self._event(
                state,
                Decision.ABANDONED,
                "vwap_break",
                f"现价 {vwap['observed']:.3f} 跌破均价下沿 {vwap['threshold']:.3f}",
                snapshot,
            )
        if snapshot.datetime.time() >= self.params.decision_deadline:
            if money["passed"] is not True:
                return self._event(
                    state,
                    Decision.ABANDONED,
                    "money_rate",
                    f"量比投影 {money['observed']} 低于阈值 {money['threshold']}",
                    snapshot,
                )
            if hold["passed"] is not True:
                return self._event(
                    state,
                    Decision.ABANDONED,
                    "intraday_hold",
                    f"决策时点现价 {hold['observed']:.3f} 跌破前收 {hold['threshold']:.3f}",
                    snapshot,
                )
            if gap["passed"] and hold["passed"] and vwap["passed"] and money["passed"]:
                return self._event(
                    state,
                    Decision.CONFIRMED,
                    "conditions_met",
                    "跳空、量比、前收与均价条件在决策截止时全部满足",
                    snapshot,
                )
        return None

    def _event(
        self,
        state: _CandidateState,
        decision: Decision,
        rule: str,
        reason: str,
        snapshot: IntradaySnapshot,
    ) -> ConfirmEvent:
        payload = state.context.to_dict()
        payload.update(
            {
                "datetime": snapshot.datetime.isoformat(),
                "metric_scope": "intraday",
                "frequency": self.params.frequency.value,
                "source": self.mode.value,
            }
        )
        payload.update(self.labels)
        return ConfirmEvent(
            signal_date=state.candidate.signal_date,
            trade_date=self.trade_date,
            strategy_id=state.candidate.strategy_id,
            symbol=state.candidate.symbol,
            mode=self.mode,
            decision=decision,
            rule=rule,
            observed_at=snapshot.datetime,
            snapshot=payload,
            checks=state.checks,
            reason=reason,
        )

    def finalize(self) -> list[ConfirmEvent]:
        pending = [state for state in self._states.values() if not state.decided_bool]
        for state in pending:
            if state.reference is None:
                event = self._final_event(
                    state, "missing_reference", "缺少 T 日收盘参考值，无法确认"
                )
            elif state.context.last is None:
                event = self._final_event(state, "missing_data", "决策时段内没有分钟快照")
            elif state.context.last.datetime.time() < self.params.decision_deadline:
                event = self._final_event(
                    state,
                    "incomplete_session",
                    "分钟数据在决策截止前结束，无法完成确认",
                )
            else:
                event = self._final_event(state, "timeout", "观察结束仍不满足确认条件")
            state.decided = event
            self._events.append(event)
        return [state.decided for state in pending if state.decided is not None]

    def _final_event(self, state: _CandidateState, rule: str, reason: str) -> ConfirmEvent:
        moment = (
            state.context.last.datetime
            if state.context.last is not None
            else datetime.combine(self.trade_date, self.params.observation_start)
        )
        payload = state.context.to_dict()
        payload.update(
            {
                "datetime": moment.isoformat(),
                "metric_scope": "intraday",
                "frequency": self.params.frequency.value,
                "source": self.mode.value,
                "no_snapshot": state.context.last is None,
            }
        )
        payload.update(self.labels)
        return ConfirmEvent(
            signal_date=state.candidate.signal_date,
            trade_date=self.trade_date,
            strategy_id=state.candidate.strategy_id,
            symbol=state.candidate.symbol,
            mode=self.mode,
            decision=Decision.ABANDONED,
            rule=rule,
            observed_at=moment,
            snapshot=payload,
            checks=state.checks,
            reason=reason,
        )


class ConfirmStore(Protocol):
    def load_candidates(
        self, signal_date: date, strategy_id: int | None = None
    ) -> list[Candidate]: ...

    def save_events(self, events: Sequence[ConfirmEvent]) -> int: ...


class InMemoryConfirmStore:
    def __init__(self, candidates: Sequence[Candidate] = ()) -> None:
        self.candidates = list(candidates)
        self.events: dict[tuple[date, int, str, str], ConfirmEvent] = {}

    def load_candidates(self, signal_date: date, strategy_id: int | None = None) -> list[Candidate]:
        return [
            candidate
            for candidate in self.candidates
            if candidate.signal_date == signal_date
            and (strategy_id is None or candidate.strategy_id == strategy_id)
        ]

    def save_events(self, events: Sequence[ConfirmEvent]) -> int:
        for event in events:
            self.events[event.key] = event
        return len(events)


class PgConfirmStore:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def load_candidates(self, signal_date: date, strategy_id: int | None = None) -> list[Candidate]:
        # 不读取 realized：盘中判定禁止使用 T+1 收盘结果。
        sql = """
            SELECT trade_date, strategy_id, symbol,
                   candidate_reason, conditions, stats
            FROM next_day_confirm
            WHERE trade_date = %s
        """
        params: list[Any] = [signal_date]
        if strategy_id is not None:
            sql += " AND strategy_id = %s"
            params.append(strategy_id)
        sql += " ORDER BY strategy_id, symbol"
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [
            Candidate.from_mapping(
                {
                    "trade_date": row[0],
                    "strategy_id": row[1],
                    "symbol": row[2],
                    "candidate_reason": row[3],
                    "conditions": row[4],
                    "stats": row[5],
                }
            )
            for row in rows
        ]

    def save_events(self, events: Sequence[ConfirmEvent]) -> int:
        if not events:
            return 0
        with self.conn.cursor() as cur:
            for event in events:
                cur.execute(
                    """
                    INSERT INTO confirm_event
                      (signal_date, trade_date, strategy_id, symbol, mode,
                       decision, rule, observed_at, snapshot, checks, reason, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (trade_date, strategy_id, symbol, mode) DO UPDATE SET
                      signal_date = EXCLUDED.signal_date,
                      decision = EXCLUDED.decision,
                      rule = EXCLUDED.rule,
                      observed_at = EXCLUDED.observed_at,
                      snapshot = EXCLUDED.snapshot,
                      checks = EXCLUDED.checks,
                      reason = EXCLUDED.reason,
                      updated_at = now()
                    """,
                    (
                        event.signal_date,
                        event.trade_date,
                        event.strategy_id,
                        event.symbol,
                        event.mode.value,
                        event.decision.value,
                        event.rule,
                        _aware(event.observed_at),
                        _json_text(event.snapshot),
                        _json_text(event.checks),
                        event.reason,
                    ),
                )
        return len(events)


class RealtimeSource(Protocol):
    def available(self) -> bool: ...

    def snapshots(self) -> Iterable[IntradaySnapshot]: ...


class StaticRealtimeSource:
    """按顺序回放快照的实时源；用于测试或行情适配器注入。"""

    def __init__(self, snapshots: Iterable[IntradaySnapshot], *, available: bool = True) -> None:
        self._snapshots = list(snapshots)
        self._available = available

    def available(self) -> bool:
        return self._available

    def snapshots(self) -> Iterable[IntradaySnapshot]:
        return iter(self._snapshots)


class UnavailableRealtimeSource:
    def __init__(self, reason: str) -> None:
        self.reason = reason

    def available(self) -> bool:
        return False

    def snapshots(self) -> Iterable[IntradaySnapshot]:
        raise LiveSourceUnavailable(self.reason)


def build_realtime_source(settings: Any) -> RealtimeSource:
    url = getattr(settings, "intraday_realtime_url", None)
    if not url:
        return UnavailableRealtimeSource(
            "未配置实时行情源（QUANT_INTRADAY_REALTIME_URL），live 模式已禁用"
        )
    return UnavailableRealtimeSource(f"实时行情源 {url} 尚未接入适配器，live 模式已禁用")


@dataclass(frozen=True)
class ConfirmRun:
    signal_date: date
    trade_date: date
    mode: ConfirmMode
    candidates: int
    events: list[ConfirmEvent]
    persisted: int

    @property
    def confirmed(self) -> int:
        return sum(1 for event in self.events if event.decision == Decision.CONFIRMED)

    @property
    def abandoned(self) -> int:
        return sum(1 for event in self.events if event.decision == Decision.ABANDONED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_date": self.signal_date.isoformat(),
            "trade_date": self.trade_date.isoformat(),
            "mode": self.mode.value,
            "metric_scope": "intraday",
            "daily_metrics_used": False,
            "candidates": self.candidates,
            "confirmed": self.confirmed,
            "abandoned": self.abandoned,
            "persisted": self.persisted,
            "events": [event.to_dict() for event in self.events],
        }


class ConfirmExecutor:
    """执行器只观察与落审计事件，不产生订单。"""

    def __init__(
        self,
        store: ConfirmStore,
        params: ConfirmParams | None = None,
    ) -> None:
        self.store = store
        self.params = params or ConfirmParams()

    def replay(
        self,
        *,
        signal_date: date,
        trade_date: date,
        bars: pd.DataFrame,
        references: Mapping[str, SymbolReference],
        strategy_id: int | None = None,
        persist: bool = True,
        labels: Mapping[str, Any] | None = None,
    ) -> ConfirmRun:
        candidates = self.store.load_candidates(signal_date, strategy_id)
        session = ConfirmSession(
            candidates,
            references,
            trade_date=trade_date,
            params=self.params,
            mode=ConfirmMode.REPLAY,
            labels=labels,
        )
        prepared = self._prepare(bars, trade_date)
        for snapshot in frame_to_snapshots(prepared):
            session.feed(snapshot)
        session.finalize()
        events = session.events
        persisted = self.store.save_events(events) if persist else 0
        return ConfirmRun(
            signal_date, trade_date, ConfirmMode.REPLAY, len(candidates), events, persisted
        )

    def run_live(
        self,
        *,
        signal_date: date,
        trade_date: date,
        references: Mapping[str, SymbolReference],
        source: RealtimeSource | None,
        strategy_id: int | None = None,
        persist: bool = True,
    ) -> ConfirmRun:
        if source is None or not source.available():
            reason = getattr(source, "reason", "未注入实时行情源")
            raise LiveSourceUnavailable(f"live 模式已禁用：{reason}")
        candidates = self.store.load_candidates(signal_date, strategy_id)
        session = ConfirmSession(
            candidates,
            references,
            trade_date=trade_date,
            params=self.params,
            mode=ConfirmMode.LIVE,
        )
        for snapshot in source.snapshots():
            if snapshot.datetime.date() != trade_date:
                continue
            session.feed(snapshot)
        session.finalize()
        events = session.events
        persisted = self.store.save_events(events) if persist else 0
        return ConfirmRun(
            signal_date, trade_date, ConfirmMode.LIVE, len(candidates), events, persisted
        )

    def _prepare(self, bars: pd.DataFrame, trade_date: date) -> pd.DataFrame:
        if bars is None or bars.empty:
            return empty_minute_frame()
        prepared = normalize_minute_frame(bars)
        prepared = cast(pd.DataFrame, prepared[prepared["datetime"].dt.date == trade_date])
        return resample_bars(prepared, self.params.frequency)


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=_LOCAL_TZ)
    return moment.astimezone(_LOCAL_TZ)


def _json_text(value: Any) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False)


__all__ = [
    "Candidate",
    "ConfirmEvent",
    "ConfirmExecutor",
    "ConfirmMode",
    "ConfirmParams",
    "ConfirmRun",
    "ConfirmSession",
    "ConfirmStore",
    "Decision",
    "InMemoryConfirmStore",
    "LiveSourceUnavailable",
    "PgConfirmStore",
    "RealtimeSource",
    "StaticRealtimeSource",
    "SymbolReference",
    "UnavailableRealtimeSource",
    "build_realtime_source",
    "check_intraday_hold",
    "check_money_rate",
    "check_open_gap",
    "check_vwap",
    "evaluate_checks",
]
