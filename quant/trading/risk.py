"""盘前风控（票 43）：五条硬约束，纯函数判定，绝不修改订单状态。

限制值全部来自 `RiskLimits`（可由策略配置 `risk` 段注入）：

1. 单笔数量 ≤ 日均成交量 × `max_order_adv_ratio`
2. 买入后单票市值 ≤ 总资产 × `max_stock_asset_ratio`
3. 买入后行业权重相对基准偏离 ≤ `max_industry_deviation`
4. 累计撤单率 ≤ `max_cancel_rate`
5. 当日回撤 ≤ `max_daily_drawdown`

评估所需数据缺失时跳过对应规则并在 `RiskDecision.skipped` 中标注；拒绝原因
结构化为 code/limit/observed/message，可直接落日志或返回调用方。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

RULE_ORDER_ADV = "order_adv"
RULE_STOCK_CONCENTRATION = "stock_concentration"
RULE_INDUSTRY_DEVIATION = "industry_deviation"
RULE_CANCEL_RATE = "cancel_rate"
RULE_DAILY_DRAWDOWN = "daily_drawdown"

CODE_ORDER_ADV = "ORDER_ADV_LIMIT"
CODE_STOCK_CONCENTRATION = "STOCK_CONCENTRATION_LIMIT"
CODE_INDUSTRY_DEVIATION = "INDUSTRY_DEVIATION_LIMIT"
CODE_CANCEL_RATE = "CANCEL_RATE_LIMIT"
CODE_DAILY_DRAWDOWN = "DAILY_DRAWDOWN_LIMIT"

RISK_LIMIT_FIELDS = (
    "max_order_adv_ratio",
    "max_stock_asset_ratio",
    "max_industry_deviation",
    "max_cancel_rate",
    "max_daily_drawdown",
)

_EPS = 1e-12


class RiskLimitError(ValueError):
    """风控阈值配置非法。"""


@dataclass(frozen=True)
class RiskLimits:
    """五条硬约束阈值（默认值仅作兜底，生产应来自策略配置）。"""

    max_order_adv_ratio: float = 0.01
    max_stock_asset_ratio: float = 0.05
    max_industry_deviation: float = 0.10
    max_cancel_rate: float = 0.20
    max_daily_drawdown: float = 0.02

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        checks = (
            ("单笔占日均量上限", self.max_order_adv_ratio, False),
            ("单票资产占比上限", self.max_stock_asset_ratio, False),
            ("行业偏离上限", self.max_industry_deviation, True),
            ("撤单率上限", self.max_cancel_rate, True),
            ("日回撤上限", self.max_daily_drawdown, False),
        )
        for label, value, allow_zero in checks:
            if not 0 <= value <= 1:
                raise RiskLimitError(f"{label}必须在 [0, 1] 内，当前 {value}")
            if not allow_zero and value == 0:
                raise RiskLimitError(f"{label}必须为正数")

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> RiskLimits:
        """从策略配置/字典构造，忽略无关字段。"""
        kwargs = {
            field_name: float(values[field_name])
            for field_name in RISK_LIMIT_FIELDS
            if field_name in values
        }
        return cls(**kwargs)


@dataclass(frozen=True)
class RiskContext:
    """评估时点的市场与账户快照。

    - `avg_daily_volume`：标的日均成交量（股），缺失则跳过 ADV 规则
    - `portfolio_value`：账户总资产，缺失则跳过仓位/行业规则
    - `position_value`：该标的当前持仓市值
    - `industry_value`：该标的所属行业当前持仓市值
    - `industry_benchmark_weight`：基准中该行业权重（0–1）
    - 撤单率按窗口内累计值计算：canceled / submitted
    - `daily_return`：当日收益率（-0.025 表示回撤 2.5%）
    """

    avg_daily_volume: float | None = None
    portfolio_value: float | None = None
    position_value: float = 0.0
    industry_value: float = 0.0
    industry_benchmark_weight: float | None = None
    canceled_orders: int = 0
    submitted_orders: int = 0
    daily_return: float | None = None


@dataclass(frozen=True)
class RiskViolation:
    """一条被触发的风控规则。"""

    code: str
    rule: str
    limit: float
    observed: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "rule": self.rule,
            "limit": self.limit,
            "observed": self.observed,
            "message": self.message,
        }


@dataclass(frozen=True)
class RiskDecision:
    """风控结论；`violations` 为空即放行。"""

    approved: bool
    violations: tuple[RiskViolation, ...] = ()
    checked: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()

    @property
    def rejected(self) -> bool:
        return not self.approved

    @property
    def primary_code(self) -> str | None:
        return self.violations[0].code if self.violations else None

    @property
    def reason_text(self) -> str:
        return "；".join(v.message for v in self.violations)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(v.code for v in self.violations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "codes": list(self.codes),
            "violations": [v.to_dict() for v in self.violations],
            "checked": list(self.checked),
            "skipped": list(self.skipped),
            "reason": self.reason_text,
        }


def _side_value(order: Any) -> str:
    value = getattr(order.side, "value", order.side)
    return str(value).lower()


def _exceeds(observed: float, limit: float) -> bool:
    return observed > limit + _EPS


class PreTradeRisk:
    """盘前风控评估器；无状态、无副作用。

    `compliance` 可选注入合规预检器（`ComplianceChecker`）；提供
    `compliance_context` 时先跑红线预检，命中即返回拒绝，不再计算标准五条。
    """

    def __init__(self, limits: RiskLimits | None = None, *, compliance: Any = None) -> None:
        self.limits = limits or RiskLimits()
        self.compliance = compliance

    @classmethod
    def from_config(cls, config: Any, *, compliance: Any = None) -> PreTradeRisk:
        """从策略配置 `risk` 段（pydantic 模型或字典）构造。"""
        values = config.model_dump() if hasattr(config, "model_dump") else dict(config)
        return cls(RiskLimits.from_mapping(values), compliance=compliance)

    def evaluate(
        self,
        order: Any,
        price: float | None,
        context: RiskContext,
        *,
        compliance_context: Any | None = None,
        action: str = "submit",
    ) -> RiskDecision:
        """按合规红线（可选）与五条规则评估订单；不修改任何传入对象。"""
        compliance_checked: tuple[str, ...] = ()
        if self.compliance is not None and compliance_context is not None:
            compliance_decision = self.compliance.check(order, action, compliance_context)
            if compliance_decision.rejected:
                return RiskDecision(
                    approved=False,
                    violations=tuple(
                        RiskViolation(
                            code=violation.code,
                            rule=violation.rule,
                            limit=violation.limit,
                            observed=violation.observed,
                            message=violation.message,
                        )
                        for violation in compliance_decision.violations
                    ),
                    checked=("compliance",),
                )
            compliance_checked = ("compliance",)

        quantity = int(order.quantity)
        if quantity <= 0:
            raise ValueError(f"订单数量必须为正，当前 {quantity}")
        is_buy = _side_value(order) == "buy"
        raw_price = price if price is not None else getattr(order, "price", None)
        order_price = float(raw_price) if raw_price is not None else None
        if is_buy and (order_price is None or order_price <= 0):
            raise ValueError("买入订单需要有效价格以评估仓位与行业风控")

        violations: list[RiskViolation] = []
        checked: list[str] = []
        skipped: list[str] = []
        limits = self.limits

        if context.avg_daily_volume is None or context.avg_daily_volume <= 0:
            skipped.append(RULE_ORDER_ADV)
        else:
            checked.append(RULE_ORDER_ADV)
            ratio = quantity / context.avg_daily_volume
            if _exceeds(ratio, limits.max_order_adv_ratio):
                violations.append(
                    RiskViolation(
                        code=CODE_ORDER_ADV,
                        rule=RULE_ORDER_ADV,
                        limit=limits.max_order_adv_ratio,
                        observed=ratio,
                        message=(
                            f"单笔 {quantity} 股占日均成交量 {ratio:.2%}，"
                            f"超过上限 {limits.max_order_adv_ratio:.2%}"
                        ),
                    )
                )

        if (
            not is_buy
            or order_price is None
            or context.portfolio_value is None
            or context.portfolio_value <= 0
        ):
            skipped.extend([RULE_STOCK_CONCENTRATION, RULE_INDUSTRY_DEVIATION])
        else:
            notional = quantity * float(order_price)
            checked.append(RULE_STOCK_CONCENTRATION)
            stock_weight = (context.position_value + notional) / context.portfolio_value
            if _exceeds(stock_weight, limits.max_stock_asset_ratio):
                violations.append(
                    RiskViolation(
                        code=CODE_STOCK_CONCENTRATION,
                        rule=RULE_STOCK_CONCENTRATION,
                        limit=limits.max_stock_asset_ratio,
                        observed=stock_weight,
                        message=(
                            f"买入后单票占比 {stock_weight:.2%}，"
                            f"超过上限 {limits.max_stock_asset_ratio:.2%}"
                        ),
                    )
                )

            if context.industry_benchmark_weight is None:
                skipped.append(RULE_INDUSTRY_DEVIATION)
            else:
                checked.append(RULE_INDUSTRY_DEVIATION)
                industry_weight = (context.industry_value + notional) / context.portfolio_value
                deviation = abs(industry_weight - float(context.industry_benchmark_weight))
                if _exceeds(deviation, limits.max_industry_deviation):
                    violations.append(
                        RiskViolation(
                            code=CODE_INDUSTRY_DEVIATION,
                            rule=RULE_INDUSTRY_DEVIATION,
                            limit=limits.max_industry_deviation,
                            observed=deviation,
                            message=(
                                f"买入后行业权重偏离 {deviation:.2%}，"
                                f"超过上限 {limits.max_industry_deviation:.2%}"
                            ),
                        )
                    )

        if context.submitted_orders <= 0:
            skipped.append(RULE_CANCEL_RATE)
        else:
            checked.append(RULE_CANCEL_RATE)
            rate = max(context.canceled_orders, 0) / context.submitted_orders
            if _exceeds(rate, limits.max_cancel_rate):
                violations.append(
                    RiskViolation(
                        code=CODE_CANCEL_RATE,
                        rule=RULE_CANCEL_RATE,
                        limit=limits.max_cancel_rate,
                        observed=rate,
                        message=(
                            f"累计撤单率 {rate:.2%}"
                            f"（{context.canceled_orders}/{context.submitted_orders}），"
                            f"超过上限 {limits.max_cancel_rate:.2%}"
                        ),
                    )
                )

        if context.daily_return is None:
            skipped.append(RULE_DAILY_DRAWDOWN)
        else:
            checked.append(RULE_DAILY_DRAWDOWN)
            drawdown = max(0.0, -float(context.daily_return))
            if _exceeds(drawdown, limits.max_daily_drawdown):
                violations.append(
                    RiskViolation(
                        code=CODE_DAILY_DRAWDOWN,
                        rule=RULE_DAILY_DRAWDOWN,
                        limit=limits.max_daily_drawdown,
                        observed=drawdown,
                        message=(
                            f"当日回撤 {drawdown:.2%}，超过上限 {limits.max_daily_drawdown:.2%}"
                        ),
                    )
                )

        return replace(
            RiskDecision(
                approved=not violations,
                violations=tuple(violations),
                checked=tuple(checked),
                skipped=tuple(skipped),
            ),
            checked=compliance_checked + tuple(checked),
        )
