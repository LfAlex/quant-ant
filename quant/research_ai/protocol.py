"""研究协议、时间窗口与调仓频率的共享校验。"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import Any


class SnapshotError(ValueError):
    """快照创建失败的明确错误码；调用方不得静默回退到最新状态。"""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


@dataclass(frozen=True)
class ProtocolWindows:
    research_start: date
    research_end: date
    select_start: date
    select_end: date
    evaluation_end: date
    lockbox_start: date | None
    lockbox_end: date | None


def parse_date_pair(value: Any, field: str) -> tuple[date, date]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise SnapshotError("PROTOCOL_INVALID", f"{field} 必须是 [start, end]", {"field": field})
    try:
        start = date.fromisoformat(str(value[0]))
        end = date.fromisoformat(str(value[1]))
    except ValueError as exc:
        raise SnapshotError(
            "PROTOCOL_INVALID", f"{field} 日期格式必须为 YYYY-MM-DD", {"field": field}
        ) from exc
    if start > end:
        raise SnapshotError("PROTOCOL_INVALID", f"{field} 开始日不能晚于结束日", {"field": field})
    return start, end


def _parse_number(value: Any, field: str, *, minimum: float = 0.0, maximum: float | None = None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SnapshotError("PROTOCOL_INVALID", f"{field} 必须是数值", {"field": field})
    number = float(value)
    if not isfinite(number) or number < minimum or (maximum is not None and number > maximum):
        bounds = f"[{minimum}, {maximum}]" if maximum is not None else f">= {minimum}"
        raise SnapshotError("PROTOCOL_INVALID", f"{field} 必须在 {bounds}", {"field": field})
    return number


def normalize_protocol(protocol: Mapping[str, Any]) -> tuple[dict[str, Any], ProtocolWindows]:
    if not isinstance(protocol, Mapping):
        raise SnapshotError("PROTOCOL_INVALID", "protocol 必须是对象")
    required = (
        "research_window",
        "select_window",
        "fee_multiplier_stress",
        "min_coverage",
        "max_correlation",
        "seed",
    )
    missing = [field for field in required if field not in protocol]
    if missing:
        raise SnapshotError(
            "PROTOCOL_INVALID", f"协议缺少字段：{', '.join(missing)}", {"missing": missing}
        )

    research_start, research_end = parse_date_pair(protocol["research_window"], "research_window")
    select_start, select_end = parse_date_pair(protocol["select_window"], "select_window")
    if select_start <= research_end:
        raise SnapshotError(
            "PROTOCOL_INVALID",
            "select_window 必须晚于 research_window 结束日",
            {"field": "select_window"},
        )

    lockbox_start: date | None = None
    lockbox_end: date | None = None
    if protocol.get("lockbox_window") is not None:
        lockbox_start, lockbox_end = parse_date_pair(protocol["lockbox_window"], "lockbox_window")
        if lockbox_start <= select_end:
            raise SnapshotError(
                "PROTOCOL_INVALID",
                "lockbox_window 必须晚于 select_window 结束日",
                {"field": "lockbox_window"},
            )

    fee = protocol["fee_multiplier_stress"]
    if isinstance(fee, (list, tuple)):
        if not fee:
            raise SnapshotError(
                "PROTOCOL_INVALID",
                "fee_multiplier_stress 不能为空",
                {"field": "fee_multiplier_stress"},
            )
        for item in fee:
            _parse_number(item, "fee_multiplier_stress", minimum=0.0)
    else:
        _parse_number(fee, "fee_multiplier_stress", minimum=0.0)
    _parse_number(protocol["min_coverage"], "min_coverage", minimum=0.0, maximum=1.0)
    _parse_number(protocol["max_correlation"], "max_correlation", minimum=0.0, maximum=1.0)
    seed = protocol["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise SnapshotError("PROTOCOL_INVALID", "seed 必须是非负整数", {"field": "seed"})

    normalized = dict(protocol)
    evaluation_end = select_end
    if "shadow_window" in protocol:
        shadow_start, evaluation_end = parse_date_pair(protocol["shadow_window"], "shadow_window")
        if shadow_start <= select_end or (lockbox_start and evaluation_end >= lockbox_start):
            raise SnapshotError("PROTOCOL_INVALID", "模拟窗口必须在选择窗口之后且不与锁箱重叠")
        normalized["shadow_window"] = [shadow_start.isoformat(), evaluation_end.isoformat()]
    if protocol.get("agent") is True or "rebalance" in protocol:
        normalized["rebalance"] = resolve_rebalance(protocol)
    normalized["research_window"] = [research_start.isoformat(), research_end.isoformat()]
    normalized["select_window"] = [select_start.isoformat(), select_end.isoformat()]
    if lockbox_start is not None and lockbox_end is not None:
        normalized["lockbox_window"] = [lockbox_start.isoformat(), lockbox_end.isoformat()]
    return normalized, ProtocolWindows(
        research_start=research_start,
        research_end=research_end,
        select_start=select_start,
        select_end=select_end,
        evaluation_end=evaluation_end,
        lockbox_start=lockbox_start,
        lockbox_end=lockbox_end,
    )


def resolve_rebalance(protocol: Mapping[str, Any], fallback: str = "monthly") -> str:
    default = "daily" if protocol.get("agent") is True else fallback
    frequency = protocol.get("rebalance", default)
    if frequency not in ("daily", "weekly", "monthly"):
        raise SnapshotError("PROTOCOL_INVALID", "调仓频率无效")
    return frequency
