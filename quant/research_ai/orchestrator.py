"""研究编排器：动作幂等、预算原子预占、campaign/trial 状态机与代级收敛。

事务口径：去重、建 trial、预算预占在同一事务内完成；campaign 行锁把同项目
的并发提交串行化，预算在锁内读改写而不是「先查后写」。worker 失败不回滚
预算（成本已发生），只把失败原因写到 trial；预算追加必须走人工入口并留审计。
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.backtest.multiple_testing import expected_max_sharpe, psr_from_moments
from quant.core.db import require_row
from quant.research_ai.snapshot import canonical_hash

BUDGET_DIMENSIONS = (
    "tokens",
    "cost_cny",
    "trials",
    "cpu_hours",
    "wallclock_hours",
    "publish_count",
)
BUDGET_WARN_AT = 0.70
BUDGET_BRANCH_PAUSE_AT = 0.85
BUDGET_STOP_EXPERIMENTS_AT = 0.95
BUDGET_EXHAUSTED_AT = 1.0

NEW_BRANCH_ACTIONS = frozenset(
    {"propose_strategy", "propose_factor", "mutate_factor", "drop_factor"}
)
TRIAL_ACTIONS = frozenset(
    {
        "patch_config",
        "propose_strategy",
        "adjust_weights",
        "propose_factor",
        "mutate_factor",
        "drop_factor",
    }
)
CONTROL_ACTIONS = frozenset({"request_diagnostics", "stop"})

CAMPAIGN_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "draft": frozenset({"running", "rejected"}),
    "running": frozenset({"paused", "budget_exceeded", "converged", "awaiting_review", "rejected"}),
    "paused": frozenset({"running", "budget_exceeded", "rejected"}),
    "budget_exceeded": frozenset({"running", "paused"}),
    "converged": frozenset({"awaiting_review", "running"}),
    "awaiting_review": frozenset({"completed", "rejected"}),
    "completed": frozenset(),
    "rejected": frozenset(),
}

TRIAL_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "received": frozenset({"validated", "cancelled", "failed", "skipped"}),
    "validated": frozenset({"queued", "cancelled", "failed", "skipped"}),
    "queued": frozenset({"running", "cancelled", "failed", "skipped"}),
    "running": frozenset({"succeeded", "failed", "cancelled"}),
    "succeeded": frozenset({"scored"}),
    "failed": frozenset(),
    "cancelled": frozenset(),
    "scored": frozenset(),
    "skipped": frozenset(),
}
TRIAL_FINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "skipped"})

GENERATION_FINAL_STATUSES = ("converged", "stopped", "budget_exceeded")

DATA_UNAVAILABLE_CODES = frozenset({"DATA_INSUFFICIENT", "DATA_UNAVAILABLE"})


class OrchestratorError(ValueError):
    """编排拒绝的明确错误码；调用方不得静默吞掉或改写成成功。"""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class BudgetLevel(StrEnum):
    OK = "ok"
    WARN = "warn"
    BRANCH_PAUSED = "branch_paused"
    EXPERIMENTS_STOPPED = "experiments_stopped"
    EXHAUSTED = "exhausted"


_SEVERITY = {
    BudgetLevel.OK: 0,
    BudgetLevel.WARN: 1,
    BudgetLevel.BRANCH_PAUSED: 2,
    BudgetLevel.EXPERIMENTS_STOPPED: 3,
    BudgetLevel.EXHAUSTED: 4,
}


def level_at_least(level: BudgetLevel, threshold: BudgetLevel) -> bool:
    return _SEVERITY[level] >= _SEVERITY[threshold]


@dataclass(frozen=True)
class CampaignRow:
    campaign_id: int
    status: str
    budget: dict[str, float]
    usage: dict[str, float]


@dataclass(frozen=True)
class BudgetSnapshot:
    campaign_id: int
    level: BudgetLevel
    ratios: Mapping[str, float]
    usage: Mapping[str, float]
    budget: Mapping[str, float]


@dataclass(frozen=True)
class TrialSubmission:
    campaign_id: int
    generation_id: int
    idempotency_key: str
    action_type: str
    spec_hash: str
    snapshot_id: int
    resolved_config: Mapping[str, Any]
    resolved_config_hash: str
    config_schema_version: int = 1
    defaulted_fields: Sequence[str] = ()
    parent_trial_id: int | None = None
    hypothesis_id: int | None = None
    request: Mapping[str, Any] | None = None
    response: Mapping[str, Any] | None = None
    validation: Mapping[str, Any] | None = None
    reserve: Mapping[str, float] | None = None


@dataclass(frozen=True)
class SubmitResult:
    campaign_id: int
    generation_id: int
    trial_id: int | None
    action_id: int
    status: str
    spec_hash: str
    trial_status: str | None
    budget_level: BudgetLevel
    usage: Mapping[str, float]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateRank:
    trial_id: int
    rank: int
    dsr: float | None
    indeterminate: bool


@dataclass(frozen=True)
class GenerationClose:
    campaign_id: int
    generation_id: int
    status: str
    n_trial: int
    n_eff: float
    pbo: float | None
    frozen_params: Mapping[str, Any] = field(default_factory=dict)
    ranking: tuple[CandidateRank, ...] = ()


def _number(mapping: Mapping[str, Any], key: str) -> float:
    value = mapping.get(key)
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OrchestratorError("INVALID_VALUE", f"{key} 必须是数值", {"field": key})
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise OrchestratorError("INVALID_VALUE", f"{key} 必须是非负有限数值", {"field": key})
    return number


def _clean_map(value: Any, field_name: str) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OrchestratorError("INVALID_VALUE", f"{field_name} 必须是对象", {"field": field_name})
    return {str(key): _number(value, str(key)) for key in value}


def budget_level(usage: Mapping[str, Any], budget: Mapping[str, Any]) -> BudgetLevel:
    """取已登记维度的最大占用比例；未登记预算的维度视为不限量。"""
    ratios: list[float] = []
    for name in BUDGET_DIMENSIONS:
        limit = _number(budget, name)
        used = _number(usage, name)
        if limit <= 0:
            continue
        ratios.append(used / limit)
    if not ratios:
        return BudgetLevel.OK
    worst = max(ratios)
    if worst >= BUDGET_EXHAUSTED_AT:
        return BudgetLevel.EXHAUSTED
    if worst >= BUDGET_STOP_EXPERIMENTS_AT:
        return BudgetLevel.EXPERIMENTS_STOPPED
    if worst >= BUDGET_BRANCH_PAUSE_AT:
        return BudgetLevel.BRANCH_PAUSED
    if worst >= BUDGET_WARN_AT:
        return BudgetLevel.WARN
    return BudgetLevel.OK


def budget_ratios(usage: Mapping[str, Any], budget: Mapping[str, Any]) -> dict[str, float]:
    ratios: dict[str, float] = {}
    for name in BUDGET_DIMENSIONS:
        limit = _number(budget, name)
        if limit > 0:
            ratios[name] = _number(usage, name) / limit
    return ratios


def _gate(action_type: str, level: BudgetLevel) -> OrchestratorError | None:
    if level is BudgetLevel.EXHAUSTED:
        return OrchestratorError(
            "BUDGET_EXCEEDED",
            "预算已用尽，拒绝新调用",
            {"level": level.value, "action_type": action_type},
        )
    if action_type in TRIAL_ACTIONS:
        if level_at_least(level, BudgetLevel.EXPERIMENTS_STOPPED):
            return OrchestratorError(
                "BUDGET_EXPERIMENTS_STOPPED",
                "预算已达 95%，停止新实验，只允许诊断与收尾",
                {"level": level.value, "action_type": action_type},
            )
        if action_type in NEW_BRANCH_ACTIONS and level_at_least(level, BudgetLevel.BRANCH_PAUSED):
            return OrchestratorError(
                "BUDGET_BRANCH_PAUSED",
                "预算已达 85%，暂停新分支，只允许已有候选的诊断与调整",
                {"level": level.value, "action_type": action_type},
            )
    return None


def _warnings(level: BudgetLevel) -> tuple[str, ...]:
    if level is BudgetLevel.OK:
        return ()
    return (f"BUDGET_{level.value.upper()}",)


def _lock_campaign(conn: Connection, campaign_id: int) -> CampaignRow:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT campaign_id, status, budget, usage FROM research_campaign "
            "WHERE campaign_id = %s FOR UPDATE",
            (campaign_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise OrchestratorError(
            "CAMPAIGN_NOT_FOUND", f"研究项目不存在：{campaign_id}", {"campaign_id": campaign_id}
        )
    return CampaignRow(
        campaign_id=int(row[0]),
        status=str(row[1]),
        budget=_clean_map(row[2], "budget"),
        usage=_clean_map(row[3], "usage"),
    )


def _read_campaign(conn: Connection, campaign_id: int) -> CampaignRow:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT campaign_id, status, budget, usage FROM research_campaign "
            "WHERE campaign_id = %s",
            (campaign_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise OrchestratorError(
            "CAMPAIGN_NOT_FOUND", f"研究项目不存在：{campaign_id}", {"campaign_id": campaign_id}
        )
    return CampaignRow(
        campaign_id=int(row[0]),
        status=str(row[1]),
        budget=_clean_map(row[2], "budget"),
        usage=_clean_map(row[3], "usage"),
    )


def _apply_reserve(campaign: CampaignRow, reserve: Mapping[str, float]) -> dict[str, float]:
    unknown = sorted(set(reserve) - set(BUDGET_DIMENSIONS))
    if unknown:
        raise OrchestratorError(
            "INVALID_VALUE", f"未知预算维度：{', '.join(unknown)}", {"dimensions": unknown}
        )
    requested = {name: float(value) for name, value in reserve.items()}
    for name, value in requested.items():
        if not math.isfinite(value) or value < 0:
            raise OrchestratorError(
                "INVALID_VALUE", f"{name} 预占量必须是非负有限数值", {"field": name}
            )
        limit = _number(campaign.budget, name)
        used = _number(campaign.usage, name)
        if limit > 0 and used + value > limit + 1e-12:
            raise OrchestratorError(
                "BUDGET_EXCEEDED",
                f"{name} 预算不足：已用 {used:g} / 上限 {limit:g}，本次需 {value:g}",
                {
                    "dimension": name,
                    "used": used,
                    "limit": limit,
                    "requested": value,
                },
            )
    return {**campaign.usage, **{k: campaign.usage.get(k, 0.0) + v for k, v in requested.items()}}


def _write_usage(conn: Connection, campaign_id: int, usage: Mapping[str, float]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_campaign SET usage = %s, updated_at = now() WHERE campaign_id = %s",
            (Jsonb(dict(usage)), campaign_id),
        )


def _snapshot(campaign: CampaignRow) -> BudgetSnapshot:
    return BudgetSnapshot(
        campaign_id=campaign.campaign_id,
        level=budget_level(campaign.usage, campaign.budget),
        ratios=budget_ratios(campaign.usage, campaign.budget),
        usage=dict(campaign.usage),
        budget=dict(campaign.budget),
    )


def reserve_budget(
    conn: Connection,
    campaign_id: int,
    reserve: Mapping[str, float],
    *,
    persist_status: bool = True,
) -> BudgetSnapshot:
    """原子预占：行锁内读改写 usage；超限报 `BUDGET_EXCEEDED` 且不落半截状态。"""
    with conn.transaction():
        campaign = _lock_campaign(conn, campaign_id)
        usage = _apply_reserve(campaign, reserve)
        _write_usage(conn, campaign_id, usage)
        updated = CampaignRow(campaign.campaign_id, campaign.status, campaign.budget, usage)
        snapshot = _snapshot(updated)
        if persist_status and snapshot.level is BudgetLevel.EXHAUSTED:
            _mark_budget_exceeded(conn, campaign_id)
    return snapshot


def check_budget(
    conn: Connection, campaign_id: int, *, persist_status: bool = True
) -> BudgetSnapshot:
    campaign = _read_campaign(conn, campaign_id)
    snapshot = _snapshot(campaign)
    if persist_status and snapshot.level is BudgetLevel.EXHAUSTED:
        _mark_budget_exceeded(conn, campaign_id)
    return snapshot


def _mark_budget_exceeded(conn: Connection, campaign_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE research_campaign SET status = 'budget_exceeded', updated_at = now() "
            "WHERE campaign_id = %s AND status IN ('running', 'paused')",
            (campaign_id,),
        )


def create_campaign(
    conn: Connection,
    *,
    name: str,
    goal: str,
    protocol: Mapping[str, Any],
    created_by: str,
    budget: Mapping[str, Any] | None = None,
    base_strategy_id: int | None = None,
    base_version: int | None = None,
    base_config_hash: str | None = None,
    model: str | None = None,
    prompt_hash: str | None = None,
    protocol_hash: str | None = None,
    status: str = "draft",
    owner_id: int | None = None,
) -> int:
    if status not in CAMPAIGN_TRANSITIONS:
        raise OrchestratorError("INVALID_VALUE", f"未知项目状态：{status}", {"status": status})
    if not isinstance(protocol, Mapping) or not protocol:
        raise OrchestratorError("INVALID_VALUE", "protocol 必须是非空对象", {"field": "protocol"})
    raw_budget = _clean_map(budget, "budget")
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_campaign
              (name, goal, base_strategy_id, base_version, base_config_hash, status,
               budget, protocol, protocol_hash, model, prompt_hash, created_by, owner_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING campaign_id
            """,
            (
                name,
                goal,
                base_strategy_id,
                base_version,
                base_config_hash,
                status,
                Jsonb(raw_budget),
                Jsonb(dict(protocol)),
                protocol_hash or canonical_hash(dict(protocol)),
                model,
                prompt_hash,
                created_by,
                owner_id,
            ),
        )
        return int(require_row(cur.fetchone())[0])


