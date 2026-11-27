"""实盘网关骨架与最小验证通道（票 48）。

- `QmtGateway` / `PTradeGateway` 只做 SDK/账户前置检查；缺 SDK、缺账户或适配器
  尚未实现时 `connect` 一律抛 `GatewayUnavailable`，绝不伪造连接。
- `ValidationChannel` 是最小验证通道：默认 dry-run，只记录不发送；单笔金额
  ≤ 1 万元；每单必须人工二次确认（没有参数可以跳过）；逐单落复核记录，
  记录操作者、时间与下单前后状态。

真实账户联调不在此票范围内；没有账户环境时不输出“已联调”结论。
"""

from __future__ import annotations

import getpass
import importlib
import json
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from quant.matcher import Order, OrderSide, OrderStatus
from quant.trading.compliance import KillSwitch, TradingHalted
from quant.trading.gateway import (
    GatewayError,
    GatewayStatus,
    NotConnectedError,
)

MAX_VALIDATION_ORDER_VALUE = Decimal("10000")
DEFAULT_REVIEW_PATH = Path("data/live/reviews.jsonl")

Confirmer = Callable[[str], bool]


class GatewayUnavailable(GatewayError):
    """SDK、账户或适配器不可用；消息包含安装/账户前置条件。"""

    def __init__(
        self,
        gateway: str,
        reason: str,
        *,
        prerequisites: str | None = None,
    ) -> None:
        self.gateway = gateway
        self.reason = reason
        self.prerequisites = prerequisites
        message = f"{gateway} 网关不可用：{reason}"
        if prerequisites:
            message = f"{message}\n前置条件：\n{prerequisites}"
        super().__init__(message)


class ValidationChannelError(GatewayError):
    """最小验证通道拒绝下单。"""


class OrderLimitExceeded(ValidationChannelError):
    """单笔金额超过验证通道上限。"""

    def __init__(self, order_value: Decimal, limit: Decimal) -> None:
        self.order_value = order_value
        self.limit = limit
        super().__init__(f"单笔金额 {order_value} 元超过验证通道上限 {limit} 元")


class MissingReferencePrice(ValidationChannelError):
    """市价单缺少参考价，无法校验单笔金额上限。"""


class ManualConfirmationRejected(ValidationChannelError):
    """人工二次确认未通过。"""


class ReviewLogError(GatewayError):
    """复核记录写入失败。"""


_QMT_PREREQUISITES = """\
1. QMT 客户端仅支持 Windows，Python 需为 64 位 3.8–3.11；
2. 安装并登录 QMT 极简版/完整版客户端，开通 A 股实盘或模拟账户；
3. 在券商侧开通程序化交易权限并完成风险测评；
4. 安装 SDK：pip install xtquant（或使用券商提供的 miniQMT 安装包）；
5. 配置 QUANT_QMT_PATH 指向客户端 userdata_mini 目录，并设置 account_id。"""

_PTRADE_PREREQUISITES = """\
1. PTrade 需由券商开通权限，SDK 不通过公开 pip 源分发；
2. 使用券商提供的托管环境与 ptrade 模块，本地 Python 无法直连；
3. 准备资金账号、交易服务器地址与授权文件，配置 QUANT_PTRADE_ACCOUNT；
4. 在券商侧完成程序化交易权限与风控协议签署。"""


@runtime_checkable
class LiveGateway(Protocol):
    """实盘网关最小接口；与 `TradeGateway` 方法兼容并带名称与关闭。"""

    @property
    def name(self) -> str: ...

    @property
    def status(self) -> GatewayStatus: ...

    def connect(self) -> None: ...

    def submit(self, order: Order) -> Order: ...

    def cancel(self, order_id: str) -> Order: ...

    def query(self, order_id: str) -> Order: ...

    def heartbeat(self) -> bool: ...

    def close(self) -> None: ...


