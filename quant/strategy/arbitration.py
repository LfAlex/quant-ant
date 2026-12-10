"""多策略同日同标的仲裁（手册 §35.2）。

同一标的同一天收到多条策略信号时，按 score 降序 → 策略优先级降序 →
请求风险从小到大排序，先执行第一条，其余记 `suppressed`；可选全局剩余风险预算，
超预算的赢家同样记 `suppressed`。排序键不可颠倒。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any


@dataclass(frozen=True)
class CandidateSignal:
    """一条待仲裁信号。priority 越大越优先；requested_risk 为占总权益比例。"""

    strategy: str
    symbol: str
    trade_date: date
    score: float
    priority: int = 0
    requested_risk: float = 0.0
    weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "symbol": self.symbol,
            "trade_date": self.trade_date.isoformat(),
            "score": self.score,
            "priority": self.priority,
            "requested_risk": self.requested_risk,
            "weight": self.weight,
        }


@dataclass(frozen=True)
class SuppressedSignal:
    candidate: CandidateSignal
    reason: str
    winner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.candidate.to_dict(),
            "event": "suppressed",
            "reason": self.reason,
            "winner": self.winner,
        }


@dataclass(frozen=True)
class ArbitrationResult:
    selected: list[CandidateSignal] = field(default_factory=list)
    suppressed: list[SuppressedSignal] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {"selected": len(self.selected)}
        for item in self.suppressed:
            counts[item.reason] = counts.get(item.reason, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": [item.to_dict() for item in self.selected],
            "suppressed": [item.to_dict() for item in self.suppressed],
            "counts": self.counts,
        }


def _sort_key(item: CandidateSignal) -> tuple[float, int, float, str]:
    return (-item.score, -item.priority, item.requested_risk, item.strategy)


def arbitrate_signals(
    candidates: list[CandidateSignal],
    *,
    risk_budget: float | None = None,
) -> ArbitrationResult:
    """同日同标的取一条；随后按剩余风险预算裁剪。"""
    grouped: dict[tuple[date, str], list[CandidateSignal]] = {}
    for item in candidates:
        grouped.setdefault((item.trade_date, item.symbol), []).append(item)

    winners: list[CandidateSignal] = []
    suppressed: list[SuppressedSignal] = []
    for group in grouped.values():
        ordered = sorted(group, key=_sort_key)
        winner = ordered[0]
        winners.append(winner)
        for loser in ordered[1:]:
            suppressed.append(
                SuppressedSignal(loser, reason="duplicate_signal", winner=winner.strategy)
            )

    if risk_budget is not None:
        if risk_budget < 0:
            raise ValueError("risk_budget 不能为负")
        remaining = float(risk_budget)
        accepted: list[CandidateSignal] = []
        for item in sorted(winners, key=_sort_key):
            if item.requested_risk <= remaining + 1e-12:
                accepted.append(item)
                remaining -= item.requested_risk
            else:
                suppressed.append(SuppressedSignal(item, reason="risk_budget"))
        winners = accepted

    winners = sorted(winners, key=_sort_key)
    suppressed = sorted(
        suppressed,
        key=lambda item: (
            item.candidate.trade_date,
            item.candidate.symbol,
            _sort_key(item.candidate),
        ),
    )
    return ArbitrationResult(selected=winners, suppressed=suppressed)
