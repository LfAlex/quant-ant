"""研究动作协议：8 类动作、服务端信封与 payload 结构模型。

模型输出的一端见《因子请求与解析.md》§1：只允许
`schema_version / action / payload / reason`，`campaign_id` 等由服务端补。
这里的 `ActionEnvelope` 是服务端在落库前构造的完整信封，模型填写的
campaign/generation 只做一致性校验，真实值以会话为准。
"""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from quant.research_ai.errors import ActionError, Code


class ActionName(StrEnum):
    PROPOSE_FACTOR = "propose_factor"
    MUTATE_FACTOR = "mutate_factor"
    PROPOSE_STRATEGY = "propose_strategy"
    ADJUST_WEIGHTS = "adjust_weights"
    PATCH_CONFIG = "patch_config"
    DROP_FACTOR = "drop_factor"
    REQUEST_DIAGNOSTICS = "request_diagnostics"
    STOP = "stop"


#: 阶段 1（无模型闭环）只开这五类；因子类动作等阶段 2。
STAGE1_ENABLED_ACTIONS: frozenset[ActionName] = frozenset(
    {
        ActionName.PATCH_CONFIG,
        ActionName.PROPOSE_STRATEGY,
        ActionName.ADJUST_WEIGHTS,
        ActionName.REQUEST_DIAGNOSTICS,
        ActionName.STOP,
    }
)

ENVELOPE_SCHEMA_VERSION = "research-action-v1"
MAX_PATCH_OPS = 64
MAX_WEIGHT_DELTAS = 64
MAX_METRIC_NAMES = 32
MAX_UNRESOLVED = 50


class ResearchAction(BaseModel):
    """模型输出信封；`campaign_id` / `idempotency_key` 不允许模型填写。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["research-action-v1"]
    action: ActionName = Field(strict=False)
    payload: dict[str, Any]
    reason: str


class ActionEnvelope(BaseModel):
    """服务端信封：在模型输出之上补充会话身份与幂等键。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["research-action-v1"] = ENVELOPE_SCHEMA_VERSION
    campaign_id: int = Field(gt=0)
    generation_id: int = Field(gt=0)
    parent_trial_id: int | None = Field(default=None, gt=0)
    idempotency_key: str = Field(min_length=8, max_length=160)
    action: ActionName = Field(strict=False)
    payload: dict[str, Any]
    reason: str | None = None


class PatchOpPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    op: Literal["set", "unset"]
    path: str = Field(min_length=1, max_length=200)
    value: Any = None


class PatchConfigPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ops: list[PatchOpPayload] = Field(min_length=1, max_length=MAX_PATCH_OPS)
    note: str | None = Field(default=None, max_length=500)


class AdjustWeightsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    weight_deltas: dict[str, Any] = Field(min_length=1, max_length=MAX_WEIGHT_DELTAS)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("weight_deltas")
    @classmethod
    def _numeric_deltas(cls, value: dict[str, Any]) -> dict[str, float]:
        deltas: dict[str, float] = {}
        for name, delta in value.items():
            if isinstance(delta, bool) or not isinstance(delta, (int, float)):
                raise ValueError(f"{name} 的 delta 必须是数值")
            if not math.isfinite(float(delta)):
                raise ValueError(f"{name} 的 delta 必须是有限数值")
            deltas[name] = float(delta)
        return deltas


class ProposeStrategyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    template: str | None = Field(default=None, max_length=100)
    baseline_name: str | None = Field(default=None, max_length=80)
    baseline_version: int | None = Field(default=None, gt=0)
    factors: list[dict[str, Any]] | None = None
    selection: dict[str, Any] | None = None
    exit_rules: dict[str, Any] | None = None
    hypothesis: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def _needs_source(self) -> ProposeStrategyPayload:
        if self.template is None and self.baseline_version is None:
            raise ValueError("必须提供 template 或 baseline_version")
        return self


class RequestDiagnosticsPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    trial_id: int = Field(gt=0)
    metric_names: list[str] | None = Field(default=None, max_length=MAX_METRIC_NAMES)


class StopPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    conclusion: str = Field(min_length=1, max_length=2000)
    unresolved: list[str] | None = Field(default=None, max_length=MAX_UNRESOLVED)


class ProposeFactorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, max_length=80)
    hypothesis: str = Field(min_length=1, max_length=1000)
    dsl: dict[str, Any]
    falsify_if: str | None = None
    expected_direction: str | None = None
    expected_ic_range: list[Any] | None = None
    related_factors: list[str] | None = None


class MutateFactorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    parent_trial_id: int = Field(gt=0)
    dsl: dict[str, Any]
    mutation_reason: str = Field(min_length=1, max_length=1000)
    falsify_if: str | None = None


class DropFactorPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    factor_name: str = Field(min_length=1, max_length=120)
    reason: str | None = Field(default=None, max_length=500)


PAYLOAD_MODELS: dict[ActionName, type[BaseModel]] = {
    ActionName.PROPOSE_FACTOR: ProposeFactorPayload,
    ActionName.MUTATE_FACTOR: MutateFactorPayload,
    ActionName.PROPOSE_STRATEGY: ProposeStrategyPayload,
    ActionName.ADJUST_WEIGHTS: AdjustWeightsPayload,
    ActionName.PATCH_CONFIG: PatchConfigPayload,
    ActionName.DROP_FACTOR: DropFactorPayload,
    ActionName.REQUEST_DIAGNOSTICS: RequestDiagnosticsPayload,
    ActionName.STOP: StopPayload,
}


class ActionReceipt(BaseModel):
    """解析结果；字段与解析步骤一一对应，便于落库与回传。"""

    model_config = ConfigDict(extra="forbid")

    accepted: bool
    code: str | None = None
    path: str | None = None
    detail: Any = None
    retryable: bool = False
    repaired: bool = False
    method: str | None = None
    action: str | None = None
    spec_hash: str | None = None
    payload: dict[str, Any] | None = None
    stats: dict[str, Any] | None = None
    campaign_id: int | None = None
    generation_id: int | None = None
    idempotency_key: str | None = None
    reason_truncated: bool = False


def check_envelope(
    envelope: ActionEnvelope, *, campaign_id: int, generation_id: int
) -> ActionEnvelope:
    """模型/日志里带的 campaign 与 generation 必须与会话一致。"""
    if envelope.campaign_id != campaign_id:
        raise ActionError(
            Code.ENVELOPE_MISMATCH,
            path="campaign_id",
            detail=f"campaign_id={envelope.campaign_id} 与会话 {campaign_id} 不一致",
        )
    if envelope.generation_id != generation_id:
        raise ActionError(
            Code.ENVELOPE_MISMATCH,
            path="generation_id",
            detail=f"generation_id={envelope.generation_id} 与会话 {generation_id} 不一致",
        )
    return envelope


def validate_payload(action: ActionName, payload: dict[str, Any]) -> BaseModel:
    """按动作校验 payload；错误由调用方统一映射为错误码。"""
    model = PAYLOAD_MODELS[action]
    return model.model_validate(payload)


__all__ = [
    "ActionEnvelope",
    "ActionName",
    "ActionReceipt",
    "AdjustWeightsPayload",
    "DropFactorPayload",
    "ENVELOPE_SCHEMA_VERSION",
    "MutateFactorPayload",
    "PAYLOAD_MODELS",
    "PatchConfigPayload",
    "PatchOpPayload",
    "ProposeFactorPayload",
    "ProposeStrategyPayload",
    "RequestDiagnosticsPayload",
    "ResearchAction",
    "STAGE1_ENABLED_ACTIONS",
    "StopPayload",
    "ValidationError",
    "check_envelope",
    "validate_payload",
]
