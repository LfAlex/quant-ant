"""配置解析层：基线 → patch → 补全审计 → 字段权限/冻结区 → 跨字段校验。

设计 4.2/4.3/4.4/4.5 与落地 4.2：任何不合法输入都必须返回明确错误码，
不允许静默取最新版本、替调用方"修好"配置，或用默认值掩盖必须显式的字段。
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from psycopg.connection import Connection
from pydantic import ValidationError

from quant.strategy.config import (
    WEIGHT_SUM_TOLERANCE,
    FactorWeight,
    StrategyConfig,
    StrategyConfigError,
    known_factor_names,
)

CURRENT_CONFIG_SCHEMA_VERSION = 1

ALLOWED_PATH_PREFIXES = (
    "factors",
    "selection.",
    "filters.",
    "portfolio.",
    "exit_rules.",
    "risk.",
    "confirm.",
)
# 冻结区：换费用/滑点/参与率/基准/区间就能"换一把尺子"造结果，统计上不可比。
FROZEN_PATHS = (
    "backtest.start",
    "backtest.end",
    "backtest.benchmark",
    "backtest.deal",
    "backtest.fee",
    "backtest.stamp",
    "backtest.slippage",
    "backtest.participation_cap",
    "backtest.initial_cash",
    "universe",
    "degraded",
    "degraded_reason",
)
# 风控上限只许收紧：数值越小越紧。
TIGHTEN_ONLY_PREFIXES = ("risk.",)
TIGHTEN_ONLY_PATHS = (
    "portfolio.max_weight",
    "portfolio.turnover_cap",
    "portfolio.industry_max_weight",
    "portfolio.industry_max_deviation",
)
# 必须显式、禁止代填；confirm 仅在 style=short_term 时必填（由 schema 校验兜底）。
REQUIRED_EXPLICIT = ("name", "factors", "exit_rules")
SAFE_DEFAULT_NOTE = {
    "selection.top_n": "默认 30 只",
    "selection.max_weight": "默认 1.0",
    "selection.weighting": "默认 fixed",
    "selection.ic_lookback_days": "默认 60 日回看",
    "portfolio.optimizer": "默认 ic_weight",
    "portfolio.risk_aversion": "默认 1.0",
    "portfolio.covariance_lookback_days": "默认 60 日",
    "risk.max_order_adv_ratio": "默认 0.01",
    "risk.max_stock_asset_ratio": "默认 0.05",
    "risk.max_industry_deviation": "默认 0.10",
    "risk.max_cancel_rate": "默认 0.20",
    "risk.max_daily_drawdown": "默认 0.02",
}
_WEIGHT_COLLATERAL_EPS = 1e-9
_TIGHTEN_EPS = 1e-12
_MISSING = object()
_ERROR_PRIORITY = (
    "FIELD_FROZEN",
    "FIELD_FORBIDDEN",
    "FACTOR_NOT_FOUND",
    "FACTOR_NOT_IN_CONFIG",
    "UNKNOWN_FIELD",
    "REQUIRED_FIELD_MISSING",
    "WEIGHT_NON_POSITIVE",
    "WEIGHT_SUM_INVALID",
    "CONFIRM_REQUIRED",
    "EXIT_RULE_CONFLICT",
    "EXIT_RULE_MISSING",
    "INVALID_VALUE",
)


class ResolverError(ValueError):
    """解析失败的明确错误码；调用方不得静默回退到最新基线。"""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


@dataclass(frozen=True)
class PatchOp:
    """单条显式路径操作；`unset` 表示回到"未设置"，与 `set null` 不同。"""

    op: Literal["set", "unset"]
    path: str
    value: Any = None

    def __post_init__(self) -> None:
        if self.op not in ("set", "unset"):
            raise ValueError(f"未知 patch 操作 {self.op!r}，可选：set/unset")
        if not isinstance(self.path, str) or not self.path.strip():
            raise ValueError("patch path 不能为空")

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"op": self.op, "path": self.path}
        if self.op == "set":
            data["value"] = self.value
        return data


@dataclass(frozen=True)
class Baseline:
    """按 name + owner（+ version）解析出的策略基线行。"""

    strategy_id: int
    name: str
    version: int
    status: str
    owner_id: int | None
    config: StrategyConfig
    config_hash: str
    schema_version: int
    lineage: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WeightDeltaResult:
    """权重增量归一化结果；未点名因子的实际变化单独回显。"""

    factors: tuple[FactorWeight, ...]
    before: Mapping[str, float]
    after: Mapping[str, float]
    normalized_fields: Mapping[str, Mapping[str, float]]
    collateral_changes: Mapping[str, Mapping[str, float]]


@dataclass(frozen=True)
class ResolvedConfig:
    """解析后的有效配置与审计信息，可直接落库或用于 trial 登记。"""

    config: StrategyConfig
    config_hash: str
    schema_version: int
    defaulted_fields: tuple[str, ...] = ()
    normalized_fields: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    removed_fields: tuple[str, ...] = ()
    applied_ops: tuple[Mapping[str, Any], ...] = ()
    collateral_changes: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    warnings: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "config": self.config.to_dict(),
            "config_hash": self.config_hash,
            "config_schema_version": self.schema_version,
            "defaulted_fields": list(self.defaulted_fields),
            "normalized_fields": {
                name: dict(value) for name, value in self.normalized_fields.items()
            },
            "removed_fields": list(self.removed_fields),
            "applied_ops": [dict(item) for item in self.applied_ops],
            "collateral_changes": {
                name: dict(value) for name, value in self.collateral_changes.items()
            },
            "warnings": [dict(item) for item in self.warnings],
        }


def _config_factor_names(data: Mapping[str, Any]) -> set[str]:
    filters = data.get("filters") or {}
    names = {
        str(item.get("name"))
        for item in data.get("factors") or []
        if isinstance(item, Mapping) and item.get("name")
    }
    names |= set(filters.get("factor_min") or {})
    names |= set(filters.get("factor_max") or {})
    return names


def _format_available(rows: Sequence[Sequence[Any]]) -> list[dict[str, Any]]:
    return [
        {"version": int(row[2]), "status": str(row[5])} for row in sorted(rows, key=lambda r: r[2])
    ]


def _jsonable(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _as_json(value: Any) -> Any:
    if value is None:
        return {}
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def resolve_baseline(
    conn: Connection,
    *,
    name: str,
    owner_id: int | None,
    version: int | None = None,
    expected_hash: str | None = None,
    base_config_hash: str | None = None,
) -> Baseline:
    """按名称 + 归属解析基线；version 缺省只接受唯一的 active 版本。

    - `expected_hash`：调用方声称读到的 hash，不符报 `BASELINE_STALE`；
    - `base_config_hash`：快照登记的基线 hash，线上内容已变报 `BASELINE_CHANGED`；
    - 同名存在其他 owner 的策略时返回 `BASELINE_FORBIDDEN`，不跨 owner 取用；
    - 同名多个 active 属数据异常，返回 `BASELINE_AMBIGUOUS`。
    """
    sql = (
        "SELECT strategy_id, name, version, config, lineage, status, owner_id, "
        "config_schema_version FROM strategy_config "
        "WHERE name = %s AND owner_id IS NOT DISTINCT FROM %s"
    )
    with conn.cursor() as cur:
        cur.execute(sql, (name, owner_id))
        rows = cur.fetchall()

    if version is None:
        active = [row for row in rows if row[5] == "active"]
        if len(active) > 1:
            raise ResolverError(
                "BASELINE_AMBIGUOUS",
                f"策略 {name} 存在多个 active 版本",
                {"strategy_name": name, "strategy_ids": [row[0] for row in active]},
            )
        matched = active
    else:
        matched = [row for row in rows if int(row[2]) == version]

    if not matched:
        if rows:
            reason = (
                f"owner={owner_id} 下没有 active 版本" if version is None else f"找不到 v{version}"
            )
            raise ResolverError(
                "BASELINE_NOT_FOUND",
                f"策略 {name} {reason}",
                {
                    "strategy_name": name,
                    "version": version,
                    "owner_id": owner_id,
                    "available": _format_available(rows),
                },
            )
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT owner_id FROM strategy_config WHERE name = %s", (name,))
            owners = [row[0] for row in cur.fetchall()]
        if owners:
            raise ResolverError(
                "BASELINE_FORBIDDEN",
                f"策略 {name} 不属于 owner={owner_id}",
                {"strategy_name": name, "owner_id": owner_id, "owners": owners},
            )
        raise ResolverError(
            "BASELINE_NOT_FOUND",
            f"找不到策略 {name}" + (f" v{version}" if version is not None else ""),
            {
                "strategy_name": name,
                "version": version,
                "owner_id": owner_id,
                "available": [],
            },
        )

    strategy_id, row_name, row_version, raw_config, raw_lineage, status, row_owner, row_schema = (
        matched[0]
    )
    raw_config = dict(raw_config or {})
    lineage = dict(_as_json(raw_lineage) or {})
    schema_version = int(row_schema or CURRENT_CONFIG_SCHEMA_VERSION)
    if schema_version > CURRENT_CONFIG_SCHEMA_VERSION:
        raise ResolverError(
            "CONFIG_SCHEMA_UNSUPPORTED",
            f"策略 {name} v{row_version} 的配置 schema v{schema_version} 高于当前 v"
            f"{CURRENT_CONFIG_SCHEMA_VERSION}",
            {"strategy_id": int(strategy_id), "schema_version": schema_version},
        )

    try:
        config = StrategyConfig.from_dict(
            raw_config, known_factors=_config_factor_names(raw_config)
        )
    except StrategyConfigError as exc:
        raise ResolverError(
            "CONFIG_INVALID",
            f"策略 {name} v{row_version} 配置无法规范化：{exc}",
            {"strategy_id": int(strategy_id)},
        ) from exc

    actual_hash = config.config_hash
    if expected_hash is not None and str(expected_hash) != actual_hash:
        raise ResolverError(
            "BASELINE_STALE",
            f"策略 {name} v{row_version} 的配置已不是声称的版本，请重新读取",
            {
                "strategy_id": int(strategy_id),
                "expected_hash": str(expected_hash),
                "actual_hash": actual_hash,
            },
        )
    if base_config_hash is not None and str(base_config_hash) != actual_hash:
        raise ResolverError(
            "BASELINE_CHANGED",
            f"策略 {name} 在快照之后被改动，需重基或放弃发布",
            {
                "strategy_id": int(strategy_id),
                "base_config_hash": str(base_config_hash),
                "actual_hash": actual_hash,
            },
        )

    claimed = lineage.get("config_hash")
    if claimed is None:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE strategy_config "
                "SET lineage = jsonb_set(COALESCE(lineage, '{}'::jsonb), "
                "'{config_hash}', to_jsonb(%s::text), true) "
                "WHERE strategy_id = %s",
                (actual_hash, int(strategy_id)),
            )
    elif str(claimed) != actual_hash:
        raise ResolverError(
            "BASELINE_CHANGED",
            f"策略 {name} v{row_version} 的历史 hash 与当前配置不一致",
            {
                "strategy_id": int(strategy_id),
                "lineage_hash": str(claimed),
                "actual_hash": actual_hash,
            },
        )

    return Baseline(
        strategy_id=int(strategy_id),
        name=str(row_name),
        version=int(row_version),
        status=str(status),
        owner_id=row_owner,
        config=config,
        config_hash=actual_hash,
        schema_version=schema_version,
        lineage=lineage,
    )


def _split_path(path: str) -> list[str]:
    parts = [part for part in path.split(".") if part]
    if not parts:
        raise ResolverError("INVALID_VALUE", f"非法 patch 路径 {path!r}", {"path": path})
    return parts


def _is_frozen(path: str) -> bool:
    return path in FROZEN_PATHS or path.startswith("backtest.")


def _is_allowed(path: str) -> bool:
    for prefix in ALLOWED_PATH_PREFIXES:
        if path == prefix:
            return True
        if prefix.endswith(".") and path.startswith(prefix):
            return True
        if not prefix.endswith(".") and path.startswith(prefix + "."):
            return True
    return False


def _is_tighten_only(path: str) -> bool:
    return path in TIGHTEN_ONLY_PATHS or any(path.startswith(p) for p in TIGHTEN_ONLY_PREFIXES)


def _list_index(part: str, path: str) -> int:
    try:
        index = int(part)
    except ValueError as exc:
        raise ResolverError(
            "INVALID_VALUE", f"路径 {path} 需要数字下标，收到 {part!r}", {"path": path}
        ) from exc
    if index < 0:
        raise ResolverError("INVALID_VALUE", f"路径 {path} 下标不能为负", {"path": path})
    return index


def _lookup(data: Any, parts: Sequence[str]) -> Any:
    node = data
    for part in parts:
        if isinstance(node, dict):
            if part not in node:
                return _MISSING
            node = node[part]
        elif isinstance(node, list):
            index = int(part) if part.isdigit() else -1
            if index < 0 or index >= len(node):
                return _MISSING
            node = node[index]
        else:
            return _MISSING
    return node


def _set_path(data: dict[str, Any], parts: Sequence[str], value: Any, path: str) -> None:
    node: Any = data
    for part in parts[:-1]:
        if isinstance(node, list):
            index = _list_index(part, path)
            if index >= len(node):
                raise ResolverError("INVALID_VALUE", f"路径 {path} 下标越界", {"path": path})
            node = node[index]
        elif isinstance(node, dict):
            child = node.get(part)
            if not isinstance(child, (dict, list)):
                child = {}
                node[part] = child
            node = child
        else:
            raise ResolverError("INVALID_VALUE", f"路径 {path} 无法继续下钻", {"path": path})
    last = parts[-1]
    if isinstance(node, list):
        index = _list_index(last, path)
        if index >= len(node):
            raise ResolverError("INVALID_VALUE", f"路径 {path} 下标越界", {"path": path})
        node[index] = value
    elif isinstance(node, dict):
        node[last] = value
    else:
        raise ResolverError("INVALID_VALUE", f"路径 {path} 无法赋值", {"path": path})


def _unset_path(data: dict[str, Any], parts: Sequence[str], path: str) -> bool:
    node: Any = data
    for part in parts[:-1]:
        if isinstance(node, dict):
            if part not in node:
                return False
            node = node[part]
        elif isinstance(node, list):
            index = int(part) if part.isdigit() else -1
            if index < 0 or index >= len(node):
                return False
            node = node[index]
        else:
            return False
    last = parts[-1]
    if isinstance(node, dict):
        if last not in node:
            return False
        del node[last]
        return True
    if isinstance(node, list):
        index = int(last) if last.isdigit() else -1
        if index < 0 or index >= len(node):
            return False
        node.pop(index)
        return True
    return False


def _assert_tighten_only(base: StrategyConfig, path: str, value: Any) -> None:
    if not _is_tighten_only(path):
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return
    if not math.isfinite(float(value)):
        raise ResolverError(
            "INVALID_VALUE", f"{path} 必须是有限数值", {"path": path, "value": value}
        )
    baseline_value = _lookup(base.to_dict(), _split_path(path))
    if baseline_value is _MISSING or baseline_value is None:
        return
    if not isinstance(baseline_value, (int, float)):
        return
    if float(value) > float(baseline_value) + _TIGHTEN_EPS:
        raise ResolverError(
            "FIELD_FORBIDDEN",
            f"{path} 只许收紧：基线 {baseline_value}，尝试放宽到 {value}",
            {"path": path, "baseline": baseline_value, "value": value},
        )


def _coerce_factor_map(factors: Sequence[Any]) -> tuple[dict[str, float], dict[str, list[str]]]:
    weights: dict[str, float] = {}
    pres: dict[str, list[str]] = {}
    for item in factors:
        if isinstance(item, FactorWeight):
            name, weight, pre = item.name, float(item.weight), list(item.pre)
        elif isinstance(item, Mapping):
            name = str(item.get("name"))
            weight = item.get("weight")
            pre = list(item.get("pre") or [])
        else:
            raise ResolverError(
                "INVALID_VALUE", f"无法识别的因子条目 {item!r}", {"factor": repr(item)}
            )
        if not name:
            raise ResolverError("INVALID_VALUE", "因子名不能为空", {"factor": item})
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise ResolverError(
                "INVALID_VALUE", f"因子 {name} 的权重必须是数值", {"factor": name, "weight": weight}
            )
        if not math.isfinite(float(weight)):
            raise ResolverError(
                "INVALID_VALUE", f"因子 {name} 的权重不能是 NaN/inf", {"factor": name}
            )
        weights[name] = float(weight)
        pres[name] = pre
    return weights, pres


def apply_weight_deltas(
    factors: Sequence[FactorWeight | Mapping[str, Any]],
    deltas: Mapping[str, float],
) -> WeightDeltaResult:
    """按 sum=1 归一化权重增量；未点名因子保持相对比例并单独回显实际变化。"""
    weights, pres = _coerce_factor_map(factors)
    if not weights:
        raise ResolverError("INVALID_VALUE", "配置没有可调权重的因子", {"factors": []})

    for name, delta in deltas.items():
        if name not in weights:
            raise ResolverError(
                "FACTOR_NOT_IN_CONFIG",
                f"权重增量指向配置中不存在的因子 {name}",
                {"factor": name, "factors": list(weights)},
            )
        if isinstance(delta, bool) or not isinstance(delta, (int, float)):
            raise ResolverError(
                "INVALID_VALUE", f"因子 {name} 的权重增量必须是数值", {"factor": name}
            )
        if not math.isfinite(float(delta)):
            raise ResolverError(
                "INVALID_VALUE", f"因子 {name} 的权重增量不能是 NaN/inf", {"factor": name}
            )

    raw: dict[str, float] = dict(weights)
    for name, delta in deltas.items():
        target = weights[name] + float(delta)
        if target <= 0:
            raise ResolverError(
                "WEIGHT_NON_POSITIVE",
                f"因子 {name} 调整后权重 {target:g} ≤ 0；请改用 drop_factor 移除因子",
                {"factor": name, "before": weights[name], "delta": float(delta)},
            )
        raw[name] = target

    total = sum(raw.values())
    if not math.isfinite(total) or total <= 0:
        raise ResolverError("WEIGHT_SUM_INVALID", f"权重总和非法：{total}", {"factors": dict(raw)})
    after = {name: value / total for name, value in raw.items()}
    residual = abs(sum(after.values()) - 1.0)
    if residual > WEIGHT_SUM_TOLERANCE:
        raise ResolverError(
            "WEIGHT_SUM_INVALID",
            f"权重归一化后总和为 {sum(after.values()):.6f}",
            {"factors": dict(after)},
        )

    normalized_fields: dict[str, dict[str, float]] = {}
    collateral_changes: dict[str, dict[str, float]] = {}
    for name in weights:
        if name in deltas:
            normalized_fields[name] = {"before": weights[name], "after": after[name]}
        elif abs(after[name] - weights[name]) > _WEIGHT_COLLATERAL_EPS:
            collateral_changes[name] = {"before": weights[name], "after": after[name]}

    ordered = tuple(FactorWeight(name=name, weight=after[name], pre=pres[name]) for name in weights)
    return WeightDeltaResult(
        factors=ordered,
        before=dict(weights),
        after=dict(after),
        normalized_fields=normalized_fields,
        collateral_changes=collateral_changes,
    )


def _map_pydantic_error(err: Mapping[str, Any]) -> dict[str, Any]:
    loc = tuple(err.get("loc") or ())
    field_path = ".".join(str(part) for part in loc)
    message = str(err.get("message") or err.get("msg") or "")
    err_type = str(err.get("type") or "")
    if err_type == "extra_forbidden":
        code = "UNKNOWN_FIELD"
    elif "未知因子" in message or "未知约束因子" in message:
        code = "FACTOR_NOT_FOUND"
    elif "权重之和必须为" in message:
        code = "WEIGHT_SUM_INVALID"
    elif "必须配置 confirm" in message:
        code = "CONFIRM_REQUIRED"
    elif loc and loc[0] == "exit_rules":
        code = "EXIT_RULE_MISSING" if "至少配置" in message else "EXIT_RULE_CONFLICT"
    elif err_type == "greater_than" and field_path.endswith("weight"):
        code = "WEIGHT_NON_POSITIVE"
    elif err_type == "missing" or (loc == ("factors",) and err_type == "too_short"):
        code = "REQUIRED_FIELD_MISSING"
    else:
        code = "INVALID_VALUE"
    return {"code": code, "field": field_path or None, "message": message}


def _raise_validation_error(exc: ValidationError) -> None:
    errors = [_map_pydantic_error(err) for err in exc.errors()]

    def priority(item: Mapping[str, Any]) -> int:
        code = str(item.get("code"))
        return _ERROR_PRIORITY.index(code) if code in _ERROR_PRIORITY else len(_ERROR_PRIORITY)

    errors.sort(key=priority)
    primary = errors[0]
    raise ResolverError(
        str(primary["code"]),
        str(primary["message"]),
        {"errors": errors, "field": primary.get("field")},
    )


def _feasibility_warning(report: Any) -> dict[str, Any]:
    detail = report.to_dict() if hasattr(report, "to_dict") else {"report": repr(report)}
    return {"code": "DATA_UNAVAILABLE", "detail": detail}


def resolve_config(
    base: StrategyConfig,
    ops: Sequence[PatchOp] = (),
    *,
    known_factors: frozenset[str] | set[str] | None = None,
    schema_version: int = CURRENT_CONFIG_SCHEMA_VERSION,
    weight_deltas: Mapping[str, float] | None = None,
    feasibility: Callable[[StrategyConfig], Any] | None = None,
) -> ResolvedConfig:
    """把基线 + patch 解析成合法完整配置；任何一步失败整笔拒绝。

    执行顺序固定：字段权限/冻结区 → 应用 ops → 权重归一化 → Schema 校验 →
    补全审计 → 等价判断 → 阈值可行性。`unset` 删除键（回到默认），`set null`
    保留显式 null，两者在审计结果中可区分。
    """
    if schema_version != CURRENT_CONFIG_SCHEMA_VERSION:
        raise ResolverError(
            "CONFIG_SCHEMA_UNSUPPORTED",
            f"不支持 config schema v{schema_version}，当前 v{CURRENT_CONFIG_SCHEMA_VERSION}",
            {"schema_version": schema_version},
        )

    raw = copy.deepcopy(base.to_dict())
    removed_fields: list[str] = []
    applied_ops: list[Mapping[str, Any]] = []
    for patch in ops:
        path = patch.path.strip()
        # 冻结区先于白名单：`backtest.*`/universe 等虽不在可调前缀里，也必须明确报冻结。
        if _is_frozen(path):
            raise ResolverError(
                "FIELD_FROZEN",
                f"{path} 属于冻结区，任何修改都会被拒绝",
                {"path": path, "field": path, "reason": "换尺子会破坏可比性"},
            )
        if not _is_allowed(path):
            raise ResolverError(
                "FIELD_FORBIDDEN",
                f"{path} 不在可调字段白名单",
                {"path": path, "field": path},
            )
        parts = _split_path(path)
        if patch.op == "set":
            _assert_tighten_only(base, path, patch.value)
            _set_path(raw, parts, _jsonable(patch.value), path)
        elif _unset_path(raw, parts, path):
            removed_fields.append(path)
        applied_ops.append(patch.to_dict())

    normalized_fields: dict[str, dict[str, float]] = {}
    collateral_changes: dict[str, dict[str, float]] = {}
    if weight_deltas:
        factors = raw.get("factors")
        if not isinstance(factors, list) or not factors:
            raise ResolverError(
                "FACTOR_NOT_IN_CONFIG",
                "配置没有因子，无法调整权重",
                {"factors": weight_deltas},
            )
        delta_result = apply_weight_deltas(factors, weight_deltas)
        raw["factors"] = [item.model_dump() for item in delta_result.factors]
        normalized_fields = {
            name: dict(value) for name, value in delta_result.normalized_fields.items()
        }
        collateral_changes = {
            name: dict(value) for name, value in delta_result.collateral_changes.items()
        }

    baseline_names = _config_factor_names(base.to_dict())
    if known_factors is None:
        allowed = baseline_names | set(known_factor_names())
    else:
        # 基线里已引用的存量因子不能因退役/未注册而卡住研究；新引用必须在 known 里。
        allowed = set(known_factors) | baseline_names

    try:
        config = StrategyConfig.model_validate(raw, context={"known_factors": allowed})
    except ValidationError as exc:
        _raise_validation_error(exc)

    missing_required = [
        path
        for path in REQUIRED_EXPLICIT
        if _lookup(raw, _split_path(path)) in (None, _MISSING, "", [])
    ]
    if missing_required:
        raise ResolverError(
            "REQUIRED_FIELD_MISSING",
            f"以下字段必须显式提供：{', '.join(missing_required)}",
            {"fields": missing_required},
        )

    defaulted_fields = tuple(
        path for path in SAFE_DEFAULT_NOTE if _lookup(raw, _split_path(path)) is _MISSING
    )
    warnings: list[dict[str, Any]] = []
    if defaulted_fields:
        warnings.append(
            {
                "code": "DEFAULTED_FIELDS",
                "detail": list(defaulted_fields),
                "notes": {path: SAFE_DEFAULT_NOTE[path] for path in defaulted_fields},
            }
        )

    if config.config_hash == base.config_hash:
        raise ResolverError(
            "NOOP_PATCH",
            "配置与基线等价，未产生新的候选",
            {"config_hash": config.config_hash},
        )

    if feasibility is not None:
        report = feasibility(config)
        verdict = getattr(report, "verdict", None)
        if verdict in ("threshold_infeasible", "infeasible"):
            detail = report.to_dict() if hasattr(report, "to_dict") else {"report": repr(report)}
            raise ResolverError(
                "THRESHOLD_INFEASIBLE",
                "因子阈值在全市场无交集，配置不可行",
                {"report": detail},
            )
        if verdict in ("data_unavailable", "not_measured"):
            warnings.append(_feasibility_warning(report))

    return ResolvedConfig(
        config=config,
        config_hash=config.config_hash,
        schema_version=schema_version,
        defaulted_fields=defaulted_fields,
        normalized_fields=normalized_fields,
        removed_fields=tuple(removed_fields),
        applied_ops=tuple(applied_ops),
        collateral_changes=collateral_changes,
        warnings=tuple(warnings),
    )