def transition_campaign(
    conn: Connection,
    campaign_id: int,
    to_status: str,
    *,
    reason: str | None = None,
) -> str:
    if to_status not in CAMPAIGN_TRANSITIONS:
        raise OrchestratorError(
            "INVALID_TRANSITION", f"未知项目状态：{to_status}", {"to_status": to_status}
        )
    with conn.transaction():
        campaign = _lock_campaign(conn, campaign_id)
        if to_status == campaign.status:
            raise OrchestratorError(
                "INVALID_TRANSITION",
                f"项目已处于 {to_status}",
                {"from": campaign.status, "to": to_status},
            )
        if to_status not in CAMPAIGN_TRANSITIONS[campaign.status]:
            raise OrchestratorError(
                "INVALID_TRANSITION",
                f"项目状态不允许 {campaign.status} → {to_status}",
                {"from": campaign.status, "to": to_status, "reason": reason},
            )
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE research_campaign SET status = %s, updated_at = now() "
                "WHERE campaign_id = %s AND status = %s",
                (to_status, campaign_id, campaign.status),
            )
            if cur.rowcount != 1:
                raise OrchestratorError(
                    "INVALID_TRANSITION",
                    "项目状态在迁移期间被并发修改",
                    {"from": campaign.status, "to": to_status},
                )
    return to_status


