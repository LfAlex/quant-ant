"""K 线训练生涯账户的纯计算规则。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal

CAREER_INITIAL_BALANCE = Decimal("10000")
CAREER_BANKRUPTCY_THRESHOLD = Decimal("1000")
CAREER_WINDFALL_THRESHOLD = Decimal("1000000000")
CAREER_MONEY_QUANTUM = Decimal("0.000000000001")

CareerResetReason = Literal["bankruptcy", "windfall"]


@dataclass(frozen=True)
class CareerSettlement:
    balance_before: Decimal
    training_return_pct: Decimal
    settled_balance: Decimal
    balance_after: Decimal
    reset_reason: CareerResetReason | None
    is_loss: bool


def settle_career(
    balance_before: Decimal | str | int | float,
    training_return_pct: Decimal | str | int | float,
) -> CareerSettlement:
    """按单局净收益率复利结算，并在触及阈值后重置当前可用余额。"""
    before = Decimal(str(balance_before))
    return_pct = Decimal(str(training_return_pct))
    with localcontext() as context:
        context.prec = 50
        settled = (before * (1 + return_pct / 100)).quantize(CAREER_MONEY_QUANTUM)
    reset_reason: CareerResetReason | None = None
    if settled < CAREER_BANKRUPTCY_THRESHOLD:
        reset_reason = "bankruptcy"
    elif settled >= CAREER_WINDFALL_THRESHOLD:
        reset_reason = "windfall"
    return CareerSettlement(
        balance_before=before,
        training_return_pct=return_pct,
        settled_balance=settled,
        balance_after=CAREER_INITIAL_BALANCE if reset_reason else settled,
        reset_reason=reset_reason,
        is_loss=return_pct < 0,
    )
