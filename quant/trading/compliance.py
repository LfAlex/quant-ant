"""合规红线预检、Kill Switch 与全链路审计（票 49）。

六类 P5 红线硬编码，不提供运行时配置开关；规则变更必须改代码走评审：

1. 9:20–9:25 / 14:57–15:00 不接受撤单；
2. 撤单笔数 / 申报笔数 ≥ 50%（虚假申报）；
3. 涨停价挂大单再撤（维持涨跌停）；
4. 挂单 ≥ 10 分钟且成交 < 70% 再撤（维持涨跌停）；
5. 任意 3 分钟涨跌 ≥ 4%（上证 50 为 2%）时的大额顺势/反向申报（拉抬打压）；
6. 关联账户对倒占全天成交 ≥ 10%、收盘集合竞价 ≥ 30%（自买自卖）。

时间窗口按 Asia/Shanghai 判定。`PreTradeRisk` 可在标准五条规则前调用本模块；
`GuardedGateway` 在 Kill Switch 触发后拒绝所有下单/撤单。
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from quant.matcher import OrderSide
from quant.trading.gateway import GatewayError, GatewayStatus

CN_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_AUDIT_PATH = Path("data/audit/trading.jsonl")

NO_CANCEL_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(9, 20), time(9, 25)),
    (time(14, 57), time(15, 0)),
)
CANCEL_RATIO_LIMIT = 0.50
LARGE_ORDER_NOTIONAL = Decimal("1000000")
LARGE_ORDER_QUANTITY = 300_000
UNFILLED_MINUTES = 10.0
UNFILLED_FILL_RATIO = 0.70
PULL_WINDOW = timedelta(minutes=3)
PULL_MAIN_THRESHOLD = 0.04
PULL_SSE50_THRESHOLD = 0.02
PULL_REVERSE_QUANTITY = 100_000
PULL_REVERSE_NOTIONAL = Decimal("1000000")
REVERSE_CUTOFF = time(10, 0)
WASH_DAY_RATIO = 0.10
WASH_AUCTION_RATIO = 0.30

CODE_CANCEL_WINDOW = "NO_CANCEL_WINDOW"
CODE_CANCEL_RATIO = "CANCEL_RATIO_50"
CODE_LIMIT_UP_CANCEL = "LIMIT_UP_LARGE_CANCEL"
CODE_UNFILLED_CANCEL = "UNFILLED_10MIN_CANCEL"
CODE_PULL_PRESS = "PULL_PRESS_3MIN"
CODE_WASH_TRADE = "WASH_TRADE_10PCT"
CODE_KILL_SWITCH = "KILL_SWITCH_ACTIVE"

RULE_NAMES = {
    CODE_CANCEL_WINDOW: "集合竞价不可撤单",
    CODE_CANCEL_RATIO: "撤单比例红线",
    CODE_LIMIT_UP_CANCEL: "涨停大单撤单",
    CODE_UNFILLED_CANCEL: "长期低成交撤单",
    CODE_PULL_PRESS: "三分钟拉抬打压",
    CODE_WASH_TRADE: "关联账户对倒",
    CODE_KILL_SWITCH: "Kill Switch",
}


class ComplianceAction(StrEnum):
    SUBMIT = "submit"
    CANCEL = "cancel"


class ComplianceError(GatewayError):
    """合规预检错误基类。"""


class ComplianceRejected(ComplianceError):
    """合规预检拒绝，携带完整判定。"""

    def __init__(self, decision: ComplianceDecision) -> None:
        self.decision = decision
        super().__init__(f"合规预检拒绝：{decision.reason_text}")


class TradingHalted(ComplianceError):
    """Kill Switch 已触发，禁止下单。"""

    def __init__(self, state: KillSwitchState) -> None:
        self.state = state
        super().__init__(f"Kill Switch 已触发（{state.source}）：{state.reason}")


@dataclass(frozen=True)
class ComplianceViolation:
    code: str
    message: str
    observed: float
    limit: float

    @property
    def rule(self) -> str:
        return RULE_NAMES.get(self.code, self.code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "rule": self.rule,
            "message": self.message,
            "observed": self.observed,
            "limit": self.limit,
        }


@dataclass(frozen=True)
class ComplianceDecision:
    approved: bool
    action: str
    as_of: datetime
    violations: tuple[ComplianceViolation, ...] = ()
    checked: tuple[str, ...] = ()

    @property
    def rejected(self) -> bool:
        return not self.approved

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(v.code for v in self.violations)

    @property
    def reason_text(self) -> str:
        return "；".join(v.message for v in self.violations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "action": self.action,
            "as_of": self.as_of.isoformat(),
            "codes": list(self.codes),
            "violations": [v.to_dict() for v in self.violations],
            "checked": list(self.checked),
        }


@dataclass(frozen=True)
class ComplianceContext:
    """预检所需的市场/订单上下文；缺失字段对应规则跳过。"""

    as_of: datetime | None = None
    limit_up_price: Decimal | None = None
    canceled_orders: int = 0
    submitted_orders: int = 0
    order_age_minutes: float = 0.0
    fill_ratio: float = 1.0
    is_sse50: bool = False
    price_history: tuple[tuple[datetime, float], ...] = ()
    related_volume: float = 0.0
    total_volume: float = 0.0
    auction_related_volume: float = 0.0
    auction_total_volume: float = 0.0


def _as_cn(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ)


def in_no_cancel_window(as_of: datetime) -> bool:
    """交易所时区判定；窗口左闭右开，9:25:00/15:00:00 本身允许撤单。"""
    moment = _as_cn(as_of).time().replace(tzinfo=None)
    return any(start <= moment < end for start, end in NO_CANCEL_WINDOWS)


def _side_value(order: Any) -> str:
    side = getattr(order, "side", None)
    return side.value if isinstance(side, OrderSide) else str(side).lower()


def _order_price(order: Any) -> Decimal | None:
    price = getattr(order, "price", None)
    if price is None:
        return None
    return Decimal(str(price))


def _order_value(order: Any, fallback: Decimal | None) -> Decimal:
    price = _order_price(order) or fallback
    if price is None:
        return Decimal(0)
    return price * int(getattr(order, "quantity", 0))


def _three_minute_return(
    prices: tuple[tuple[datetime, float], ...],
    as_of: datetime,
) -> float | None:
    moment = _as_cn(as_of)
    cutoff = moment - PULL_WINDOW
    points = sorted(
        (_as_cn(timestamp), float(price))
        for timestamp, price in prices
        if cutoff <= _as_cn(timestamp) <= moment and float(price) > 0
    )
    if len(points) < 2:
        return None
    first, last = points[0][1], points[-1][1]
    return (last - first) / first


class ComplianceChecker:
    """无状态红线预检；收集所有命中项，不短路。"""

    def check(
        self,
        order: Any,
        action: ComplianceAction | str,
        context: ComplianceContext,
    ) -> ComplianceDecision:
        action = ComplianceAction(action)
        as_of = _as_cn(context.as_of or datetime.now(CN_TZ))
        side = _side_value(order)
        quantity = int(getattr(order, "quantity", 0))
        value = _order_value(order, context.limit_up_price)

        violations: list[ComplianceViolation] = []
        checked: list[str] = []

        checked.append(CODE_CANCEL_RATIO)
        if context.submitted_orders > 0:
            ratio = max(context.canceled_orders, 0) / context.submitted_orders
            if ratio >= CANCEL_RATIO_LIMIT:
                violations.append(
                    ComplianceViolation(
                        CODE_CANCEL_RATIO,
                        f"撤单比例 {ratio:.2%}（{context.canceled_orders}/"
                        f"{context.submitted_orders}）达到 {CANCEL_RATIO_LIMIT:.0%} 红线",
                        ratio,
                        CANCEL_RATIO_LIMIT,
                    )
                )

        if action is ComplianceAction.CANCEL:
            checked.append(CODE_CANCEL_WINDOW)
            if in_no_cancel_window(as_of):
                violations.append(
                    ComplianceViolation(
                        CODE_CANCEL_WINDOW,
                        f"{as_of:%H:%M:%S} 处于集合竞价不可撤单窗口",
                        1.0,
                        1.0,
                    )
                )

            checked.append(CODE_LIMIT_UP_CANCEL)
            limit_price = context.limit_up_price
            cancel_price = _order_price(order)
            if (
                limit_price is not None
                and side == OrderSide.BUY.value
                and cancel_price is not None
                and cancel_price >= limit_price
                and (value >= LARGE_ORDER_NOTIONAL or quantity >= LARGE_ORDER_QUANTITY)
            ):
                violations.append(
                    ComplianceViolation(
                        CODE_LIMIT_UP_CANCEL,
                        f"涨停价挂单 {quantity} 股 / {value} 元后撤单，触发维持涨跌停红线",
                        float(value),
                        float(LARGE_ORDER_NOTIONAL),
                    )
                )

            checked.append(CODE_UNFILLED_CANCEL)
            if (
                context.order_age_minutes >= UNFILLED_MINUTES
                and context.fill_ratio < UNFILLED_FILL_RATIO
            ):
                violations.append(
                    ComplianceViolation(
                        CODE_UNFILLED_CANCEL,
                        f"挂单 {context.order_age_minutes:.1f} 分钟成交率 "
                        f"{context.fill_ratio:.0%} 低于 {UNFILLED_FILL_RATIO:.0%} 后撤单",
                        context.fill_ratio,
                        UNFILLED_FILL_RATIO,
                    )
                )
        else:
            checked.append(CODE_PULL_PRESS)
            change = _three_minute_return(context.price_history, as_of)
            if change is not None:
                threshold = PULL_SSE50_THRESHOLD if context.is_sse50 else PULL_MAIN_THRESHOLD
                if abs(change) >= threshold:
                    reverse = (change > 0 and side == OrderSide.SELL.value) or (
                        change < 0 and side == OrderSide.BUY.value
                    )
                    follow = (change > 0 and side == OrderSide.BUY.value) or (
                        change < 0 and side == OrderSide.SELL.value
                    )
                    big = value >= LARGE_ORDER_NOTIONAL or quantity >= PULL_REVERSE_QUANTITY
                    before_cutoff = as_of.time().replace(tzinfo=None) < REVERSE_CUTOFF
                    if big and (follow or (reverse and before_cutoff)):
                        violations.append(
                            ComplianceViolation(
                                CODE_PULL_PRESS,
                                f"3 分钟涨跌 {change:+.2%} 达到 {threshold:.0%} 阈值，"
                                f"申报 {quantity} 股 / {value} 元",
                                abs(change),
                                threshold,
                            )
                        )

            checked.append(CODE_WASH_TRADE)
            day_ratio = (
                context.related_volume / context.total_volume if context.total_volume > 0 else 0.0
            )
            auction_ratio = (
                context.auction_related_volume / context.auction_total_volume
                if context.auction_total_volume > 0
                else 0.0
            )
            if day_ratio >= WASH_DAY_RATIO or auction_ratio >= WASH_AUCTION_RATIO:
                observed = max(day_ratio, auction_ratio)
                limit = WASH_DAY_RATIO if day_ratio >= WASH_AUCTION_RATIO else WASH_AUCTION_RATIO
                violations.append(
                    ComplianceViolation(
                        CODE_WASH_TRADE,
                        f"关联账户成交占比 {day_ratio:.2%}（全天）/"
                        f"{auction_ratio:.2%}（收盘竞价），触发对倒红线",
                        observed,
                        limit,
                    )
                )

        return ComplianceDecision(
            approved=not violations,
            action=action.value,
            as_of=as_of,
            violations=tuple(violations),
            checked=tuple(checked),
        )


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    occurred_at: datetime
    event_type: str
    order_id: str | None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "occurred_at": self.occurred_at.isoformat(),
            "event_type": self.event_type,
            "order_id": self.order_id,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> AuditEvent:
        return cls(
            event_id=str(payload["event_id"]),
            occurred_at=datetime.fromisoformat(str(payload["occurred_at"])),
            event_type=str(payload["event_type"]),
            order_id=payload.get("order_id"),
            payload=dict(payload.get("payload") or {}),
        )


@runtime_checkable
class AuditLog(Protocol):
    def append(self, event: AuditEvent) -> None: ...

    def records(self) -> list[AuditEvent]: ...


class InMemoryAuditLog:
    def __init__(self) -> None:
        self._events: list[AuditEvent] = []

    def append(self, event: AuditEvent) -> None:
        self._events.append(event)

    def records(self) -> list[AuditEvent]:
        return list(self._events)


class JsonlAuditLog:
    """逐事件追加 JSONL，写入后 fsync。"""

    def __init__(self, path: Path | str = DEFAULT_AUDIT_PATH) -> None:
        self.path = Path(path)

    def append(self, event: AuditEvent) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise ComplianceError(f"审计日志写入失败：{self.path}（{exc}）") from exc

    def records(self) -> list[AuditEvent]:
        if not self.path.exists():
            return []
        return [
            AuditEvent.from_dict(json.loads(line))
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


@dataclass(frozen=True)
class KillSwitchState:
    active: bool
    reason: str | None = None
    source: str | None = None
    operator: str | None = None
    triggered_at: datetime | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "reason": self.reason,
            "source": self.source,
            "operator": self.operator,
            "triggered_at": self.triggered_at.isoformat() if self.triggered_at else None,
            "detail": dict(self.detail),
        }


class KillSwitch:
    """手动/自动暂停全部下单；重置必须显式给出操作者。"""

    def __init__(
        self,
        *,
        audit: AuditLog | None = None,
        clock: Callable[[], datetime] | None = None,
        max_daily_drawdown: float = 0.02,
    ) -> None:
        if not 0 < max_daily_drawdown <= 1:
            raise ValueError(f"max_daily_drawdown 必须在 (0, 1] 内，收到 {max_daily_drawdown}")
        self.audit = audit or InMemoryAuditLog()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.max_daily_drawdown = max_daily_drawdown
        self._state = KillSwitchState(active=False)

    @property
    def state(self) -> KillSwitchState:
        return self._state

    @property
    def tripped(self) -> bool:
        return self._state.active

    def trip(
        self,
        reason: str,
        *,
        source: str = "manual",
        operator: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> KillSwitchState:
        if self._state.active:
            return self._state
        self._state = KillSwitchState(
            active=True,
            reason=reason,
            source=source,
            operator=operator,
            triggered_at=self._clock(),
            detail=dict(detail or {}),
        )
        self._audit("kill_switch_trip", None, self._state.to_dict())
        return self._state

    def reset(self, *, operator: str, reason: str) -> KillSwitchState:
        operator = operator.strip()
        if not operator:
            raise ValueError("Kill Switch 重置必须提供操作者")
        previous = self._state.to_dict()
        self._state = KillSwitchState(active=False)
        self._audit(
            "kill_switch_reset",
            None,
            {"operator": operator, "reason": reason, "previous": previous},
        )
        return self._state

    def ensure_clear(self) -> None:
        if self._state.active:
            self._audit(
                "kill_switch_reject",
                None,
                self._state.to_dict(),
            )
            raise TradingHalted(self._state)

    def on_disconnect(self) -> KillSwitchState:
        return self.trip("网关断线", source="auto")

    def observe_gateway(self, status: GatewayStatus) -> bool:
        if status is GatewayStatus.PAUSED:
            self.trip("网关暂停（断线或心跳超时）", source="auto", detail={"status": status.value})
        return self._state.active

    def on_daily_return(self, daily_return: float) -> bool:
        drawdown = max(0.0, -float(daily_return))
        if drawdown >= self.max_daily_drawdown:
            self.trip(
                f"当日回撤 {drawdown:.2%} 达到上限 {self.max_daily_drawdown:.2%}",
                source="auto",
                detail={"daily_return": daily_return},
            )
        return self._state.active

    def _audit(self, event_type: str, order_id: str | None, payload: dict[str, Any]) -> None:
        self.audit.append(
            AuditEvent(
                event_id=f"audit-{uuid.uuid4().hex[:12]}",
                occurred_at=self._clock(),
                event_type=event_type,
                order_id=order_id,
                payload=payload,
            )
        )


class ComplianceGate:
    """预检 + 审计编排：记录请求、风控结果与网关响应。"""

    def __init__(
        self,
        checker: ComplianceChecker | None = None,
        *,
        audit: AuditLog | None = None,
        kill_switch: KillSwitch | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.checker = checker or ComplianceChecker()
        self.audit = audit or InMemoryAuditLog()
        self.kill_switch = kill_switch
        self._clock = clock or (lambda: datetime.now(UTC))

    def check(
        self,
        order: Any,
        action: ComplianceAction | str,
        context: ComplianceContext,
        *,
        operator: str | None = None,
    ) -> ComplianceDecision:
        action = ComplianceAction(action)
        as_of = _as_cn(context.as_of or self._clock())
        request_payload = {
            "action": action.value,
            "operator": operator,
            "symbol": getattr(order, "symbol", None),
            "side": _side_value(order),
            "quantity": int(getattr(order, "quantity", 0)),
            "price": str(_order_price(order)) if _order_price(order) is not None else None,
        }
        self._audit("order_request", getattr(order, "order_id", None), request_payload)

        if self.kill_switch is not None and self.kill_switch.tripped:
            state = self.kill_switch.state
            decision = ComplianceDecision(
                approved=False,
                action=action.value,
                as_of=as_of,
                violations=(
                    ComplianceViolation(
                        CODE_KILL_SWITCH,
                        f"Kill Switch 已触发：{state.reason}",
                        1.0,
                        1.0,
                    ),
                ),
                checked=(CODE_KILL_SWITCH,),
            )
        else:
            decision = self.checker.check(
                order,
                action,
                ComplianceContext(
                    as_of=as_of,
                    limit_up_price=context.limit_up_price,
                    canceled_orders=context.canceled_orders,
                    submitted_orders=context.submitted_orders,
                    order_age_minutes=context.order_age_minutes,
                    fill_ratio=context.fill_ratio,
                    is_sse50=context.is_sse50,
                    price_history=context.price_history,
                    related_volume=context.related_volume,
                    total_volume=context.total_volume,
                    auction_related_volume=context.auction_related_volume,
                    auction_total_volume=context.auction_total_volume,
                ),
            )
        self._audit(
            "compliance_result",
            getattr(order, "order_id", None),
            decision.to_dict(),
        )
        return decision

    def require(
        self,
        order: Any,
        action: ComplianceAction | str,
        context: ComplianceContext,
        *,
        operator: str | None = None,
    ) -> ComplianceDecision:
        decision = self.check(order, action, context, operator=operator)
        if decision.rejected:
            raise ComplianceRejected(decision)
        return decision

    def record_gateway_response(
        self,
        order_id: str,
        response: Mapping[str, Any] | None = None,
        *,
        error: str | None = None,
    ) -> AuditEvent:
        payload: dict[str, Any] = {"response": dict(response or {})}
        if error:
            payload["error"] = error
        return self._audit("gateway_response", order_id, payload)

    def _audit(self, event_type: str, order_id: str | None, payload: dict[str, Any]) -> AuditEvent:
        event = AuditEvent(
            event_id=f"audit-{uuid.uuid4().hex[:12]}",
            occurred_at=self._clock(),
            event_type=event_type,
            order_id=order_id,
            payload=payload,
        )
        self.audit.append(event)
        return event


class GuardedGateway:
    """Kill Switch 门卫：触发后拒单/拒撤，其余只读操作透传。"""

    def __init__(self, gateway: Any, kill_switch: KillSwitch) -> None:
        self.gateway = gateway
        self.kill_switch = kill_switch

    @property
    def name(self) -> str:
        return f"{getattr(self.gateway, 'name', 'gateway')}(guarded)"

    @property
    def status(self) -> Any:
        return self.gateway.status

    def connect(self) -> None:
        self.gateway.connect()

    def submit(self, order: Any) -> Any:
        self.kill_switch.ensure_clear()
        return self.gateway.submit(order)

    def cancel(self, order_id: str) -> Any:
        self.kill_switch.ensure_clear()
        return self.gateway.cancel(order_id)

    def query(self, order_id: str) -> Any:
        return self.gateway.query(order_id)

    def heartbeat(self) -> bool:
        result = self.gateway.heartbeat()
        self.kill_switch.observe_gateway(self.gateway.status)
        return result

    def close(self) -> None:
        self.gateway.close()


__all__ = [
    "AuditEvent",
    "AuditLog",
    "CANCEL_RATIO_LIMIT",
    "CN_TZ",
    "CODE_CANCEL_RATIO",
    "CODE_CANCEL_WINDOW",
    "CODE_KILL_SWITCH",
    "CODE_LIMIT_UP_CANCEL",
    "CODE_PULL_PRESS",
    "CODE_UNFILLED_CANCEL",
    "CODE_WASH_TRADE",
    "ComplianceAction",
    "ComplianceChecker",
    "ComplianceContext",
    "ComplianceDecision",
    "ComplianceError",
    "ComplianceGate",
    "ComplianceRejected",
    "ComplianceViolation",
    "DEFAULT_AUDIT_PATH",
    "GuardedGateway",
    "InMemoryAuditLog",
    "JsonlAuditLog",
    "KillSwitch",
    "KillSwitchState",
    "LARGE_ORDER_NOTIONAL",
    "LARGE_ORDER_QUANTITY",
    "PULL_MAIN_THRESHOLD",
    "PULL_SSE50_THRESHOLD",
    "TradingHalted",
    "UNFILLED_FILL_RATIO",
    "UNFILLED_MINUTES",
    "WASH_AUCTION_RATIO",
    "WASH_DAY_RATIO",
    "in_no_cancel_window",
]