def open_generation(conn: Connection, campaign_id: int) -> int:
    """开新代；同一项目同时只允许一个 open 代。"""
    with conn.transaction():
        campaign = _lock_campaign(conn, campaign_id)
        if campaign.status != "running":
            raise OrchestratorError(
                "CAMPAIGN_NOT_RUNNING",
                f"项目状态为 {campaign.status}，不能开新代",
                {"campaign_id": campaign_id, "status": campaign.status},
            )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT generation_id FROM research_generation "
                "WHERE campaign_id = %s AND status = 'open'",
                (campaign_id,),
            )
            row = cur.fetchone()
            if row is not None:
                raise OrchestratorError(
                    "GENERATION_OPEN",
                    "项目已有未收敛的代次",
                    {"campaign_id": campaign_id, "generation_id": int(row[0])},
                )
            cur.execute(
                "SELECT COALESCE(max(generation_no), 0) + 1 FROM research_generation "
                "WHERE campaign_id = %s",
                (campaign_id,),
            )
            generation_no = int(require_row(cur.fetchone())[0])
            cur.execute(
                "INSERT INTO research_generation (campaign_id, generation_no) "
                "VALUES (%s, %s) RETURNING generation_id",
                (campaign_id, generation_no),
            )
            return int(require_row(cur.fetchone())[0])


