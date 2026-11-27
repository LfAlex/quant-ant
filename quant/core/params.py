"""任务参数的共享校验。"""

from typing import Any


def bounded_int(
    value: Any,
    *,
    name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    """将值归一化为指定范围内的整数，拒绝布尔值和非整数小数。"""
    if maximum is None:
        message = f"{name} 必须是大于等于 {minimum} 的整数"
    else:
        message = f"{name} 必须是 {minimum}～{maximum} 的整数"
    if isinstance(value, bool):
        raise ValueError(message)
    try:
        normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(message)
    if normalized < minimum or (maximum is not None and normalized > maximum):
        raise ValueError(message)
    return normalized
