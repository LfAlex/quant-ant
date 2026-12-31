"""Lot-aligned portfolio sizing shared by both rebalance modes."""


def target_shares(weight: float, equity: float, price: float, lot: int) -> int:
    return int(weight * equity / price / lot) * lot


def affordable_shares(cash: float, price: float, cost_rate: float, lot: int) -> int:
    return int(cash / (price * (1 + cost_rate)) / lot) * lot
