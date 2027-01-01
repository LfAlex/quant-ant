"""订单管理（票 43）：状态机、超时告警、状态迁移落库。

状态迁移：PendingNew → New → PartiallyFilled → Filled / Rejected / Canceled。
非法迁移不会改变订单状态，但会以 `accepted=False` 写入迁移审计。订单空闲超过
30 秒（默认）自动告警并记录 `timeout_alerted_at`。

盘前风控由 `quant.trading.risk.PreTradeRisk` 独立评估；`OrderManager.screen_risk`
只登记风控结论，绝不修改订单状态。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from quant.core.db import get_conn
from quant.core.logger import logger
from quant.matcher import Order, OrderSide, OrderStatus
from quant.trading.risk import PreTradeRisk, RiskContext, RiskDecision

OMS_TIMEOUT_SECONDS = 30.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


class OmsState(StrEnum):
    PENDING_NEW = "PendingNew"
    NEW = "New"
    PARTIALLY_FILLED = "PartiallyFilled"
    FILLED = "Filled"
    REJECTED = "Rejected"
    CANCELED = "Canceled"


ALLOWED_TRANSITIONS: Mapping[OmsState, frozenset[OmsState]] = {
    OmsState.PENDING_NEW: frozenset({OmsState.NEW, OmsState.REJECTED, OmsState.CANCELED}),
    OmsState.NEW: frozenset(
        {
            OmsState.PARTIALLY_FILLED,
            OmsState.FILLED,
            OmsState.CANCELED,
            OmsState.REJECTED,
        }
    ),
    OmsState.PARTIALLY_FILLED: frozenset(
        {
            OmsState.PARTIALLY_FILLED,
            OmsState.FILLED,
            OmsState.CANCELED,
            OmsState.REJECTED,
        }
    ),
    OmsState.FILLED: frozenset(),
    OmsState.REJECTED: frozenset(),
    OmsState.CANCELED: frozenset(),
}

ACTIVE_STATES = frozenset({OmsState.PENDING_NEW, OmsState.NEW, OmsState.PARTIALLY_FILLED})
TERMINAL_STATES = frozenset({OmsState.FILLED, OmsState.REJECTED, OmsState.CANCELED})


class OmsError(Exception):
    """订单管理错误基类。"""


class DuplicateOmsOrderError(OmsError):
    """订单号已存在。"""


class OmsOrderNotFoundError(OmsError):
    """订单号不存在。"""


class IllegalTransitionError(OmsError):
    """非法状态迁移（状态保持不变，迁移已记录为拒绝）。"""

    def __init__(
        self,
        order_id: str,
        from_state: OmsState,
        to_state: OmsState,
        reason: str | None = None,
    ) -> None:
        self.order_id = order_id
        self.from_state = from_state
        self.to_state = to_state
        self.reason = reason
        super().__init__(
            f"订单 {order_id} 非法状态迁移 {from_state.value} -> {to_state.value}"
            + (f"：{reason}" if reason else "")
        )


@dataclass
class OmsOrder:
    """OMS 订单当前状态。"""

    order_id: str
    symbol: str
    side: str
    quantity: int
    price: float | None = None
    state: OmsState = OmsState.PENDING_NEW
    filled_quantity: int = 0
    avg_price: float | None = None
    reject_reason: str | None = None
    timeout_alerted_at: datetime | None = None
    created_at: datetime = field(default_factory=_utcnow)
    updated_at: datetime = field(default_factory=_utcnow)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "price": self.price,
            "state": self.state.value,
            "filled_quantity": self.filled_quantity,
            "avg_price": self.avg_price,
            "reject_reason": self.reject_reason,
            "timeout_alerted_at": _iso(self.timeout_alerted_at),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }


@dataclass(frozen=True)
class OmsTransition:
    """一次状态迁移审计记录。"""

    order_id: str
    from_state: OmsState | None
    to_state: OmsState
    accepted: bool
    reason: str | None
    occurred_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "from_state": self.from_state.value if self.from_state else None,
            "to_state": self.to_state.value,
            "accepted": self.accepted,
            "reason": self.reason,
            "occurred_at": _iso(self.occurred_at),
        }


@dataclass(frozen=True)
class TimeoutAlert:
    """超过阈值仍处于活动状态的订单告警。"""

    order_id: str
    state: OmsState
    idle_seconds: float
    alerted_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "state": self.state.value,
            "idle_seconds": self.idle_seconds,
            "alerted_at": _iso(self.alerted_at),
        }


@dataclass(frozen=True)
class RiskAudit:
    """风控评估记录；与订单状态机解耦。"""

    order_id: str
    decision: RiskDecision
    evaluated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "evaluated_at": _iso(self.evaluated_at),
            **self.decision.to_dict(),
        }


class OmsStore(Protocol):
    """OMS 持久化接口；PG/内存实现可替换。"""

    def save_order(self, order: OmsOrder) -> None: ...

    def save_transition(self, transition: OmsTransition) -> None: ...

    def load_orders(self) -> list[OmsOrder]: ...

    def load_transitions(self, order_id: str | None = None) -> list[OmsTransition]: ...


class InMemoryOmsStore:
    """内存实现（测试/仿真默认）。"""

    def __init__(self) -> None:
        self._orders: dict[str, OmsOrder] = {}
        self._transitions: list[OmsTransition] = []

    def save_order(self, order: OmsOrder) -> None:
        self._orders[order.order_id] = replace(order)

    def save_transition(self, transition: OmsTransition) -> None:
        self._transitions.append(transition)

    def load_orders(self) -> list[OmsOrder]:
        return [replace(order) for order in self._orders.values()]

    def load_transitions(self, order_id: str | None = None) -> list[OmsTransition]:
        if order_id is None:
            return list(self._transitions)
        return [t for t in self._transitions if t.order_id == order_id]


class PgOmsStore:
    """PostgreSQL 实现：`trading_order` + `trading_order_transition`。"""

    _ORDER_COLUMNS = (
        "order_id, symbol, side, quantity, price, state, filled_quantity, "
        "avg_price, reject_reason, timeout_alerted_at, created_at, updated_at"
    )

    def save_order(self, order: OmsOrder) -> None:
        with get_conn() as conn:
            conn.execute(
                f"""
                INSERT INTO trading_order ({self._ORDER_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (order_id) DO UPDATE SET
                    state = EXCLUDED.state,
                    filled_quantity = EXCLUDED.filled_quantity,
                    avg_price = EXCLUDED.avg_price,
                    reject_reason = EXCLUDED.reject_reason,
                    timeout_alerted_at = EXCLUDED.timeout_alerted_at,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    order.order_id,
                    order.symbol,
                    order.side,
                    order.quantity,
                    order.price,
                    order.state.value,
                    order.filled_quantity,
                    order.avg_price,
                    order.reject_reason,
                    order.timeout_alerted_at,
                    order.created_at,
                    order.updated_at,
                ),
            )

    def save_transition(self, transition: OmsTransition) -> None:
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO trading_order_transition
                    (order_id, from_state, to_state, accepted, reason, occurred_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    transition.order_id,
                    transition.from_state.value if transition.from_state else None,
                    transition.to_state.value,
                    transition.accepted,
                    transition.reason,
                    transition.occurred_at,
                ),
            )

    def load_orders(self) -> list[OmsOrder]:
        with get_conn() as conn:
            rows = conn.execute(
                f"SELECT {self._ORDER_COLUMNS} FROM trading_order ORDER BY created_at, order_id"
            ).fetchall()
        return [_order_from_row(row) for row in rows]

    def load_transitions(self, order_id: str | None = None) -> list[OmsTransition]:
        sql = (
            "SELECT order_id, from_state, to_state, accepted, reason, occurred_at "
            "FROM trading_order_transition"
        )
        params: tuple[Any, ...] = ()
        if order_id is not None:
            sql += " WHERE order_id = %s"
            params = (order_id,)
        sql += " ORDER BY id"
        with get_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            OmsTransition(
                order_id=row[0],
                from_state=OmsState(row[1]) if row[1] else None,
                to_state=OmsState(row[2]),
                accepted=bool(row[3]),
                reason=row[4],
                occurred_at=row[5],
            )
            for row in rows
        ]


