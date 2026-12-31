"""模型输出 → ActionReceipt 的流水线。

    extract → decode → size/depth guard → schema → stage → semantic → normalize → hash

每一步只做一件事，失败即返回该步错误码，不跳步、不猜测。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from quant.factor.dsl import DslError, canonical, validate_ast
from quant.research_ai.actions import (
    PAYLOAD_MODELS,
    STAGE1_ENABLED_ACTIONS,
    ActionName,
    ActionReceipt,
    ResearchAction,
)
from quant.research_ai.errors import ActionError, Code

FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
MAX_RESPONSE_BYTES = 128 * 1024
MAX_JSON_DEPTH = 32

DEFAULT_ALLOWED_PREFIXES = (
    "factors",
    "selection.",
    "filters.",
    "portfolio.",
    "exit_rules.",
    "risk.",
    "confirm.",
)
DEFAULT_FROZEN_PATHS = (
    "backtest.",
    "universe",
    "degraded",
    "degraded_reason",
    "name",
    "version",
    "status",
    "origin",
    "last_editor",
)


@dataclass
class RequestContext:
    """服务端事实。模型填的任何计数、快照、权限都不采信。"""

    known_factors: set[str] = field(default_factory=set)
    base_weights: dict[str, float] = field(default_factory=dict)
    available_history: int = 0
    fields: set[str] | None = None
    ops: set[str] | None = None
    allowed_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_PREFIXES
    frozen_paths: tuple[str, ...] = DEFAULT_FROZEN_PATHS
    existing_canonical: set[str] = field(default_factory=set)
    enabled_actions: frozenset[ActionName] = STAGE1_ENABLED_ACTIONS


# ---------------------------------------------------------------- 1. extract


def extract_json_text(text: str) -> tuple[str, str]:
    """取出 JSON 片段，返回 (json_text, method)。"""
    s = text.strip().lstrip("\ufeff")
    match = FENCE_RE.search(s)
    if match:
        return match.group(1).strip(), "fence"
    start, end = s.find("{"), s.rfind("}")
    if start == 0 and end == len(s) - 1:
        return s, "whole"
    if start != -1 and end > start:
        return s[start : end + 1], "braces"
    return s, "whole"


def _unbalanced(text: str) -> bool:
    return text.count("{") > text.count("}") or text.count("[") > text.count("]")


# ---------------------------------------------------------------- 2. decode


def _reject_constant(value: str) -> Any:
    # json.loads 默认接受 NaN / Infinity，不拦会一路传进回测
    raise ValueError(f"illegal constant {value}")


def _no_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key}")
        seen[key] = value
    return seen


def decode_strict(text: str) -> dict[str, Any]:
    return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicate)


def decode_lenient(text: str) -> dict[str, Any]:
    """只修中文标点与尾逗号。

    不自动改单引号：字符串内部可能真的含单引号，替换会把合法内容搞坏，
    宁可报 OUTPUT_NOT_JSON 让模型重试。
    """
    s = (
        text.replace("，", ",")
        .replace("：", ":")
        .replace("“", '"')
        .replace("”", '"')
        .replace("（", "(")
        .replace("）", ")")
        .replace("\u00a0", " ")
    )
    s = re.sub(r",\s*([}\]])", r"\1", s)  # 尾逗号
    return decode_strict(s)


def _json_depth(node: Any) -> int:
    if isinstance(node, dict):
        return 1 + max((_json_depth(value) for value in node.values()), default=0)
    if isinstance(node, list):
        return 1 + max((_json_depth(value) for value in node), default=0)
    return 0


# ---------------------------------------------------------------- 3. schema


def _map_validation(exc: ValidationError, *, prefix: str) -> ActionError:
    first = exc.errors()[0]
    loc = ".".join(str(part) for part in first["loc"])
    path = f"{prefix}.{loc}" if prefix and loc else (prefix or loc)
    err_type = first["type"]
    message = first["msg"]
    if err_type == "extra_forbidden":
        code = Code.UNKNOWN_FIELD
    elif err_type == "missing":
        code = Code.SCHEMA_INVALID
        message = f"缺少字段 {loc}"
    elif not prefix and err_type in (
        "dict_type",
        "list_type",
        "string_type",
        "int_type",
        "bool_type",
    ):
        code = Code.SCHEMA_INVALID
    else:
        code = Code.INVALID_VALUE
    return ActionError(code, path=path or None, detail=message)


def validate_schema(obj: Any) -> tuple[ActionName, dict[str, Any]]:
    try:
        envelope = ResearchAction.model_validate(obj)
    except ValidationError as exc:
        raise _map_validation(exc, prefix="") from exc

    try:
        PAYLOAD_MODELS[envelope.action].model_validate(envelope.payload)
    except ValidationError as exc:
        raise _map_validation(exc, prefix="payload") from exc
    return envelope.action, dict(envelope.payload)


# -------------------------------------------------------------- 4. semantic


def _check_path(path: str, ctx: RequestContext) -> None:
    p = path.strip()
    for frozen in ctx.frozen_paths:
        if p == frozen or p.startswith(frozen if frozen.endswith(".") else frozen + "."):
            raise ActionError(Code.FIELD_FROZEN, path=p, detail=f"{p} 属于冻结区，不可修改")
    if not any(p == prefix.rstrip(".") or p.startswith(prefix) for prefix in ctx.allowed_prefixes):
        raise ActionError(Code.FIELD_FORBIDDEN, path=p, detail=f"{p} 不在可调白名单")


def _from_dsl(exc: DslError) -> ActionError:
    path = "payload.dsl"
    if exc.path and exc.path != "dsl":
        suffix = exc.path[4:] if exc.path.startswith("dsl.") else exc.path
        path = f"{path}.{suffix}"
    return ActionError(Code(exc.code), path=path, detail=exc.detail, retryable=exc.retryable)


def validate_semantics(action: ActionName, payload: dict[str, Any], ctx: RequestContext) -> dict:
    info: dict[str, Any] = {}

    if action in (ActionName.PROPOSE_FACTOR, ActionName.MUTATE_FACTOR):
        try:
            stats = validate_ast(payload["dsl"], fields=ctx.fields, ops=ctx.ops)
        except DslError as exc:
            raise _from_dsl(exc) from exc
        if ctx.available_history and stats.lookback > ctx.available_history:
            raise ActionError(
                Code.DATA_INSUFFICIENT,
                path="payload.dsl",
                detail=f"需要 {stats.lookback} 天历史，快照只有 {ctx.available_history} 天",
            )
        if action == ActionName.PROPOSE_FACTOR:
            falsify = payload.get("falsify_if")
            if not isinstance(falsify, str) or not falsify.strip():
                raise ActionError(
                    Code.HYPOTHESIS_UNFALSIFIABLE,
                    path="payload.falsify_if",
                    detail="必须给出可判定的证伪条件",
                )
            if canonical(payload["dsl"]) in ctx.existing_canonical:
                raise ActionError(
                    Code.DUPLICATE_FACTOR,
                    path="payload.dsl",
                    detail="与既有因子规范化后完全相同",
                )
        info["stats"] = {
            "nodes": stats.nodes,
            "depth": stats.depth,
            "windows": list(stats.windows),
            "lookback": stats.lookback,
        }

    elif action == ActionName.ADJUST_WEIGHTS:
        deltas = payload["weight_deltas"]
        for name, delta in deltas.items():
            if name not in ctx.base_weights:
                raise ActionError(
                    Code.FACTOR_NOT_IN_CONFIG,
                    path=f"payload.weight_deltas.{name}",
                    detail=f"配置中没有因子 {name}",
                )
            if ctx.base_weights[name] + float(delta) <= 0:
                raise ActionError(
                    Code.WEIGHT_NON_POSITIVE,
                    path=f"payload.weight_deltas.{name}",
                    detail="权重降为 0 或负数，请改用 drop_factor",
                )

    elif action == ActionName.PATCH_CONFIG:
        for index, op in enumerate(payload["ops"]):
            if op["op"] == "set" and "value" not in op:
                raise ActionError(
                    Code.SCHEMA_INVALID,
                    path=f"payload.ops.{index}.value",
                    detail="set 必须带 value",
                )
            _check_path(op["path"], ctx)

    elif action == ActionName.DROP_FACTOR:
        if payload["factor_name"] not in ctx.base_weights:
            raise ActionError(
                Code.FACTOR_NOT_IN_CONFIG,
                path="payload.factor_name",
                detail="配置中没有该因子",
            )

    return info


# ------------------------------------------------------------- 5. normalize


def normalize_name(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not s or s[0].isdigit():
        s = "f_" + s
    return s[:40]


def normalize(action: ActionName, payload: dict[str, Any]) -> dict[str, Any]:
    out = {key: value for key, value in payload.items()}

    if action == ActionName.PROPOSE_FACTOR:
        out["dsl"] = json.loads(canonical(payload["dsl"]))
        slug = normalize_name(payload["name"])
        # 名字用规范化 AST 的哈希做后缀，天然防重名
        digest = hashlib.sha256(
            canonical({"action": action.value, "payload": {**out, "name": slug}}).encode()
        ).hexdigest()[:8]
        out["name"] = f"ai_{slug}_{digest}"
        out["hypothesis"] = str(payload["hypothesis"]).strip()[:500]
        if payload.get("falsify_if"):
            out["falsify_if"] = str(payload["falsify_if"]).strip()[:300]

    elif action == ActionName.MUTATE_FACTOR:
        out["dsl"] = json.loads(canonical(payload["dsl"]))
        out["mutation_reason"] = str(payload["mutation_reason"]).strip()[:500]

    elif action == ActionName.ADJUST_WEIGHTS:
        deltas = {key: round(float(value), 6) for key, value in payload["weight_deltas"].items()}
        base = payload.get("_base_weights", {})
        after = {key: round(value + deltas.get(key, 0.0), 6) for key, value in base.items()}
        if after:
            total = sum(after.values())
            out["before"] = {key: round(value, 6) for key, value in base.items()}
            out["after"] = {key: round(value / total, 6) for key, value in after.items()}
        out.pop("_base_weights", None)
        out["weight_deltas"] = deltas

    elif action == ActionName.PATCH_CONFIG:
        out["ops"] = [
            {
                "op": op["op"],
                "path": op["path"].strip(),
                **({"value": op["value"]} if "value" in op else {}),
            }
            for op in payload["ops"]
        ]

    elif action == ActionName.PROPOSE_STRATEGY:
        out["hypothesis"] = str(payload["hypothesis"]).strip()[:1000]
        if payload.get("template"):
            out["template"] = str(payload["template"]).strip()
        if payload.get("baseline_name"):
            out["baseline_name"] = str(payload["baseline_name"]).strip()

    elif action == ActionName.STOP:
        out["conclusion"] = str(payload["conclusion"]).strip()[:2000]
        if payload.get("unresolved"):
            out["unresolved"] = [str(item).strip()[:200] for item in payload["unresolved"]]

    elif action == ActionName.REQUEST_DIAGNOSTICS:
        if payload.get("metric_names"):
            out["metric_names"] = [str(item).strip()[:80] for item in payload["metric_names"]]

    elif action == ActionName.DROP_FACTOR:
        out["factor_name"] = str(payload["factor_name"]).strip()

    return out


# ------------------------------------------------------------------ 6. hash


def spec_hash(action: ActionName | str, payload: dict[str, Any]) -> str:
    name = action.value if isinstance(action, ActionName) else action
    body = {
        key: value
        for key, value in payload.items()
        if not key.startswith("_") and key not in ("before", "after")
    }
    canon = json.dumps(
        {"action": name, "payload": body},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canon.encode()).hexdigest()


# ------------------------------------------------------------- 7. pipeline


def _reject(err: ActionError, *, repaired: bool, method: str, action: str | None) -> ActionReceipt:
    return ActionReceipt(
        accepted=False,
        code=err.code.value,
        path=err.path,
        detail=err.detail,
        retryable=err.retryable,
        repaired=repaired,
        method=method,
        action=action,
    )


def handle_response(raw: str | bytes, ctx: RequestContext | None = None) -> ActionReceipt:
    ctx = ctx or RequestContext()
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(data) > MAX_RESPONSE_BYTES:
        return _reject(
            ActionError(
                Code.OUTPUT_TOO_LARGE,
                detail=f"响应 {len(data)} 字节，超过 {MAX_RESPONSE_BYTES}",
            ),
            repaired=False,
            method=None,
            action=None,
        )
    text, method = extract_json_text(data.decode("utf-8", errors="replace"))
    action: ActionName | None = None
    repaired = False

    # [2] 解码。截断单独判：补括号会把"模型没说完"伪装成"模型说错了"
    try:
        obj = decode_strict(text)
    except ValueError:
        if _unbalanced(text):
            return _reject(
                ActionError(Code.OUTPUT_TRUNCATED, detail="JSON 未闭合，疑似被 max_tokens 截断"),
                repaired=False,
                method=method,
                action=None,
            )
        try:
            obj = decode_lenient(text)
            repaired = True
        except ValueError as exc:
            return _reject(
                ActionError(Code.OUTPUT_NOT_JSON, detail=str(exc)),
                repaired=False,
                method=method,
                action=None,
            )

    if _json_depth(obj) > MAX_JSON_DEPTH:
        return _reject(
            ActionError(
                Code.SCHEMA_INVALID,
                path="payload",
                detail=f"JSON 嵌套深度超过 {MAX_JSON_DEPTH}",
            ),
            repaired=repaired,
            method=method,
            action=None,
        )

    # [3] 结构
    try:
        action, payload = validate_schema(obj)
    except ActionError as exc:
        return _reject(exc, repaired=repaired, method=method, action=None)

    # [3.5] 阶段开关：未启用的动作不进入语义校验与编排
    if action not in ctx.enabled_actions:
        return _reject(
            ActionError(
                Code.ACTION_DISABLED,
                path="action",
                detail=f"阶段 1 未启用 {action.value}",
            ),
            repaired=repaired,
            method=method,
            action=action.value,
        )

    # [4] 语义（把服务端权重注入，供归一化使用）
    checked = payload
    if action == ActionName.ADJUST_WEIGHTS:
        checked = {**payload, "_base_weights": dict(ctx.base_weights)}
    try:
        info = validate_semantics(action, checked, ctx)
    except ActionError as exc:
        return _reject(exc, repaired=repaired, method=method, action=action.value)

    # [5] 归一化 → [6] 哈希
    norm = normalize(action, checked)
    reason = obj.get("reason") if isinstance(obj, dict) else None
    return ActionReceipt(
        accepted=True,
        repaired=repaired,
        method=method,
        action=action.value,
        spec_hash=spec_hash(action, norm),
        payload=norm,
        stats=info.get("stats"),
        reason_truncated=isinstance(reason, str) and len(reason) > 2000,
    )
