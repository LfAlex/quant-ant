"""单笔风险反算股数（手册 §12/§13/§20.1）。

仅作为「若按手册口径会买多少股」的对照实验，不进入默认回测；默认回测仍是
fixed_weight 仓位模型。黄金样例：S01 入场 20.00、ATR 0.80、前板低 18.60、
β=0.4 → 止损 18.28、风险 1.72；200,000 权益、2% 风险 → 2325 股，
20% 单股上限 → 2000 股。反例止损 19.40 → 6666 股（66.7% 仓位）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_LOT_SIZE = 100


def _round2(value: float) -> float:
    return round(value + 0.0, 2)


def atr_stop(entry_price: float, atr: float, mult: float) -> float:
    """ATR 止损：入场价 − mult × ATR14（短线 1.5、波段 2.5）。"""
    return _round2(entry_price - mult * atr)


def structure_stop(prior_low: float, atr: float, beta: float = 0.4) -> float:
    """结构止损：前侧摆动低点 − β × ATR（β 手册取 0.3–0.5）。"""
    return _round2(prior_low - beta * atr)


@dataclass(frozen=True)
class SizingResult:
    equity: float
    entry_price: float
    stop_price: float
    risk_ratio: float
    risk_per_share: float
    risk_amount: float
    raw_shares: int
    lot_shares: int
    cap_shares: int | None
    final_shares: int
    position_value: float
    position_pct: float
    raw_position_pct: float
    actual_risk_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "equity": self.equity,
            "entry_price": self.entry_price,
            "stop_price": self.stop_price,
            "risk_ratio": self.risk_ratio,
            "risk_per_share": self.risk_per_share,
            "risk_amount": self.risk_amount,
            "raw_shares": self.raw_shares,
            "lot_shares": self.lot_shares,
            "cap_shares": self.cap_shares,
            "final_shares": self.final_shares,
            "position_value": self.position_value,
            "position_pct": self.position_pct,
            "raw_position_pct": self.raw_position_pct,
            "actual_risk_pct": self.actual_risk_pct,
        }


def risk_per_trade_shares(
    equity: float,
    entry_price: float,
    stop_price: float,
    *,
    risk_ratio: float = 0.02,
    lot_size: int = DEFAULT_LOT_SIZE,
    max_position_pct: float | None = None,
) -> SizingResult:
    """股数 = 权益×风险比例 / 每股风险；可再受单股仓位上限约束。"""
    if equity <= 0 or entry_price <= 0:
        raise ValueError("equity 与 entry_price 必须为正")
    risk_per_share = entry_price - stop_price
    if risk_per_share <= 0:
        raise ValueError("止损价必须低于入场价")
    risk_amount = equity * risk_ratio
    raw_shares = int(risk_amount / risk_per_share)
    lot_shares = raw_shares // lot_size * lot_size
    cap_shares: int | None = None
    final_shares = lot_shares
    if max_position_pct is not None:
        cap_shares = int(equity * max_position_pct / entry_price / lot_size) * lot_size
        final_shares = min(lot_shares, cap_shares)
    position_value = round(final_shares * entry_price, 2)
    return SizingResult(
        equity=equity,
        entry_price=entry_price,
        stop_price=stop_price,
        risk_ratio=risk_ratio,
        risk_per_share=round(risk_per_share, 4),
        risk_amount=round(risk_amount, 2),
        raw_shares=raw_shares,
        lot_shares=lot_shares,
        cap_shares=cap_shares,
        final_shares=final_shares,
        position_value=position_value,
        position_pct=round(position_value / equity, 6),
        raw_position_pct=round(raw_shares * entry_price / equity, 6),
        actual_risk_pct=round(final_shares * risk_per_share / equity, 6),
    )


def golden_sample_s01() -> dict[str, Any]:
    """手册 §20.1 黄金样例与「不设上限」反例。"""
    atr = 0.80
    prior_low = 18.60
    stop = structure_stop(prior_low, atr, beta=0.4)
    sizing = risk_per_trade_shares(
        200_000,
        20.00,
        stop,
        risk_ratio=0.02,
        max_position_pct=0.20,
    )
    anti = risk_per_trade_shares(200_000, 20.00, 19.40, risk_ratio=0.02)
    return {
        "name": "S01 风险反算黄金样例",
        "entry_price": 20.00,
        "atr": atr,
        "prior_low": prior_low,
        "beta": 0.4,
        "stop_price": stop,
        "risk_per_share": _round2(20.00 - stop),
        "risk_pct_of_entry": round((20.00 - stop) / 20.00, 6),
        "sizing": sizing.to_dict(),
        "anti_example": {
            **anti.to_dict(),
            "note": "止损 19.40 时每股风险 0.60，风险反算 6666 股 = 66.7% 仓位；"
            "手册反例说明必须叠加单股仓位上限/d_max 准入",
        },
        "note": "默认回测为 fixed_weight 仓位模型，不使用本反算；本报告仅对照手册口径。",
    }