def _order_from_row(row: Any) -> OmsOrder:
    return OmsOrder(
        order_id=row[0],
        symbol=row[1],
        side=row[2],
        quantity=int(row[3]),
        price=float(row[4]) if row[4] is not None else None,
        state=OmsState(row[5]),
        filled_quantity=int(row[6]),
        avg_price=float(row[7]) if row[7] is not None else None,
        reject_reason=row[8],
        timeout_alerted_at=row[9],
        created_at=row[10],
        updated_at=row[11],
    )


class _Unset:
    pass


_UNSET = _Unset()


class OrderManager:
    """订单状态机；所有迁移同步写入 store。"""

    def __init__(
        self,
        store: OmsStore | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        timeout_seconds: float = OMS_TIMEOUT_SECONDS,
        timeout_sink: Callable[[TimeoutAlert], None] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须为正")
        self.store = store or InMemoryOmsStore()
        self._clock = clock or _utcnow
        self.timeout_seconds = float(timeout_seconds)
        self._timeout_sink = timeout_sink
        self._orders: dict[str, OmsOrder] = {
            order.order_id: order for order in self.store.load_orders()
        }
        self._transitions: list[OmsTransition] = list(self.store.load_transitions())
        self._risk_audits: list[RiskAudit] = []

    # ---- 查询 ----

    def get(self, order_id: str) -> OmsOrder:
        order = self._orders.get(order_id)
        if order is None:
            raise OmsOrderNotFoundError(f"订单不存在：{order_id}")
        return order

    def orders(self) -> list[OmsOrder]:
        return sorted(self._orders.values(), key=lambda order: (order.created_at, order.order_id))

    def transitions(self, order_id: str | None = None) -> list[OmsTransition]:
        if order_id is None:
            return list(self._transitions)
        return [t for t in self._transitions if t.order_id == order_id]

    def risk_audits(self, order_id: str | None = None) -> list[RiskAudit]:
        if order_id is None:
            return list(self._risk_audits)
        return [a for a in self._risk_audits if a.order_id == order_id]

    # ---- 状态迁移 ----

    def create(
        self,
        order_id: str,
        symbol: str,
        side: OrderSide | str,
        quantity: int,
        price: float | None = None,
        *,
        reason: str = "created",
    ) -> OmsOrder:
        """创建订单并置为 PendingNew。"""
        if order_id in self._orders:
            raise DuplicateOmsOrderError(f"订单号重复：{order_id}")
        if quantity <= 0:
            raise ValueError(f"订单数量必须为正，当前 {quantity}")
        now = self._clock()
        order = OmsOrder(
            order_id=order_id,
            symbol=symbol,
            side=_normalize_side(side),
            quantity=int(quantity),
            price=float(price) if price is not None else None,
            created_at=now,
            updated_at=now,
        )
        self._orders[order_id] = order
        self.store.save_order(order)
        self._record_transition(order_id, None, OmsState.PENDING_NEW, True, reason, now)
        return order

    def ack(self, order_id: str, *, reason: str = "gateway_ack") -> OmsOrder:
        return self.transition(order_id, OmsState.NEW, reason=reason)

    def fill(
        self,
        order_id: str,
        quantity: int,
        price: float | None = None,
        *,
        reason: str = "fill",
    ) -> OmsOrder:
        """登记一笔增量成交；累计成交量达到订单量即 Filled。"""
        order = self.get(order_id)
        if quantity <= 0:
            raise ValueError(f"成交数量必须为正，当前 {quantity}")
        cumulative = order.filled_quantity + int(quantity)
        if cumulative > order.quantity:
            raise OmsError(f"订单 {order_id} 累计成交量 {cumulative} 超过订单数量 {order.quantity}")
        avg_price = order.avg_price
        if price is not None:
            fill_price = float(price)
            if fill_price <= 0:
                raise ValueError(f"成交价格必须为正，当前 {fill_price}")
            previous_notional = order.filled_quantity * (order.avg_price or 0.0)
            avg_price = (previous_notional + int(quantity) * fill_price) / cumulative
        target = OmsState.FILLED if cumulative >= order.quantity else OmsState.PARTIALLY_FILLED
        return self.transition(
            order_id,
            target,
            reason=reason,
            filled_quantity=cumulative,
            avg_price=avg_price,
        )

    def reject(self, order_id: str, reason: str) -> OmsOrder:
        return self.transition(order_id, OmsState.REJECTED, reason=reason, reject_reason=reason)

    def cancel(self, order_id: str, *, reason: str | None = None) -> OmsOrder:
        return self.transition(order_id, OmsState.CANCELED, reason=reason or "canceled")

    def transition(
        self,
        order_id: str,
        to_state: OmsState | str,
        *,
        reason: str | None = None,
        filled_quantity: int | None = None,
        avg_price: Any = _UNSET,
        reject_reason: Any = _UNSET,
    ) -> OmsOrder:
        """执行一次迁移；非法迁移记录为 accepted=False 并抛出异常。"""
        order = self.get(order_id)
        target = OmsState(to_state)
        source = order.state
        now = self._clock()
        if target not in ALLOWED_TRANSITIONS[source]:
            detail = reason or "非法状态迁移"
            self._record_transition(order_id, source, target, False, detail, now)
            raise IllegalTransitionError(order_id, source, target, detail)

        order.state = target
        if filled_quantity is not None:
            order.filled_quantity = int(filled_quantity)
        if not isinstance(avg_price, _Unset):
            order.avg_price = avg_price
        if not isinstance(reject_reason, _Unset):
            order.reject_reason = reject_reason
        order.timeout_alerted_at = None
        order.updated_at = now
        self.store.save_order(order)
        self._record_transition(order_id, source, target, True, reason, now)
        return order

    def apply_gateway_order(self, order: Order) -> OmsOrder:
        """把撮合/网关订单的当前状态同步进 OMS（增量成交不重复计数）。"""
        oms = self.get(order.order_id)
        if order.status == OrderStatus.REJECTED:
            return self.reject(order.order_id, order.reject_reason or "gateway_rejected")
        if order.status == OrderStatus.CANCELLED:
            return self.cancel(order.order_id, reason="gateway_canceled")
        if oms.state == OmsState.PENDING_NEW:
            oms = self.ack(order.order_id)
        if order.status in (OrderStatus.PENDING, OrderStatus.DEFERRED):
            return oms

        target = (
            oms.quantity if order.status == OrderStatus.FILLED else int(order.filled_quantity or 0)
        )
        delta = target - oms.filled_quantity
        if delta > 0:
            oms = self.fill(
                order.order_id,
                delta,
                price=float(order.filled_price) if order.filled_price is not None else None,
                reason="gateway_fill",
            )
        return oms

    # ---- 超时告警 ----

    def check_timeouts(self, now: datetime | None = None) -> list[TimeoutAlert]:
        """活动订单空闲超过阈值时告警一次，并落库告警时间。"""
        moment = now or self._clock()
        alerts: list[TimeoutAlert] = []
        for order in self.orders():
            if order.state not in ACTIVE_STATES:
                continue
            if order.timeout_alerted_at is not None:
                continue
            idle = (moment - order.updated_at).total_seconds()
            if idle < self.timeout_seconds:
                continue
            order.timeout_alerted_at = moment
            self.store.save_order(order)
            alert = TimeoutAlert(
                order_id=order.order_id,
                state=order.state,
                idle_seconds=idle,
                alerted_at=moment,
            )
            alerts.append(alert)
            logger.warning(
                "订单 {} 处于 {} 已 {:.1f} 秒无更新（阈值 {:.0f}s）",
                order.order_id,
                order.state.value,
                idle,
                self.timeout_seconds,
            )
            if self._timeout_sink is not None:
                self._timeout_sink(alert)
        return alerts

    sweep_timeouts = check_timeouts

    # ---- 盘前风控（不改变状态） ----

    def screen_risk(
        self,
        order_id: str,
        risk: PreTradeRisk,
        price: float | None,
        context: RiskContext,
    ) -> RiskDecision:
        """评估盘前风控并登记结论；无论通过与否都不修改订单状态。"""
        order = self.get(order_id)
        decision = risk.evaluate(order, price, context)
        self._risk_audits.append(
            RiskAudit(
                order_id=order_id,
                decision=decision,
                evaluated_at=self._clock(),
            )
        )
        if decision.rejected:
            logger.warning("订单 {} 盘前风控拒绝：{}", order_id, decision.reason_text)
        return decision

    # ---- 内部 ----

    def _record_transition(
        self,
        order_id: str,
        from_state: OmsState | None,
        to_state: OmsState,
        accepted: bool,
        reason: str | None,
        occurred_at: datetime,
    ) -> None:
        record = OmsTransition(
            order_id=order_id,
            from_state=from_state,
            to_state=to_state,
            accepted=accepted,
            reason=reason,
            occurred_at=occurred_at,
        )
        self._transitions.append(record)
        self.store.save_transition(record)


def _normalize_side(side: OrderSide | str) -> str:
    value = getattr(side, "value", side)
    normalized = str(value).lower()
    if normalized not in ("buy", "sell"):
        raise ValueError(f"未知订单方向：{side!r}")
    return normalized


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
