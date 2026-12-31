"""Price triggers and grouped exit conditions."""

from decimal import Decimal
from typing import Any

from quant.matcher import BarData


def _ema(values: list[float], span: int) -> list[float]:
    multiplier = 2 / (span + 1)
    result: list[float] = []
    current = values[0]
    for value in values:
        current = value * multiplier + current * (1 - multiplier)
        result.append(current)
    return result


def macd_histogram(closes: list[float]) -> list[float]:
    fast = _ema(closes, 12)
    slow = _ema(closes, 26)
    macd = [f - s for f, s in zip(fast, slow, strict=False)]
    signal = _ema(macd, 9)
    return [m - s for m, s in zip(macd, signal, strict=False)]


def satisfied_modes(conditions: list[Any], triggered_keys: set[str]) -> tuple[bool, set[str]]:
    """按条件连接符求值：or 开启新组，组内 and；任一组成立即该组条件生效。"""
    groups: list[list[str]] = []
    for condition in conditions:
        if not groups or condition.join == "or":
            groups.append([condition.mode])
        else:
            groups[-1].append(condition.mode)
    active: set[str] = set()
    for group in groups:
        if set(group).issubset(triggered_keys):
            active.update(group)
    return bool(active), active


def stop_fill_price(bar: BarData, trigger: Decimal) -> Decimal:
    """触发价成交；跳空越过触发价时按开盘价成交（更不利方向）。"""
    return min(bar.open, trigger)
