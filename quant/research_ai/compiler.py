"""把合法动作编译成研究层草稿：patch 合并、权重归一化、模板取用。

编译链固定为 `api → orchestrator → store / snapshot / resolver / compiler`，
本模块只读模板/基线、只产出 `StrategyConfig`，**从不写 `strategy_config`**，
也绝不调用 `install_factory_configs`（它默认 active）。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from quant.research_ai.actions import ActionName
from quant.research_ai.errors import ActionError, Code
from quant.research_ai.resolver import (
    Baseline,
    PatchOp,
    ResolvedConfig,
    ResolverError,
    resolve_baseline,
    resolve_config,
)
from quant.strategy.config import StrategyConfig
from quant.strategy.factory import factory_template_dict

#: 单次动作对单个因子的权重增量上限（参考实现 README 的硬约束）
MAX_WEIGHT_DELTA = 0.15
#: 同一 campaign 内累计权重偏移上限（两次单次上限）
MAX_CUMULATIVE_WEIGHT_DELTA = 0.30


@dataclass(frozen=True)
class CompiledAction:
    """编译结果；`status=compiled` 才需要起 trial。"""

    action: str
    status: Literal["compiled", "noop", "control"]
    trial_required: bool = False
    config: StrategyConfig | None = None
    config_hash: str | None = None
    resolved_config_hash: str | None = None
    config_schema_version: int = 1
    code: str | None = None
    message: str | None = None
    defaulted_fields: tuple[str, ...] = ()
    removed_fields: tuple[str, ...] = ()
    applied_ops: tuple[Mapping[str, Any], ...] = ()
    normalized_fields: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    collateral_changes: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    warnings: tuple[Mapping[str, Any], ...] = ()
    diff: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    payload: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "status": self.status,
            "trial_required": self.trial_required,
            "config": self.config.to_dict() if self.config is not None else None,
            "config_hash": self.config_hash,
            "resolved_config_hash": self.resolved_config_hash,
            "config_schema_version": self.config_schema_version,
            "code": self.code,
            "message": self.message,
            "defaulted_fields": list(self.defaulted_fields),
            "removed_fields": list(self.removed_fields),
            "applied_ops": [dict(item) for item in self.applied_ops],
            "normalized_fields": {
                name: dict(value) for name, value in self.normalized_fields.items()
            },
            "collateral_changes": {
                name: dict(value) for name, value in self.collateral_changes.items()
            },
            "warnings": [dict(item) for item in self.warnings],
            "diff": {path: dict(value) for path, value in self.diff.items()},
            "payload": dict(self.payload) if self.payload is not None else None,
        }


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, Mapping):
            flat.update(_flatten(value, path))
        else:
            flat[path] = value
    return flat


def config_diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """逐叶子字段 diff；数组整体替换，与 resolver 的 patch 语义一致。"""
    left = _flatten(before)
    right = _flatten(after)
    diff: dict[str, dict[str, Any]] = {}
    for path in sorted(set(left) | set(right)):
        old, new = left.get(path), right.get(path)
        if old != new:
            diff[path] = {"before": copy.deepcopy(old), "after": copy.deepcopy(new)}
    return diff


def _compiled(
    action: ActionName,
    base: StrategyConfig,
    resolved: ResolvedConfig,
) -> CompiledAction:
    return CompiledAction(
        action=action.value,
        status="compiled",
        trial_required=True,
        config=resolved.config,
        config_hash=resolved.config_hash,
        resolved_config_hash=resolved.config_hash,
        config_schema_version=resolved.schema_version,
        defaulted_fields=resolved.defaulted_fields,
        removed_fields=resolved.removed_fields,
        applied_ops=resolved.applied_ops,
        normalized_fields=resolved.normalized_fields,
        collateral_changes=resolved.collateral_changes,
        warnings=resolved.warnings,
        diff=config_diff(base.to_dict(), resolved.config.to_dict()),
    )


def _resolve(
    action: ActionName,
    base: StrategyConfig,
    ops: Sequence[PatchOp],
    *,
    known_factors: Iterable[str] | None,
    feasibility: Callable[[StrategyConfig], Any] | None,
    weight_deltas: Mapping[str, float] | None = None,
) -> CompiledAction:
    try:
        resolved = resolve_config(
            base,
            ops,
            known_factors=set(known_factors) if known_factors is not None else None,
            feasibility=feasibility,
            weight_deltas=weight_deltas,
        )
    except ResolverError as exc:
        if exc.code != "NOOP_PATCH":
            raise
        noop_hash = exc.detail.get("config_hash")
        return CompiledAction(
            action=action.value,
            status="noop",
            trial_required=False,
            code=exc.code,
            message=exc.message,
            resolved_config_hash=str(noop_hash) if noop_hash else None,
            diff={},
        )
    return _compiled(action, base, resolved)


def _patch_ops(ops: Sequence[PatchOp | Mapping[str, Any]]) -> list[PatchOp]:
    patches: list[PatchOp] = []
    for item in ops:
        if isinstance(item, PatchOp):
            patches.append(item)
        else:
            op = str(item["op"])
            if op != "set" and op != "unset":
                raise ValueError(f"未知补丁操作 {op}")
            patches.append(PatchOp(op, str(item["path"]), item.get("value")))
    return patches


def compile_patch_config(
    base: StrategyConfig,
    ops: Sequence[PatchOp | Mapping[str, Any]],
    *,
    known_factors: Iterable[str] | None = None,
    feasibility: Callable[[StrategyConfig], Any] | None = None,
) -> CompiledAction:
    """patch_config：只做 patch 合并，不碰权重增量。"""
    return _resolve(
        ActionName.PATCH_CONFIG,
        base,
        _patch_ops(ops),
        known_factors=known_factors,
        feasibility=feasibility,
    )


def _baseline_from_payload(
    payload: Mapping[str, Any],
    *,
    conn: Any,
    owner_id: int | None,
) -> StrategyConfig:
    name = payload.get("baseline_name")
    version = payload.get("baseline_version")
    if not name or version is None or conn is None:
        raise ResolverError(
            "BASELINE_NOT_FOUND",
            "baseline_version 需要 baseline_name 与数据库连接",
            {"baseline_name": name, "baseline_version": version},
        )
    baseline: Baseline = resolve_baseline(
        conn, name=str(name), owner_id=owner_id, version=int(version)
    )
    return baseline.config


def _override_ops(prefix: str, value: Any) -> list[PatchOp]:
    """组字段覆盖展开到叶子路径，diff 才能逐字段对账；列表整体替换。"""
    if isinstance(value, Mapping):
        ops: list[PatchOp] = []
        for key, item in value.items():
            ops.extend(_override_ops(f"{prefix}.{key}", item))
        return ops
    return [PatchOp("set", prefix, value)]


def compile_propose_strategy(
    payload: Mapping[str, Any],
    *,
    conn: Any = None,
    owner_id: int | None = 1,
    known_factors: Iterable[str] | None = None,
    feasibility: Callable[[StrategyConfig], Any] | None = None,
) -> CompiledAction:
    """propose_strategy：模板/基线 + 显式字段覆盖；不触发 active 安装。"""
    template = payload.get("template")
    if template:
        base = StrategyConfig.from_dict(
            factory_template_dict(str(template)),
            known_factors=set(known_factors) if known_factors is not None else None,
        )
    else:
        base = _baseline_from_payload(payload, conn=conn, owner_id=owner_id)

    patches: list[PatchOp] = []
    for name in ("factors", "selection", "exit_rules"):
        value = payload.get(name)
        if value is not None:
            patches.extend(_override_ops(name, value))
    return _resolve(
        ActionName.PROPOSE_STRATEGY,
        base,
        patches,
        known_factors=known_factors,
        feasibility=feasibility,
    )


def _check_delta_limits(
    deltas: Mapping[str, float],
    prior_deltas: Mapping[str, float],
) -> None:
    for name, delta in deltas.items():
        value = float(delta)
        if not math.isfinite(value):
            raise ResolverError(
                "INVALID_VALUE", f"因子 {name} 的权重增量必须是有限数值", {"factor": name}
            )
        if abs(value) > MAX_WEIGHT_DELTA + 1e-12:
            raise ResolverError(
                "INVALID_VALUE",
                f"因子 {name} 单次权重增量 {value:+g} 超过 ±{MAX_WEIGHT_DELTA:g}",
                {"factor": name, "delta": value, "limit": MAX_WEIGHT_DELTA},
            )
        cumulative = float(prior_deltas.get(name, 0.0)) + value
        if abs(cumulative) > MAX_CUMULATIVE_WEIGHT_DELTA + 1e-12:
            raise ResolverError(
                "INVALID_VALUE",
                f"因子 {name} 累计权重偏移 {cumulative:+g} 超过 ±{MAX_CUMULATIVE_WEIGHT_DELTA:g}",
                {
                    "factor": name,
                    "cumulative": cumulative,
                    "limit": MAX_CUMULATIVE_WEIGHT_DELTA,
                },
            )


def compile_adjust_weights(
    base: StrategyConfig,
    weight_deltas: Mapping[str, float],
    *,
    prior_deltas: Mapping[str, float] | None = None,
    known_factors: Iterable[str] | None = None,
    feasibility: Callable[[StrategyConfig], Any] | None = None,
) -> CompiledAction:
    """adjust_weights：单次 ±0.15、单 campaign 累计 ±0.30，其余交给 resolver 归一化。"""
    prior = dict(prior_deltas or {})
    _check_delta_limits(weight_deltas, prior)
    return _resolve(
        ActionName.ADJUST_WEIGHTS,
        base,
        (),
        known_factors=known_factors,
        feasibility=feasibility,
        weight_deltas={name: float(value) for name, value in weight_deltas.items()},
    )


def compile_control(action: ActionName, payload: Mapping[str, Any] | None = None) -> CompiledAction:
    """request_diagnostics / stop：只产出控制结果，不起 trial。"""
    if action not in (ActionName.REQUEST_DIAGNOSTICS, ActionName.STOP):
        raise ActionError(
            Code.INVALID_VALUE,
            path="action",
            detail=f"{action.value} 不是控制类动作",
        )
    return CompiledAction(
        action=action.value,
        status="control",
        trial_required=False,
        payload=dict(payload or {}),
    )


def compile_action(
    action: ActionName,
    payload: Mapping[str, Any],
    *,
    base: StrategyConfig | None = None,
    conn: Any = None,
    owner_id: int | None = 1,
    known_factors: Iterable[str] | None = None,
    feasibility: Callable[[StrategyConfig], Any] | None = None,
    prior_deltas: Mapping[str, float] | None = None,
) -> CompiledAction:
    """动作分派；因子类动作在阶段 1 明确返回 `ACTION_DISABLED`。"""
    if action == ActionName.PATCH_CONFIG:
        if base is None:
            raise ResolverError("INVALID_VALUE", "patch_config 需要基线配置")
        return compile_patch_config(
            base,
            payload.get("ops") or (),
            known_factors=known_factors,
            feasibility=feasibility,
        )
    if action == ActionName.PROPOSE_STRATEGY:
        return compile_propose_strategy(
            payload,
            conn=conn,
            owner_id=owner_id,
            known_factors=known_factors,
            feasibility=feasibility,
        )
    if action == ActionName.ADJUST_WEIGHTS:
        if base is None:
            raise ResolverError("INVALID_VALUE", "adjust_weights 需要基线配置")
        return compile_adjust_weights(
            base,
            payload.get("weight_deltas") or {},
            prior_deltas=prior_deltas,
            known_factors=known_factors,
            feasibility=feasibility,
        )
    if action in (ActionName.REQUEST_DIAGNOSTICS, ActionName.STOP):
        return compile_control(action, payload)
    raise ActionError(
        Code.ACTION_DISABLED,
        path="action",
        detail=f"阶段 1 不编译因子类动作 {action.value}",
    )