class _SdkGateway:
    """SDK 网关基类：只做可用性检查，不建立真实连接。"""

    name = "live"
    sdk_module = ""
    prerequisites = ""

    def __init__(
        self,
        *,
        account_id: str | None = None,
        sdk_importer: Callable[[str], Any] | None = None,
    ) -> None:
        self.account_id = account_id
        self._sdk_importer = sdk_importer or importlib.import_module
        self._status = GatewayStatus.DISCONNECTED

    @property
    def status(self) -> GatewayStatus:
        return self._status

    def sdk_available(self) -> bool:
        try:
            self._sdk_importer(self.sdk_module)
        except ImportError:
            return False
        return True

    def _require_sdk(self) -> None:
        try:
            self._sdk_importer(self.sdk_module)
        except ImportError as exc:
            raise GatewayUnavailable(
                self.name,
                f"缺少 SDK {self.sdk_module}（{exc}）",
                prerequisites=self.prerequisites,
            ) from exc

    def connect(self) -> None:
        self._require_sdk()
        if not self.account_id:
            raise GatewayUnavailable(
                self.name,
                f"SDK {self.sdk_module} 已安装，但未配置账户 account_id",
                prerequisites=self.prerequisites,
            )
        raise GatewayUnavailable(
            self.name,
            "SDK 与账户配置已就绪，但真实下单适配器尚未实现（骨架），不会伪造连接或订单",
        )

    def submit(self, order: Order) -> Order:
        raise NotConnectedError(f"{self.name} 网关未连接：{order.order_id}")

    def cancel(self, order_id: str) -> Order:
        raise NotConnectedError(f"{self.name} 网关未连接：{order_id}")

    def query(self, order_id: str) -> Order:
        raise NotConnectedError(f"{self.name} 网关未连接：{order_id}")

    def heartbeat(self) -> bool:
        return False

    def close(self) -> None:
        self._status = GatewayStatus.DISCONNECTED