def _open_generation_locked(conn: Connection, campaign_id: int, generation_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT campaign_id, status FROM research_generation "
            "WHERE generation_id = %s FOR UPDATE",
            (generation_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise OrchestratorError(
            "GENERATION_NOT_FOUND", f"代次不存在：{generation_id}", {"generation_id": generation_id}
        )
    if int(row[0]) != campaign_id:
        raise OrchestratorError(
            "ENVELOPE_MISMATCH",
            "信封中的 campaign 与 generation 不一致",
            {"campaign_id": campaign_id, "generation_id": generation_id},
        )
    if row[1] != "open":
        raise OrchestratorError(
            "GENERATION_CLOSED",
            f"代次已关闭（{row[1]}），不能再提交动作",
            {"generation_id": generation_id, "status": str(row[1])},
        )


def _existing_action(conn: Connection, idempotency_key: str) -> Mapping[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT action_id, campaign_id, trial_id, action_type, response "
            "FROM research_action WHERE idempotency_key = %s",
            (idempotency_key,),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "action_id": int(row[0]),
        "campaign_id": int(row[1]),
        "trial_id": int(row[2]) if row[2] is not None else None,
        "action_type": str(row[3]),
        "response": dict(row[4] or {}),
    }


def _trial_by_spec(conn: Connection, campaign_id: int, spec_hash: str) -> Mapping[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT trial_id, generation_id, status FROM research_trial "
            "WHERE campaign_id = %s AND spec_hash = %s",
            (campaign_id, spec_hash),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {"trial_id": int(row[0]), "generation_id": int(row[1]), "status": str(row[2])}


def _trial_status(conn: Connection, trial_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM research_trial WHERE trial_id = %s", (trial_id,))
        row = cur.fetchone()
    return None if row is None else str(row[0])


def _insert_action(
    conn: Connection,
    *,
    campaign_id: int,
    trial_id: int | None,
    action_type: str,
    request: Mapping[str, Any] | None,
    response: Mapping[str, Any],
    validation: Mapping[str, Any] | None,
    idempotency_key: str,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_action
              (campaign_id, trial_id, action_type, request, response, validation, idempotency_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING action_id
            """,
            (
                campaign_id,
                trial_id,
                action_type,
                Jsonb(dict(request or {})),
                Jsonb(dict(response)),
                Jsonb(dict(validation or {})),
                idempotency_key,
            ),
        )
        row = cur.fetchone()
        if row is not None:
            return int(row[0])
    existing = _existing_action(conn, idempotency_key)
    if existing is None or existing["campaign_id"] != campaign_id:
        raise OrchestratorError(
            "IDEMPOTENCY_CONFLICT",
            "幂等键已被其他项目使用",
            {"idempotency_key": idempotency_key, "campaign_id": campaign_id},
        )
    return int(existing["action_id"])


def _result_from_existing(
    conn: Connection,
    campaign: CampaignRow,
    existing: Mapping[str, Any],
    *,
    status: str,
) -> SubmitResult:
    trial_id = existing["trial_id"]
    return SubmitResult(
        campaign_id=campaign.campaign_id,
        generation_id=int(existing["response"].get("generation_id") or 0),
        trial_id=trial_id,
        action_id=int(existing["action_id"]),
        status=status,
        spec_hash=str(existing["response"].get("spec_hash") or ""),
        trial_status=_trial_status(conn, trial_id) if trial_id is not None else None,
        budget_level=budget_level(campaign.usage, campaign.budget),
        usage=dict(campaign.usage),
        warnings=_warnings(budget_level(campaign.usage, campaign.budget)),
    )


def _submit(
    conn: Connection,
    *,
    campaign_id: int,
    generation_id: int,
    idempotency_key: str,
    action_type: str,
    spec_hash: str,
    create_trial: bool,
    submission: TrialSubmission | None,
    request: Mapping[str, Any] | None,
    response: Mapping[str, Any] | None,
    validation: Mapping[str, Any] | None,
    reserve: Mapping[str, float] | None,
    enabled: bool,
) -> SubmitResult:
    rejection: OrchestratorError | None = None
    result: SubmitResult | None = None
    with conn.transaction():
        campaign = _lock_campaign(conn, campaign_id)
        existing = _existing_action(conn, idempotency_key)
        if existing is not None:
            if existing["campaign_id"] != campaign_id:
                raise OrchestratorError(
                    "IDEMPOTENCY_CONFLICT",
                    "幂等键已被其他项目使用",
                    {"idempotency_key": idempotency_key},
                )
            result = _result_from_existing(conn, campaign, existing, status="idempotent")
        else:
            duplicate = _trial_by_spec(conn, campaign_id, spec_hash) if create_trial else None
            if duplicate is not None:
                action_id = _insert_action(
                    conn,
                    campaign_id=campaign_id,
                    trial_id=duplicate["trial_id"],
                    action_type=action_type,
                    request=request,
                    response={
                        **(response or {}),
                        "status": "duplicate",
                        "trial_id": duplicate["trial_id"],
                        "generation_id": duplicate["generation_id"],
                        "spec_hash": spec_hash,
                    },
                    validation={**(validation or {}), "dedupe": "spec_hash"},
                    idempotency_key=idempotency_key,
                )
                level = budget_level(campaign.usage, campaign.budget)
                result = SubmitResult(
                    campaign_id=campaign_id,
                    generation_id=duplicate["generation_id"],
                    trial_id=int(duplicate["trial_id"]),
                    action_id=action_id,
                    status="duplicate",
                    spec_hash=spec_hash,
                    trial_status=duplicate["status"],
                    budget_level=level,
                    usage=dict(campaign.usage),
                    warnings=_warnings(level),
                )
            else:
                if not enabled:
                    rejection = OrchestratorError(
                        "RESEARCH_DISABLED",
                        "研究总开关已关闭，拒绝动作",
                        {"campaign_id": campaign_id, "action_type": action_type},
                    )
                elif campaign.status != "running":
                    rejection = OrchestratorError(
                        "CAMPAIGN_NOT_RUNNING",
                        f"项目状态为 {campaign.status}，不接受新动作",
                        {"campaign_id": campaign_id, "status": campaign.status},
                    )
                if rejection is None:
                    _open_generation_locked(conn, campaign_id, generation_id)
                    level = budget_level(campaign.usage, campaign.budget)
                    rejection = _gate(action_type, level)
                    if rejection is not None and level is BudgetLevel.EXHAUSTED:
                        _mark_budget_exceeded(conn, campaign_id)
                if rejection is None:
                    if create_trial:
                        assert submission is not None
                        reserved = {"trials": 1.0, **dict(reserve or {})}
                        usage = _apply_reserve(campaign, reserved)
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                INSERT INTO research_trial
                                  (campaign_id, generation_id, parent_trial_id, snapshot_id,
                                   hypothesis_id, action_type, spec_hash, resolved_config,
                                   resolved_config_hash, config_schema_version, defaulted_fields)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                RETURNING trial_id
                                """,
                                (
                                    campaign_id,
                                    generation_id,
                                    submission.parent_trial_id,
                                    submission.snapshot_id,
                                    submission.hypothesis_id,
                                    action_type,
                                    spec_hash,
                                    Jsonb(dict(submission.resolved_config)),
                                    submission.resolved_config_hash,
                                    submission.config_schema_version,
                                    list(submission.defaulted_fields),
                                ),
                            )
                            trial_id = int(require_row(cur.fetchone())[0])
                    else:
                        trial_id = None
                        usage = campaign.usage
                    action_id = _insert_action(
                        conn,
                        campaign_id=campaign_id,
                        trial_id=trial_id,
                        action_type=action_type,
                        request=request,
                        response={
                            **(response or {}),
                            "status": "created",
                            "trial_id": trial_id,
                            "generation_id": generation_id,
                            "spec_hash": spec_hash,
                        },
                        validation=validation,
                        idempotency_key=idempotency_key,
                    )
                    if create_trial:
                        _write_usage(conn, campaign_id, usage)
                    level = budget_level(usage, campaign.budget)
                    result = SubmitResult(
                        campaign_id=campaign_id,
                        generation_id=generation_id,
                        trial_id=trial_id,
                        action_id=action_id,
                        status="created",
                        spec_hash=spec_hash,
                        trial_status="received" if create_trial else None,
                        budget_level=level,
                        usage=dict(usage),
                        warnings=_warnings(level),
                    )
    if rejection is not None:
        raise rejection
    assert result is not None
    return result


def submit_trial(
    conn: Connection,
    submission: TrialSubmission,
    *,
    enabled: bool = True,
) -> SubmitResult:
    """提交可执行动作：幂等键 + `spec_hash` 去重，预算与建 trial 同事务。"""
    if submission.action_type not in TRIAL_ACTIONS:
        raise OrchestratorError(
            "INVALID_VALUE",
            f"{submission.action_type} 不是可执行动作",
            {"action_type": submission.action_type},
        )
    if not submission.idempotency_key:
        raise OrchestratorError("INVALID_VALUE", "idempotency_key 不能为空")
    if not submission.spec_hash:
        raise OrchestratorError("INVALID_VALUE", "spec_hash 不能为空")
    return _submit(
        conn,
        campaign_id=submission.campaign_id,
        generation_id=submission.generation_id,
        idempotency_key=submission.idempotency_key,
        action_type=submission.action_type,
        spec_hash=submission.spec_hash,
        create_trial=True,
        submission=submission,
        request=submission.request,
        response=submission.response,
        validation=submission.validation,
        reserve=submission.reserve,
        enabled=enabled,
    )


def submit_control(
    conn: Connection,
    *,
    campaign_id: int,
    generation_id: int,
    idempotency_key: str,
    action_type: str,
    request: Mapping[str, Any] | None = None,
    response: Mapping[str, Any] | None = None,
    validation: Mapping[str, Any] | None = None,
    enabled: bool = True,
) -> SubmitResult:
    """诊断/停止类动作：只记 action，不建 trial、不扣预算。"""
    if action_type not in CONTROL_ACTIONS:
        raise OrchestratorError(
            "INVALID_VALUE", f"{action_type} 不是控制类动作", {"action_type": action_type}
        )
    return _submit(
        conn,
        campaign_id=campaign_id,
        generation_id=generation_id,
        idempotency_key=idempotency_key,
        action_type=action_type,
        spec_hash="",
        create_trial=False,
        submission=None,
        request=request,
        response=response,
        validation=validation,
        reserve=None,
        enabled=enabled,
    )


def transition_trial(
    conn: Connection,
    trial_id: int,
    to_status: str,
    *,
    error_code: str | None = None,
    error_detail: str | None = None,
) -> str:
    if to_status not in TRIAL_TRANSITIONS:
        raise OrchestratorError(
            "INVALID_TRANSITION", f"未知试验状态：{to_status}", {"to_status": to_status}
        )
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM research_trial WHERE trial_id = %s", (trial_id,))
        row = cur.fetchone()
        if row is None:
            raise OrchestratorError(
                "TRIAL_NOT_FOUND", f"试验不存在：{trial_id}", {"trial_id": trial_id}
            )
        current = str(row[0])
        if to_status not in TRIAL_TRANSITIONS.get(current, frozenset()):
            raise OrchestratorError(
                "INVALID_TRANSITION",
                f"试验状态不允许 {current} → {to_status}",
                {"trial_id": trial_id, "from": current, "to": to_status},
            )
        finished = to_status in TRIAL_FINAL_STATUSES
        cur.execute(
            """
            UPDATE research_trial
            SET status = %s,
                error_code = COALESCE(%s, error_code),
                error_detail = COALESCE(%s, error_detail),
                finished_at = CASE WHEN %s THEN COALESCE(finished_at, now()) ELSE finished_at END
            WHERE trial_id = %s AND status = %s
            """,
            (to_status, error_code, error_detail, finished, trial_id, current),
        )
        if cur.rowcount != 1:
            raise OrchestratorError(
                "INVALID_TRANSITION",
                "试验状态在迁移期间被并发修改",
                {"trial_id": trial_id, "from": current, "to": to_status},
            )
    return to_status


def rank_candidates(
    metrics_by_trial: Mapping[int, Mapping[str, Any]],
    *,
    n_trial: int,
    n_eff: float | None = None,
) -> tuple[CandidateRank, ...]:
    """代末统一计数重排：所有候选按最终 `N_trial`/`N_eff` 计算 DSR 后排序。

    早跑候选不再因当时 `N` 小而占便宜；样本不足或统计不可用的候选排在最后，
    不伪装成通过。
    """
    if n_trial < 1:
        raise OrchestratorError("INVALID_VALUE", "n_trial 必须 >= 1", {"n_trial": n_trial})
    effective = n_trial
    if n_eff is not None:
        if not math.isfinite(n_eff) or n_eff <= 0:
            raise OrchestratorError("INVALID_VALUE", "n_eff 必须为正数", {"n_eff": n_eff})
        effective = max(1, min(n_trial, int(round(n_eff))))
    sharpes: list[float] = []
    parsed: dict[int, tuple[float, int, float, float]] = {}
    for trial_id, metrics in metrics_by_trial.items():
        try:
            sharpe = float(metrics["sharpe"])
            n = int(metrics["n"])
            skewness = float(metrics.get("skewness", 0.0))
            kurtosis = float(metrics.get("kurtosis", 3.0))
        except (KeyError, TypeError, ValueError) as exc:
            raise OrchestratorError(
                "INVALID_VALUE",
                f"trial {trial_id} 指标不完整：{exc}",
                {"trial_id": trial_id},
            ) from exc
        if n <= 0 or not math.isfinite(sharpe):
            raise OrchestratorError(
                "INVALID_VALUE", f"trial {trial_id} 指标非法", {"trial_id": trial_id}
            )
        parsed[int(trial_id)] = (sharpe, n, skewness, kurtosis)
        sharpes.append(sharpe)
    sharpe_std = statistics.stdev(sharpes) if len(sharpes) >= 2 else 1.0 / math.sqrt(252)
    sr_star = expected_max_sharpe(effective, max(sharpe_std, 1e-12))
    scored: list[tuple[bool, float, int]] = []
    dsr_by_trial: dict[int, float | None] = {}
    for trial_id, (sharpe, n, skewness, kurtosis) in parsed.items():
        stat = psr_from_moments(sharpe, n, skewness, kurtosis, sr_star)
        if stat.status == "ok" and stat.value is not None:
            dsr_by_trial[trial_id] = float(stat.value)
            scored.append((False, -float(stat.value), trial_id))
        else:
            dsr_by_trial[trial_id] = None
            scored.append((True, 0.0, trial_id))
    scored.sort()
    return tuple(
        CandidateRank(
            trial_id=trial_id,
            rank=index + 1,
            dsr=dsr_by_trial[trial_id],
            indeterminate=indeterminate,
        )
        for index, (indeterminate, _score, trial_id) in enumerate(scored)
    )


def close_generation(
    conn: Connection,
    campaign_id: int,
    generation_id: int,
    *,
    status: str = "converged",
    n_eff: float | None = None,
    pbo: float | None = None,
    matrix_artifact_id: int | None = None,
    frozen_params: Mapping[str, Any] | None = None,
    metrics_by_trial: Mapping[int, Mapping[str, Any]] | None = None,
) -> GenerationClose:
    """代级收敛：冻结参数、写最终 `N_trial/N_eff`、PBO 输入与统一重排。"""
    if status not in GENERATION_FINAL_STATUSES:
        raise OrchestratorError(
            "INVALID_VALUE", f"代次终态只能是 {GENERATION_FINAL_STATUSES}", {"status": status}
        )
    with conn.transaction():
        _lock_campaign(conn, campaign_id)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT campaign_id, status FROM research_generation "
                "WHERE generation_id = %s FOR UPDATE",
                (generation_id,),
            )
            row = cur.fetchone()
        if row is None:
            raise OrchestratorError(
                "GENERATION_NOT_FOUND",
                f"代次不存在：{generation_id}",
                {"generation_id": generation_id},
            )
        if int(row[0]) != campaign_id:
            raise OrchestratorError(
                "ENVELOPE_MISMATCH",
                "信封中的 campaign 与 generation 不一致",
                {"campaign_id": campaign_id, "generation_id": generation_id},
            )
        if row[1] != "open":
            raise OrchestratorError(
                "INVALID_TRANSITION",
                f"代次已关闭（{row[1]}）",
                {"generation_id": generation_id, "from": str(row[1]), "to": status},
            )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM research_trial WHERE campaign_id = %s AND generation_id = %s",
                (campaign_id, generation_id),
            )
            n_trial = int(require_row(cur.fetchone())[0])
        final_eff = float(n_eff) if n_eff is not None else float(n_trial)
        ranking: tuple[CandidateRank, ...] = ()
        if metrics_by_trial is not None:
            ranking = rank_candidates(metrics_by_trial, n_trial=n_trial, n_eff=final_eff)
        frozen = dict(frozen_params or {})
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE research_generation
                SET status = %s, n_trial = %s, n_eff = %s, pbo = %s,
                    matrix_artifact_id = %s, frozen_params = %s, closed_at = now()
                WHERE generation_id = %s AND status = 'open'
                """,
                (
                    status,
                    n_trial,
                    final_eff,
                    pbo,
                    matrix_artifact_id,
                    Jsonb(frozen),
                    generation_id,
                ),
            )
            if cur.rowcount != 1:
                raise OrchestratorError(
                    "INVALID_TRANSITION",
                    "代次状态在关闭期间被并发修改",
                    {"generation_id": generation_id},
                )
            if status == "converged":
                cur.execute(
                    "UPDATE research_campaign SET status = 'converged', updated_at = now() "
                    "WHERE campaign_id = %s AND status = 'running'",
                    (campaign_id,),
                )
            elif status == "budget_exceeded":
                cur.execute(
                    "UPDATE research_campaign SET status = 'budget_exceeded', updated_at = now() "
                    "WHERE campaign_id = %s AND status IN ('running', 'paused')",
                    (campaign_id,),
                )
    return GenerationClose(
        campaign_id=campaign_id,
        generation_id=generation_id,
        status=status,
        n_trial=n_trial,
        n_eff=final_eff,
        pbo=pbo,
        frozen_params=frozen,
        ranking=ranking,
    )


def diagnostics(
    conn: Connection,
    campaign_id: int,
    *,
    generation_id: int | None = None,
) -> dict[str, Any]:
    """诊断汇总：门禁/状态、失败原因聚类、默认值字段与数据不可用原因。"""
    query = (
        "SELECT trial_id, generation_id, status, error_code, error_detail, defaulted_fields "
        "FROM research_trial WHERE campaign_id = %s"
    )
    params: list[Any] = [campaign_id]
    if generation_id is not None:
        query += " AND generation_id = %s"
        params.append(generation_id)
    with conn.cursor() as cur:
        cur.execute(query + " ORDER BY trial_id", params)
        rows = cur.fetchall()
    by_status: Counter[str] = Counter()
    failures: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "trial_ids": [], "samples": []}
    )
    defaulted: Counter[str] = Counter()
    unavailable: list[int] = []
    for trial_id, _generation, status, error_code, error_detail, defaulted_fields in rows:
        by_status[str(status)] += 1
        for name in defaulted_fields or []:
            defaulted[str(name)] += 1
        if error_code:
            cluster = failures[str(error_code)]
            cluster["count"] += 1
            cluster["trial_ids"].append(int(trial_id))
            if error_detail and len(cluster["samples"]) < 3:
                cluster["samples"].append(str(error_detail)[:200])
            if str(error_code) in DATA_UNAVAILABLE_CODES:
                unavailable.append(int(trial_id))
    return {
        "campaign_id": campaign_id,
        "generation_id": generation_id,
        "n_trial": len(rows),
        "by_status": dict(sorted(by_status.items())),
        "failures": [
            {"error_code": code, **payload}
            for code, payload in sorted(
                failures.items(), key=lambda item: (-item[1]["count"], item[0])
            )
        ],
        "defaulted_fields": dict(sorted(defaulted.items())),
        "data_unavailable": {"count": len(unavailable), "trial_ids": unavailable},
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