class QmtGateway(_SdkGateway):
    """QMT（miniQMT）网关骨架。"""

    name = "QMT"
    sdk_module = "xtquant.xttrader"
    prerequisites = _QMT_PREREQUISITES

    def __init__(
        self,
        *,
        account_id: str | None = None,
        qmt_path: str | None = None,
        session_id: int = 1,
        sdk_importer: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(account_id=account_id, sdk_importer=sdk_importer)
        self.qmt_path = qmt_path or os.environ.get("QUANT_QMT_PATH")
        self.session_id = session_id

    def connect(self) -> None:
        self._require_sdk()
        missing = []
        if not self.account_id:
            missing.append("account_id")
        if not self.qmt_path:
            missing.append("QUANT_QMT_PATH（userdata_mini 目录）")
        if missing:
            raise GatewayUnavailable(
                self.name,
                f"SDK {self.sdk_module} 已安装，但缺少配置：{', '.join(missing)}",
                prerequisites=self.prerequisites,
            )
        raise GatewayUnavailable(
            self.name,
            "SDK 与账户配置已就绪，但 QMT 下单适配器尚未实现（骨架），不会伪造连接或订单",
        )


class PTradeGateway(_SdkGateway):
    """PTrade 网关骨架。"""

    name = "PTrade"
    sdk_module = "ptrade"
    prerequisites = _PTRADE_PREREQUISITES

    def __init__(
        self,
        *,
        account_id: str | None = None,
        server: str | None = None,
        sdk_importer: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(account_id=account_id, sdk_importer=sdk_importer)
        self.server = server


@dataclass(frozen=True)
class OrderReview:
    """单笔订单的人工复核记录。"""

    review_id: str
    order_id: str
    operator: str
    requested_at: datetime
    confirmed_at: datetime | None
    decision: str
    gateway_touched: bool
    dry_run: bool
    order_value: float | None
    before_state: dict[str, Any]
    after_state: dict[str, Any]
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "review_id": self.review_id,
            "order_id": self.order_id,
            "operator": self.operator,
            "requested_at": self.requested_at.isoformat(),
            "confirmed_at": self.confirmed_at.isoformat() if self.confirmed_at else None,
            "decision": self.decision,
            "gateway_touched": self.gateway_touched,
            "dry_run": self.dry_run,
            "order_value": self.order_value,
            "before_state": dict(self.before_state),
            "after_state": dict(self.after_state),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> OrderReview:
        confirmed = payload.get("confirmed_at")
        return cls(
            review_id=str(payload["review_id"]),
            order_id=str(payload["order_id"]),
            operator=str(payload["operator"]),
            requested_at=datetime.fromisoformat(str(payload["requested_at"])),
            confirmed_at=datetime.fromisoformat(str(confirmed)) if confirmed else None,
            decision=str(payload["decision"]),
            gateway_touched=bool(payload["gateway_touched"]),
            dry_run=bool(payload["dry_run"]),
            order_value=(
                float(payload["order_value"]) if payload.get("order_value") is not None else None
            ),
            before_state=dict(payload.get("before_state") or {}),
            after_state=dict(payload.get("after_state") or {}),
            reason=payload.get("reason"),
        )


@runtime_checkable
class ReviewStore(Protocol):
    def append(self, review: OrderReview) -> None: ...

    def records(self) -> list[OrderReview]: ...


class InMemoryReviewStore:
    """测试/演练用内存复核记录。"""

    def __init__(self) -> None:
        self._records: list[OrderReview] = []

    def append(self, review: OrderReview) -> None:
        self._records.append(review)

    def records(self) -> list[OrderReview]:
        return list(self._records)


class JsonlReviewStore:
    """逐单追加的 JSONL 复核记录，进程异常中断也不丢已写行。"""

    def __init__(self, path: Path | str = DEFAULT_REVIEW_PATH) -> None:
        self.path = Path(path)

    def append(self, review: OrderReview) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(review.to_dict(), ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise ReviewLogError(f"复核记录写入失败：{self.path}（{exc}）") from exc

    def records(self) -> list[OrderReview]:
        if not self.path.exists():
            return []
        reviews: list[OrderReview] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                reviews.append(OrderReview.from_dict(json.loads(line)))
        return reviews


def default_confirmer(prompt: str) -> bool:
    """终端人工二次确认；必须输入 YES，EOF/其他输入均视为取消。"""
    print(prompt)
    try:
        answer = input("人工二次确认：输入 YES 继续，其他任意输入取消 > ")
    except EOFError:
        return False
    return answer.strip() == "YES"


def _resolve_operator(explicit: str | None) -> str:
    operator = explicit or os.environ.get("QUANT_OPERATOR") or getpass.getuser()
    operator = operator.strip()
    if not operator:
        raise ValueError("操作者不能为空")
    return operator


def _order_state(order: Order, gateway_status: str) -> dict[str, Any]:
    return {
        "gateway_status": gateway_status,
        "order_status": order.status.value,
        "quantity": order.quantity,
        "filled_quantity": order.filled_quantity,
        "price": str(order.price) if order.price is not None else None,
    }


class ValidationChannel:
    """默认 dry-run 的最小验证通道，所有订单必须人工二次确认。"""

    def __init__(
        self,
        gateway: LiveGateway | None,
        *,
        dry_run: bool = True,
        max_order_value: Decimal = MAX_VALIDATION_ORDER_VALUE,
        operator: str | None = None,
        confirmer: Confirmer | None = None,
        store: ReviewStore | None = None,
        clock: Callable[[], datetime] | None = None,
        kill_switch: KillSwitch | None = None,
    ) -> None:
        if max_order_value <= 0 or max_order_value > MAX_VALIDATION_ORDER_VALUE:
            raise ValueError(
                f"max_order_value 必须在 (0, {MAX_VALIDATION_ORDER_VALUE}] 内，"
                f"收到 {max_order_value}"
            )
        if confirmer is not None and not callable(confirmer):
            raise TypeError("confirmer 必须是可调用对象，禁止用布尔参数跳过人工确认")
        if not dry_run and gateway is None:
            raise ValueError("实盘模式必须注入网关")
        self.gateway = gateway
        self.dry_run = dry_run
        self.max_order_value = max_order_value
        self.operator = _resolve_operator(operator)
        self._confirmer = confirmer or default_confirmer
        self._store = store or JsonlReviewStore()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.kill_switch = kill_switch

    def submit(
        self,
        order: Order,
        *,
        reference_price: float | Decimal | None = None,
    ) -> OrderReview:
        _validate_order(order)
        requested_at = self._clock()
        if self.dry_run:
            before = _order_state(order, "dry_run")
        else:
            before = _order_state(order, self.gateway.status.value)  # type: ignore[union-attr]

        if self.kill_switch is not None and self.kill_switch.tripped:
            self._record(
                order,
                requested_at=requested_at,
                confirmed_at=None,
                decision="killed",
                gateway_touched=False,
                order_value=None,
                before=before,
                after=before,
                reason=self.kill_switch.state.reason,
            )
            raise TradingHalted(self.kill_switch.state)

        unit_price = order.price if order.price is not None else reference_price
        if unit_price is None:
            self._record(
                order,
                requested_at=requested_at,
                confirmed_at=None,
                decision="rejected_missing_price",
                gateway_touched=False,
                order_value=None,
                before=before,
                after=before,
                reason="市价单缺少 reference_price，无法校验单笔金额上限",
            )
            raise MissingReferencePrice("市价单必须提供 reference_price，否则无法校验单笔金额上限")
        order_value = (Decimal(str(unit_price)) * order.quantity).quantize(Decimal("0.01"))

        if order_value > self.max_order_value:
            review = self._record(
                order,
                requested_at=requested_at,
                confirmed_at=None,
                decision="rejected_limit",
                gateway_touched=False,
                order_value=order_value,
                before=before,
                after=before,
                reason=f"order_value {order_value} > limit {self.max_order_value}",
            )
            raise OrderLimitExceeded(order_value, self.max_order_value)

        prompt = (
            f"\n[{self.operator}] 待确认订单 {order.order_id}\n"
            f"  {order.symbol} {order.side.value} {order.quantity} 股 @ "
            f"{order.price if order.price is not None else reference_price}，"
            f"金额 {order_value} 元\n"
            f"  模式：{'dry-run（不会发送到网关）' if self.dry_run else '实盘'}"
        )
        if not self._confirmer(prompt):
            review = self._record(
                order,
                requested_at=requested_at,
                confirmed_at=self._clock(),
                decision="rejected_by_operator",
                gateway_touched=False,
                order_value=order_value,
                before=before,
                after=before,
                reason="人工二次确认未通过",
            )
            raise ManualConfirmationRejected(f"订单 {order.order_id} 未获人工确认")

        confirmed_at = self._clock()
        if self.dry_run:
            review = self._record(
                order,
                requested_at=requested_at,
                confirmed_at=confirmed_at,
                decision="dry_run_recorded",
                gateway_touched=False,
                order_value=order_value,
                before=before,
                after={**before, "submitted": False, "note": "dry_run"},
                reason=None,
            )
            return review

        assert self.gateway is not None
        try:
            submitted = self.gateway.submit(order)
        except Exception as exc:
            after = _order_state(order, self.gateway.status.value)
            after["error"] = f"{type(exc).__name__}: {exc}"
            self._record(
                order,
                requested_at=requested_at,
                confirmed_at=confirmed_at,
                decision="submit_failed",
                gateway_touched=True,
                order_value=order_value,
                before=before,
                after=after,
                reason=str(exc),
            )
            raise
        after = _order_state(submitted, self.gateway.status.value)
        return self._record(
            order,
            requested_at=requested_at,
            confirmed_at=confirmed_at,
            decision="sent",
            gateway_touched=True,
            order_value=order_value,
            before=before,
            after=after,
            reason=None,
        )

    def _record(
        self,
        order: Order,
        *,
        requested_at: datetime,
        confirmed_at: datetime | None,
        decision: str,
        gateway_touched: bool,
        order_value: Decimal | None,
        before: dict[str, Any],
        after: dict[str, Any],
        reason: str | None,
    ) -> OrderReview:
        review = OrderReview(
            review_id=f"review-{uuid.uuid4().hex[:12]}",
            order_id=order.order_id,
            operator=self.operator,
            requested_at=requested_at,
            confirmed_at=confirmed_at,
            decision=decision,
            gateway_touched=gateway_touched,
            dry_run=self.dry_run,
            order_value=float(order_value) if order_value is not None else None,
            before_state=before,
            after_state=after,
            reason=reason,
        )
        self._store.append(review)
        return review


def _validate_order(order: Order) -> None:
    if not order.order_id:
        raise ValidationChannelError("订单号不能为空")
    if not order.symbol:
        raise ValidationChannelError("标的代码不能为空")
    if not isinstance(order.side, OrderSide):
        raise ValidationChannelError(f"未知方向 {order.side!r}")
    if order.quantity <= 0:
        raise ValidationChannelError(f"订单数量必须为正，当前 {order.quantity}")
    if order.price is not None and order.price <= 0:
        raise ValidationChannelError(f"限价必须为正，当前 {order.price}")
    if order.status != OrderStatus.PENDING:
        raise ValidationChannelError(f"只能提交待成交订单，当前 {order.status.value}")


__all__ = [
    "DEFAULT_REVIEW_PATH",
    "MAX_VALIDATION_ORDER_VALUE",
    "GatewayUnavailable",
    "InMemoryReviewStore",
    "JsonlReviewStore",
    "LiveGateway",
    "ManualConfirmationRejected",
    "MissingReferencePrice",
    "OrderLimitExceeded",
    "OrderReview",
    "PTradeGateway",
    "QmtGateway",
    "ReviewLogError",
    "ReviewStore",
    "ValidationChannel",
    "ValidationChannelError",
    "default_confirmer",
]
