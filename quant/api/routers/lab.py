"""`/api/lab`：AI 研究核心端点（票 111）。

项目、动作、候选、诊断、报告、用量与因子回填。发布/锁箱与级联在票 112/116。
权限沿用 owner 模型：研究员只能看到自己的项目与基线，super 可跨；总开关关闭时全部 503。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, LiteralString

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from psycopg.connection import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, ValidationError

from quant.api.auth import owner_scope
from quant.core.config import get_settings
from quant.core.db import get_conn, require_row
from quant.factor.values import (
    FactorValueError,
    coverage,
    get_backfill_job,
    start_backfill,
)
from quant.research_ai import rollout
from quant.research_ai.actions import ActionName, validate_payload
from quant.research_ai.agent import provider, validate_protocol
from quant.research_ai.autotune import Search, exp3, objective_score, suggest
from quant.research_ai.compiler import CompiledAction, compile_action
from quant.research_ai.errors import ActionError
from quant.research_ai.evidence import next_day, rows
from quant.research_ai.orchestrator import (
    CONTROL_ACTIONS,
    TRIAL_TRANSITIONS,
    OrchestratorError,
    SubmitResult,
    TrialSubmission,
    budget_level,
    budget_ratios,
    close_generation,
    create_campaign,
    diagnostics,
    open_generation,
    rank_candidates,
    submit_control,
    submit_trial,
    transition_campaign,
)
from quant.research_ai.parsing import spec_hash
from quant.research_ai.publish import (
    PublishError,
    preview_publish,
)
from quant.research_ai.publish import (
    publish as publish_strategy,
)
from quant.research_ai.publish import (
    rollback as rollback_strategy,
)
from quant.research_ai.resolver import ResolverError
from quant.research_ai.shadow import compare_paper
from quant.research_ai.snapshot import SnapshotError, create_snapshot
from quant.research_ai.worker import enqueue_research_trials
from quant.strategy.config import StrategyConfig, StrategyConfigError, known_factor_names
from quant.strategy.origin import strategy_origin_payload
from quant.strategy.store import get_strategy, get_strategy_by_name
from quant.tasks.service import TaskService

router = APIRouter(
    prefix="/api/lab",
    tags=["lab"],
    dependencies=[Depends(lambda: require_research_enabled())],
)


def require_research_enabled() -> None:
    if not get_settings().research_ai_enabled:
        raise HTTPException(
            status_code=503,
            detail={"code": "RESEARCH_DISABLED", "message": "AI 研究总开关未开启"},
        )


def lab_conn() -> Iterator[Connection]:
    """可覆盖的依赖：测试注入独立 schema 的连接。"""
    with get_conn() as conn:
        yield conn


def _user(request: Request) -> dict[str, Any]:
    return getattr(request.state, "user", None) or {}


def _owner(user: dict[str, Any]) -> int | None:
    return owner_scope(user) if user else None


def _actor(user: dict[str, Any]) -> str:
    return str(user.get("username") or "system")


_STATUS_BY_CODE = {
    "ROLLOUT_DISABLED": 403,
    "ROLLOUT_FORBIDDEN": 403,
    "ROLLOUT_NOT_FOUND": 404,
    "ROLLOUT_ITEM_STALE": 409,
    "ROLLOUT_STATUS": 409,
    "BASELINE_NOT_FOUND": 404,
    "CAMPAIGN_NOT_FOUND": 404,
    "TRIAL_NOT_FOUND": 404,
    "SNAPSHOT_NOT_FOUND": 404,
    "BACKFILL_NOT_FOUND": 404,
    "ARTIFACT_NOT_FOUND": 404,
    "BASELINE_FORBIDDEN": 403,
    "BASELINE_CHANGED": 409,
    "BASELINE_AMBIGUOUS": 409,
    "BASELINE_STALE": 409,
    "FACTOR_STATE_CHANGED": 409,
    "CAMPAIGN_NOT_RUNNING": 409,
    "BACKFILL_RUNNING": 409,
    "APPROVAL_NOT_FOUND": 404,
    "APPROVAL_MISMATCH": 409,
    "APPROVAL_REQUIRED": 409,
    "PUBLISH_BLOCKED": 409,
    "PUBLISH_RACE": 409,
    "ROLLBACK_TARGET_NOT_FOUND": 404,
    "ROLLBACK_NOOP": 409,
    "TRIAL_NOT_SCORED": 409,
    "ENVELOPE_MISMATCH": 409,
    "ARTIFACT_MISSING": 409,
    "CONFIG_INVALID": 422,
    "CONFIG_HASH_MISMATCH": 422,
    "INVALID_MODE": 422,
    "INVALID_STATUS": 422,
    "STRATEGY_NOT_FOUND": 404,
    "LOCKBOX_CONFIRM_REQUIRED": 409,
    "LOCKBOX_REASON_TOO_SHORT": 422,
    "INSERT_FAILED": 500,
    "FACTOR_VALUES_DRIFT": 409,
    "GENERATION_OPEN": 409,
    "GENERATION_CLOSED": 409,
    "INVALID_TRANSITION": 409,
    "IDEMPOTENCY_CONFLICT": 409,
    "BUDGET_EXCEEDED": 402,
    "BUDGET_BRANCH_PAUSED": 402,
    "BUDGET_EXPERIMENTS_STOPPED": 402,
    "RESEARCH_DISABLED": 503,
}


def _http_status(code: str) -> int:
    return _STATUS_BY_CODE.get(code, 422)


def _error(code: str, message: str, detail: Any = None) -> HTTPException:
    return HTTPException(
        status_code=_http_status(code),
        detail={"code": code, "message": message, "detail": detail or {}},
    )


def _from_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, ActionError):
        return _error(exc.code.value, str(exc.detail), exc.to_dict())
    code = str(getattr(exc, "code", None) or "INVALID_VALUE")
    message = str(getattr(exc, "message", None) or exc)
    return _error(code, message, getattr(exc, "detail", None))


def _exec(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except (
        OrchestratorError,
        ActionError,
        ResolverError,
        SnapshotError,
        FactorValueError,
        StrategyConfigError,
        PublishError,
    ) as exc:
        raise _from_exc(exc) from exc


# ---------------------------------------------------------------- models


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1)
    protocol: dict[str, Any]
    budget: dict[str, float] | None = None
    base_strategy: str | None = Field(default=None, max_length=80)
    base_version: int | None = Field(default=None, gt=0)
    base_strategy_id: int | None = Field(default=None, gt=0)
    model: str | None = Field(default=None, max_length=64)
    prompt_hash: str | None = Field(default=None, max_length=64)


class ActionRequest(BaseModel):
    schema_version: Literal["research-action-v1"] = "research-action-v1"
    action: ActionName
    payload: dict[str, Any]
    reason: str | None = Field(default=None, max_length=2000)
    generation_id: int | None = Field(default=None, gt=0)
    snapshot_id: int | None = Field(default=None, gt=0)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=160)


class BackfillCreate(BaseModel):
    version: int = Field(gt=0)
    date_from: date
    date_to: date


class PublishPreviewRequest(BaseModel):
    snapshot_id: int = Field(gt=0)
    trial_id: int | None = Field(default=None, gt=0)
    mode: Literal["normal", "rebase"] = "normal"


class ApprovalCreate(BaseModel):
    snapshot_id: int = Field(gt=0)
    trial_id: int | None = Field(default=None, gt=0)
    approval_by: str | None = Field(default=None, max_length=64)
    approval_note: str = Field(min_length=1, max_length=4000)
    confirm: bool = False


class PublishRequest(BaseModel):
    snapshot_id: int = Field(gt=0)
    trial_id: int | None = Field(default=None, gt=0)
    approval_id: int = Field(gt=0)
    mode: Literal["normal", "rebase"] = "normal"


class RollbackRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    to_version: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=4000)
    approval_by: str | None = Field(default=None, max_length=64)
    confirm: bool = False


class LockboxRequest(BaseModel):
    snapshot_id: int | None = Field(default=None, gt=0)
    trial_id: int | None = Field(default=None, gt=0)
    reason: str = Field(min_length=1, max_length=4000)
    metric_names: list[str] = Field(default_factory=list, max_length=50)
    confirm: bool = False


# ------------------------------------------------------------- campaigns


_CAMPAIGN_COLUMNS = """
  c.campaign_id, c.name, c.goal, c.base_strategy_id, c.base_version, c.base_config_hash,
  c.status, c.budget, c.usage, c.protocol, c.protocol_hash, c.model, c.prompt_hash,
  c.created_by, c.owner_id, c.created_at, c.updated_at, s.name AS base_strategy_name
"""


def _load_campaign(conn: Connection, campaign_id: int, user: dict[str, Any]) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_CAMPAIGN_COLUMNS} FROM research_campaign c "
            "LEFT JOIN strategy_config s ON s.strategy_id = c.base_strategy_id "
            "WHERE c.campaign_id = %s",
            (campaign_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise _error(
            "CAMPAIGN_NOT_FOUND", f"研究项目不存在：{campaign_id}", {"campaign_id": campaign_id}
        )
    owner = _owner(user)
    if owner is not None and row["owner_id"] != owner:
        legacy_own = row["owner_id"] is None and row["created_by"] == _actor(user)
        if not legacy_own:
            raise _error(
                "BASELINE_FORBIDDEN",
                "该项目属于其他研究员",
                {"campaign_id": campaign_id},
            )
    return dict(row)


def _campaign_progress(conn: Connection, campaign_id: int) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT status, count(*) AS n FROM research_trial WHERE campaign_id = %s "
            "GROUP BY status ORDER BY status",
            (campaign_id,),
        )
        counts = {str(row["status"]): int(row["n"]) for row in cur.fetchall()}
        cur.execute(
            "SELECT generation_id, generation_no, status, n_trial, n_eff, pbo, "
            "created_at, closed_at FROM research_generation WHERE campaign_id = %s "
            "ORDER BY generation_no DESC LIMIT 1",
            (campaign_id,),
        )
        generation = cur.fetchone()
    return {
        "trials_total": sum(counts.values()),
        "trials_by_status": counts,
        "current_generation": _generation_payload(generation) if generation else None,
    }


def _campaign_payload(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    payload = {
        key: value for key, value in row.items() if key not in {"protocol", "budget", "usage"}
    }
    payload["budget"] = dict(row.get("budget") or {})
    payload["usage"] = dict(row.get("usage") or {})
    payload["protocol"] = dict(row.get("protocol") or {})
    payload.update(_campaign_progress(conn, int(row["campaign_id"])))
    return payload


def _resolve_baseline(
    conn: Connection, payload: CampaignCreate, owner: int | None
) -> tuple[int, int, str]:
    stored = None
    if payload.base_strategy_id is not None:
        stored = get_strategy(conn, payload.base_strategy_id)
    elif payload.base_strategy:
        stored = get_strategy_by_name(conn, payload.base_strategy, payload.base_version)
    if stored is None:
        raise _error(
            "BASELINE_NOT_FOUND",
            "基线策略不存在",
            {
                "base_strategy": payload.base_strategy,
                "base_version": payload.base_version,
                "base_strategy_id": payload.base_strategy_id,
            },
        )
    if owner is not None and stored.owner_id != owner:
        raise _error(
            "BASELINE_FORBIDDEN",
            "不能以其他 owner 的策略作为基线",
            {"strategy_id": stored.strategy_id, "owner_id": stored.owner_id},
        )
    config_hash = str(stored.lineage.get("config_hash") or stored.config.config_hash)
    return stored.strategy_id, stored.version, config_hash


@router.post("/campaigns", status_code=201)
def create_lab_campaign(
    payload: CampaignCreate,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    if payload.base_strategy is None and payload.base_strategy_id is None:
        raise _error("REQUIRED_FIELD_MISSING", "必须指定基线策略", {"field": "base_strategy"})
    user = _user(request)
    owner = _owner(user)
    strategy_id, version, config_hash = _resolve_baseline(conn, payload, owner)
    if payload.protocol.get("agent") is True:
        try:
            validate_protocol(payload.protocol)
        except ValueError as exc:
            raise _error("INVALID_VALUE", str(exc)) from exc
    campaign_id = _exec(
        create_campaign,
        conn,
        name=payload.name,
        goal=payload.goal,
        protocol=payload.protocol,
        created_by=_actor(user),
        budget=payload.budget,
        base_strategy_id=strategy_id,
        base_version=version,
        base_config_hash=config_hash,
        model=payload.model,
        prompt_hash=payload.prompt_hash,
        owner_id=owner,
    )
    return _campaign_payload(conn, _load_campaign(conn, int(campaign_id), user))


@router.get("/campaigns")
def list_lab_campaigns(
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    user = _user(request)
    owner = _owner(user)
    where = []
    params: list[Any] = []
    if owner is not None:
        where.append("(c.owner_id = %s OR (c.owner_id IS NULL AND c.created_by = %s))")
        params.extend([owner, _actor(user)])
    if status is not None:
        where.append("c.status = %s")
        params.append(status)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT count(*) AS n FROM research_campaign c {clause}",
            tuple(params),
        )
        total = int(require_row(cur.fetchone())["n"])
        cur.execute(
            f"""
            SELECT {_CAMPAIGN_COLUMNS},
                   count(t.trial_id) AS trial_count,
                   count(t.trial_id) FILTER (WHERE t.status = 'scored') AS scored_count,
                   (SELECT g.generation_no FROM research_generation g
                    WHERE g.campaign_id = c.campaign_id
                    ORDER BY g.generation_no DESC LIMIT 1) AS current_generation_no
            FROM research_campaign c
            LEFT JOIN strategy_config s ON s.strategy_id = c.base_strategy_id
            LEFT JOIN research_trial t ON t.campaign_id = c.campaign_id
            {clause}
            GROUP BY c.campaign_id, s.name
            ORDER BY c.created_at DESC, c.campaign_id DESC
            LIMIT %s OFFSET %s
            """,
            (*params, limit, offset),
        )
        items = [dict(row) for row in cur.fetchall()]
    for item in items:
        item["trial_count"] = int(item.get("trial_count") or 0)
        item["scored_count"] = int(item.get("scored_count") or 0)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/campaigns/{campaign_id}")
def get_lab_campaign(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    return _campaign_payload(conn, _load_campaign(conn, campaign_id, _user(request)))


@router.get("/campaigns/{campaign_id}/iterations")
def iterations(
    campaign_id: int, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict[str, Any]:
    campaign = _load_campaign(conn, campaign_id, _user(request))
    turns = rows(
        conn,
        """SELECT u.round_no,u.model,u.tokens_in,u.tokens_out,u.tokens_cached,
        u.cost_cny,u.price_version,u.latency_ms,
        a.trial_id,a.action_type,a.request->'payload' AS proposal,
        a.request->>'reason' AS reason,t.status,t.task_id,t.error_code,
        m.metrics->'comparison' AS comparison,m.metrics->'promotion' AS promotion,
        m.metrics->'attribution' AS attribution,m.metrics->'factor_review' AS factor_review
        FROM model_usage u LEFT JOIN research_action a
        ON a.idempotency_key=concat('model:',u.campaign_id,':',u.round_no)
        AND a.campaign_id=u.campaign_id
        LEFT JOIN research_trial t ON t.trial_id=a.trial_id
        LEFT JOIN research_metric m ON m.trial_id=t.trial_id AND m.window_name='research'
        WHERE u.campaign_id=%s ORDER BY u.round_no DESC LIMIT 50""",
        (campaign_id,),
    )
    notes = rows(
        conn,
        "SELECT claim,evidence,created_at FROM research_memory WHERE campaign_id=%s "
        "AND status='active' ORDER BY memory_id DESC LIMIT 50",
        (campaign_id,),
    )
    sid = campaign["base_strategy_id"]
    published = rows(
        conn,
        """SELECT strategy_id FROM strategy_config WHERE ai_campaign_id=%s
           AND status='active' ORDER BY version DESC LIMIT 1""",
        (campaign_id,),
    )
    if published:
        sid = published[0]["strategy_id"]
    return {
        "campaign_status": campaign["status"],
        "turns": turns,
        "notes": notes,
        "strategy_id": sid,
        "next_day": next_day(conn, sid, date.today()),
    }


def _transition(campaign_id: int, to_status: str, conn: Connection) -> None:
    _exec(transition_campaign, conn, campaign_id, to_status)


def _open_generation_if_needed(conn: Connection, campaign_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT generation_id FROM research_generation "
            "WHERE campaign_id = %s AND status = 'open'",
            (campaign_id,),
        )
        row = cur.fetchone()
    if row is not None:
        return int(row[0])
    return int(_exec(open_generation, conn, campaign_id))


@router.post("/campaigns/{campaign_id}/start")
def start_lab_campaign(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    campaign = _load_campaign(conn, campaign_id, user)
    if campaign["protocol"].get("agent") is True:
        try:
            validate_protocol(campaign["protocol"])
            client = provider()
        except ValueError as exc:
            raise _error("INVALID_VALUE", str(exc)) from exc
        snapshot = _snapshot_for_action(conn, campaign, None, user)
        if snapshot["config"].get("exit_rules") is None:
            raise _error("REQUIRED_FIELD_MISSING", "基线策略需先配置退出规则 exit_rules")
        if (
            snapshot["strategy_id"] != campaign["base_strategy_id"]
            or snapshot["config_hash"] != campaign["base_config_hash"]
        ):
            raise _error("BASELINE_CHANGED", "项目基线版本已变化，请重新建项目")
        conn.execute(
            "UPDATE research_campaign SET model=%s WHERE campaign_id=%s",
            (client.model, campaign_id),
        )
    if campaign["status"] != "running":
        _transition(campaign_id, "running", conn)
    _open_generation_if_needed(conn, campaign_id)
    return _campaign_payload(conn, _load_campaign(conn, campaign_id, user))


@router.post("/campaigns/{campaign_id}/pause")
def pause_lab_campaign(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    campaign = _load_campaign(conn, campaign_id, user)
    if campaign["status"] != "paused":
        if campaign["status"] not in {"running", "budget_exceeded"}:
            raise _error(
                "INVALID_TRANSITION",
                f"项目状态 {campaign['status']} 不能暂停",
                {"status": campaign["status"]},
            )
        _transition(campaign_id, "paused", conn)
    return _campaign_payload(conn, _load_campaign(conn, campaign_id, user))


@router.post("/campaigns/{campaign_id}/stop")
def stop_lab_campaign(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    campaign = _load_campaign(conn, campaign_id, user)
    status = str(campaign["status"])
    with conn.cursor() as cur:
        cur.execute(
            "SELECT generation_id FROM research_generation "
            "WHERE campaign_id = %s AND status = 'open'",
            (campaign_id,),
        )
        open_row = cur.fetchone()
    if open_row is not None:
        _exec(close_generation, conn, campaign_id, int(open_row[0]), status="stopped")
    if status == "running":
        _transition(campaign_id, "awaiting_review", conn)
    elif status in {"paused", "budget_exceeded"}:
        _transition(campaign_id, "running", conn)
        _transition(campaign_id, "awaiting_review", conn)
    elif status == "converged":
        _transition(campaign_id, "awaiting_review", conn)
    elif status == "awaiting_review":
        pass
    else:
        raise _error(
            "INVALID_TRANSITION",
            f"项目状态 {status} 不能结束",
            {"status": status},
        )
    return _campaign_payload(conn, _load_campaign(conn, campaign_id, user))


# --------------------------------------------------------------- actions


def _snapshot_for_action(
    conn: Connection,
    campaign: dict[str, Any],
    snapshot_id: int | None,
    user: dict[str, Any],
) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        if snapshot_id is not None:
            cur.execute(
                "SELECT snapshot_id, campaign_id, strategy_id, strategy_version, "
                "config_hash, config, factor_versions, data_snapshot_date, protocol "
                "FROM research_snapshot WHERE snapshot_id = %s",
                (snapshot_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise _error(
                    "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}", {"snapshot_id": snapshot_id}
                )
            if int(row["campaign_id"]) != int(campaign["campaign_id"]):
                raise _error(
                    "ENVELOPE_MISMATCH",
                    "快照不属于该项目",
                    {"snapshot_id": snapshot_id, "campaign_id": campaign["campaign_id"]},
                )
            return dict(row)
        cur.execute(
            "SELECT snapshot_id, campaign_id, strategy_id, strategy_version, "
            "config_hash, config, factor_versions, data_snapshot_date, protocol "
            "FROM research_snapshot WHERE campaign_id = %s "
            "ORDER BY created_at DESC, snapshot_id DESC LIMIT 1",
            (campaign["campaign_id"],),
        )
        row = cur.fetchone()
    if row is not None:
        return dict(row)
    if not campaign.get("base_strategy_name"):
        raise _error("BASELINE_NOT_FOUND", "项目没有基线策略，无法创建快照")
    base_owner = campaign.get("owner_id")
    if base_owner is None:
        base_owner = _owner(user)
    ref = _exec(
        create_snapshot,
        conn,
        campaign_id=int(campaign["campaign_id"]),
        strategy_name=str(campaign["base_strategy_name"]),
        owner_id=base_owner,
        protocol=dict(campaign["protocol"]),
        created_by=_actor(user),
    )
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT snapshot_id, campaign_id, strategy_id, strategy_version, "
            "config_hash, config, factor_versions, data_snapshot_date, protocol "
            "FROM research_snapshot WHERE snapshot_id = %s",
            (ref.snapshot_id,),
        )
        return dict(require_row(cur.fetchone()))


def _open_generation_id(conn: Connection, campaign_id: int) -> int | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT generation_id FROM research_generation "
            "WHERE campaign_id = %s AND status = 'open' ORDER BY generation_no DESC LIMIT 1",
            (campaign_id,),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def _submit_result_payload(
    result: SubmitResult, compiled: CompiledAction | None = None
) -> dict[str, Any]:
    payload = {
        "status": result.status,
        "campaign_id": result.campaign_id,
        "generation_id": result.generation_id,
        "trial_id": result.trial_id,
        "action_id": result.action_id,
        "trial_status": result.trial_status,
        "spec_hash": result.spec_hash,
        "budget_level": result.budget_level.value,
        "usage": dict(result.usage),
        "warnings": list(result.warnings),
    }
    if compiled is not None:
        payload["compiled"] = {
            "status": compiled.status,
            "config_hash": compiled.config_hash,
            "resolved_config_hash": compiled.resolved_config_hash,
            "defaulted_fields": list(compiled.defaulted_fields),
            "diff": {path: dict(value) for path, value in compiled.diff.items()},
            "warnings": [dict(item) for item in compiled.warnings],
        }
    return payload


@router.post("/campaigns/{campaign_id}/actions")
def submit_lab_action(
    campaign_id: int,
    body: ActionRequest,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    campaign = _load_campaign(conn, campaign_id, user)
    if campaign["status"] != "running":
        raise _error(
            "CAMPAIGN_NOT_RUNNING",
            f"项目状态为 {campaign['status']}，不能提交动作",
            {"status": campaign["status"]},
        )
    generation_id = body.generation_id or _open_generation_id(conn, campaign_id)
    if generation_id is None:
        raise _error("CAMPAIGN_NOT_RUNNING", "项目没有开放代次，请先启动")
    try:
        validate_payload(body.action, body.payload)
    except ValidationError as exc:
        raise _error("INVALID_VALUE", "动作载荷不合法", exc.errors()) from exc
    if body.idempotency_key and body.idempotency_key.startswith("model:"):
        raise _error("INVALID_VALUE", "model: 是模型调度专用前缀")
    key = body.idempotency_key or (
        f"api:{campaign_id}:{generation_id}:{spec_hash(body.action, body.payload)}"
    )
    request_doc = {**body.model_dump(mode="json"), "idempotency_key": key}
    if body.action.value in CONTROL_ACTIONS:
        result = _exec(
            submit_control,
            conn,
            campaign_id=campaign_id,
            generation_id=generation_id,
            idempotency_key=key,
            action_type=body.action.value,
            request=request_doc,
            response={"action": body.action.value},
            validation={},
            enabled=True,
        )
        return _submit_result_payload(result)

    snapshot = _snapshot_for_action(conn, campaign, body.snapshot_id, user)
    try:
        base = StrategyConfig.from_dict(dict(snapshot["config"]))
    except StrategyConfigError as exc:
        raise _from_exc(exc) from exc
    compiled = _exec(
        compile_action,
        body.action,
        body.payload,
        base=base,
        conn=conn,
        owner_id=_owner(user) if _owner(user) is not None else campaign.get("owner_id"),
        known_factors=known_factor_names(),
    )
    if compiled.status == "noop":
        return {
            "status": "skipped",
            "code": "NOOP_PATCH",
            "campaign_id": campaign_id,
            "generation_id": generation_id,
            "compiled": {
                "config_hash": compiled.config_hash,
                "diff": {path: dict(value) for path, value in compiled.diff.items()},
                "warnings": [dict(item) for item in compiled.warnings],
            },
        }
    if compiled.status != "compiled" or compiled.config is None:
        raise _error("INVALID_VALUE", "动作没有可执行的配置草稿")
    resolved_hash = compiled.resolved_config_hash or compiled.config_hash
    if not resolved_hash:
        raise _error("INVALID_VALUE", "动作缺少配置哈希")
    result = _exec(
        submit_trial,
        conn,
        TrialSubmission(
            campaign_id=campaign_id,
            generation_id=generation_id,
            idempotency_key=key,
            action_type=body.action.value,
            spec_hash=spec_hash(body.action, body.payload),
            snapshot_id=int(snapshot["snapshot_id"]),
            resolved_config=compiled.config.to_dict(),
            resolved_config_hash=resolved_hash,
            config_schema_version=compiled.config_schema_version,
            defaulted_fields=compiled.defaulted_fields,
            request=request_doc,
            response={"action": body.action.value, "compiled": compiled.to_dict()},
            validation={"compiled": compiled.to_dict()},
        ),
        enabled=True,
    )
    if result.status == "created" and result.trial_id is not None:
        enqueue_research_trials(
            TaskService(),
            conn,
            campaign_id=campaign_id,
            generation_id=generation_id,
            trial_ids=[result.trial_id],
        )
    return _submit_result_payload(result, compiled)


# ---------------------------------------------------------------- trials


_TRIAL_COLUMNS = """
  t.trial_id, t.campaign_id, t.generation_id, t.parent_trial_id, t.snapshot_id,
  t.hypothesis_id, t.action_type, t.spec_hash, t.resolved_config_hash,
  t.config_schema_version, t.defaulted_fields, t.draft_strategy_id, t.task_id,
  t.status, t.error_code, t.error_detail, t.created_at, t.finished_at
"""


def _load_trial(conn: Connection, trial_id: int, user: dict[str, Any]) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_TRIAL_COLUMNS}, t.resolved_config, c.name AS campaign_name,
                   c.status AS campaign_status, c.owner_id AS campaign_owner_id,
                   c.created_by AS campaign_created_by
            FROM research_trial t
            JOIN research_campaign c ON c.campaign_id = t.campaign_id
            WHERE t.trial_id = %s
            """,
            (trial_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise _error("TRIAL_NOT_FOUND", f"候选不存在：{trial_id}", {"trial_id": trial_id})
    owner = _owner(user)
    if owner is not None and row["campaign_owner_id"] != owner:
        legacy_own = row["campaign_owner_id"] is None and row["campaign_created_by"] == _actor(user)
        if not legacy_own:
            raise _error("BASELINE_FORBIDDEN", "候选属于其他研究员", {"trial_id": trial_id})
    return dict(row)


@router.get("/trials")
def list_lab_trials(
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    campaign_id: Annotated[int | None, Query(gt=0)] = None,
    generation_id: Annotated[int | None, Query(gt=0)] = None,
    status: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    if status is not None and status not in TRIAL_TRANSITIONS:
        raise _error("INVALID_VALUE", f"未知试验状态：{status}", {"status": status})
    user = _user(request)
    owner = _owner(user)
    where: list[LiteralString] = []
    params: list[Any] = []
    if owner is not None:
        where.append("(c.owner_id = %s OR (c.owner_id IS NULL AND c.created_by = %s))")
        params.extend([owner, _actor(user)])
    if campaign_id is not None:
        where.append("t.campaign_id = %s")
        params.append(campaign_id)
    if generation_id is not None:
        where.append("t.generation_id = %s")
        params.append(generation_id)
    if status is not None:
        where.append("t.status = %s")
        params.append(status)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT count(*) AS n FROM research_trial t "
            f"JOIN research_campaign c ON c.campaign_id = t.campaign_id {clause}",
            tuple(params),
        )
        total = int(require_row(cur.fetchone())["n"])
        cur.execute(
            f"""
            SELECT {_TRIAL_COLUMNS}, c.name AS campaign_name,
                   m.window_name, m.verdict, m.psr, m.dsr, m.sample_n, m.coverage
            FROM research_trial t
            JOIN research_campaign c ON c.campaign_id = t.campaign_id
            LEFT JOIN LATERAL (
              SELECT window_name, verdict, psr, dsr, sample_n, coverage
              FROM research_metric mm WHERE mm.trial_id = t.trial_id
              ORDER BY mm.created_at DESC, mm.metric_id DESC LIMIT 1
            ) m ON true
            {clause}
            ORDER BY t.created_at DESC, t.trial_id DESC
            LIMIT %s OFFSET %s
            """,
            (*params, limit, offset),
        )
        items = [dict(row) for row in cur.fetchall()]
    for item in items:
        item["psr"] = float(item["psr"]) if item["psr"] is not None else None
        item["dsr"] = float(item["dsr"]) if item["dsr"] is not None else None
        item["coverage"] = float(item["coverage"]) if item["coverage"] is not None else None
        item["indeterminate"] = item.get("verdict") not in (None, "ok") or item.get("dsr") is None
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.get("/trials/{trial_id}")
def get_lab_trial(
    trial_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    trial = _load_trial(conn, trial_id, _user(request))
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT metric_id, window_name, metrics, sample_n, coverage, psr, dsr, verdict, "
            "created_at FROM research_metric WHERE trial_id = %s ORDER BY metric_id",
            (trial_id,),
        )
        metrics = [dict(row) for row in cur.fetchall()]
        cur.execute(
            "SELECT artifact_id, kind, uri, schema_version, row_count, content_hash, bytes, "
            "created_at FROM research_artifact WHERE trial_id = %s ORDER BY artifact_id",
            (trial_id,),
        )
        artifacts = [dict(row) for row in cur.fetchall()]
    for metric in metrics:
        for key in ("coverage", "psr", "dsr"):
            if metric[key] is not None:
                metric[key] = float(metric[key])
    trial["metrics"] = metrics
    trial["artifacts"] = artifacts
    return trial


_ARTIFACT_ROOT = Path("research")


@router.get("/trials/{trial_id}/artifacts/{artifact_id}")
def get_lab_trial_artifact(
    trial_id: int,
    artifact_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> FileResponse:
    _load_trial(conn, trial_id, _user(request))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT kind, uri FROM research_artifact WHERE artifact_id = %s AND trial_id = %s",
            (artifact_id, trial_id),
        )
        row = cur.fetchone()
    if row is None:
        raise _error(
            "ARTIFACT_NOT_FOUND",
            f"产物不存在：{artifact_id}",
            {"artifact_id": artifact_id, "trial_id": trial_id},
        )
    kind, uri = str(row[0]), str(row[1])
    root = (get_settings().data_dir / _ARTIFACT_ROOT).resolve()
    path = Path(uri).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise _error(
            "ARTIFACT_MISSING",
            "产物文件缺失或不在数据目录内",
            {"artifact_id": artifact_id, "trial_id": trial_id, "kind": kind},
        )
    return FileResponse(
        path,
        media_type="application/json",
        filename=f"trial_{trial_id}_{kind}.json",
    )


@router.get("/trials/{trial_id}/diagnostics")
def get_lab_trial_diagnostics(
    trial_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    trial = _load_trial(conn, trial_id, _user(request))
    return {
        "trial": {
            "trial_id": trial["trial_id"],
            "campaign_id": trial["campaign_id"],
            "generation_id": trial["generation_id"],
            "status": trial["status"],
            "error_code": trial["error_code"],
            "error_detail": trial["error_detail"],
            "defaulted_fields": trial["defaulted_fields"],
            "resolved_config_hash": trial["resolved_config_hash"],
        },
        "campaign_diagnostics": _exec(
            diagnostics,
            conn,
            int(trial["campaign_id"]),
            generation_id=int(trial["generation_id"]),
        ),
    }


# ---------------------------------------------------------------- report


def _generation_payload(row: dict[str, Any]) -> dict[str, Any]:
    n_eff = row.get("n_eff")
    pbo = row.get("pbo")
    return {
        "generation_id": int(row["generation_id"]),
        "generation_no": int(row["generation_no"]),
        "status": str(row["status"]),
        "n_trial": int(row.get("n_trial") or 0),
        "n_eff": float(n_eff) if n_eff is not None else None,
        "pbo": float(pbo) if pbo is not None else None,
        "n_eff_indeterminate": n_eff is None,
        "pbo_indeterminate": pbo is None,
        "determinate": n_eff is not None and pbo is not None,
        "created_at": row.get("created_at"),
        "closed_at": row.get("closed_at"),
    }


@router.get("/campaigns/{campaign_id}/report")
def get_lab_campaign_report(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    generation_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict[str, Any]:
    user = _user(request)
    campaign = _load_campaign(conn, campaign_id, user)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT generation_id, generation_no, status, n_trial, n_eff, pbo, "
            "frozen_params, created_at, closed_at FROM research_generation "
            "WHERE campaign_id = %s ORDER BY generation_no",
            (campaign_id,),
        )
        generations = [dict(row) for row in cur.fetchall()]
        if generation_id is None:
            chosen = generations[-1] if generations else None
        else:
            chosen = next(
                (item for item in generations if int(item["generation_id"]) == generation_id), None
            )
            if chosen is None:
                raise _error(
                    "TRIAL_NOT_FOUND",
                    f"代次不存在：{generation_id}",
                    {"generation_id": generation_id},
                )
        if chosen is None:
            return {
                "campaign": _campaign_payload(conn, campaign),
                "generations": [],
                "generation": None,
                "candidates": [],
            }
        cur.execute(
            f"""
            SELECT {_TRIAL_COLUMNS}, m.window_name, m.metrics, m.verdict, m.psr, m.dsr,
                   m.sample_n, m.coverage
            FROM research_trial t
            LEFT JOIN LATERAL (
              SELECT window_name, metrics, verdict, psr, dsr, sample_n, coverage
              FROM research_metric mm WHERE mm.trial_id = t.trial_id
              ORDER BY mm.created_at DESC, mm.metric_id DESC LIMIT 1
            ) m ON true
            WHERE t.campaign_id = %s AND t.generation_id = %s
            ORDER BY t.trial_id
            """,
            (campaign_id, int(chosen["generation_id"])),
        )
        trials = [dict(row) for row in cur.fetchall()]

    metrics_by_trial: dict[int, dict[str, Any]] = {}
    for trial in trials:
        raw = trial.get("metrics")
        if isinstance(raw, dict) and {"sharpe", "n"} <= set(raw):
            metrics_by_trial[int(trial["trial_id"])] = raw
    ranking = None
    ranking_error = None
    if metrics_by_trial:
        try:
            ranking = rank_candidates(
                metrics_by_trial,
                n_trial=len(trials),
                n_eff=float(chosen["n_eff"]) if chosen["n_eff"] is not None else None,
            )
        except OrchestratorError as exc:
            ranking_error = exc.to_dict()
    rank_by_trial = {item.trial_id: item for item in ranking or ()}
    candidates = []
    for trial in trials:
        metric = rank_by_trial.get(int(trial["trial_id"]))
        dsr = metric.dsr if metric is not None else trial.get("dsr")
        candidates.append(
            {
                "trial_id": int(trial["trial_id"]),
                "action_type": trial["action_type"],
                "status": trial["status"],
                "resolved_config_hash": trial["resolved_config_hash"],
                "window_name": trial.get("window_name"),
                "metrics": trial.get("metrics") or {},
                "verdict": trial.get("verdict"),
                "psr": float(trial["psr"]) if trial.get("psr") is not None else None,
                "dsr": float(dsr) if dsr is not None else None,
                "sample_n": trial.get("sample_n"),
                "coverage": float(trial["coverage"]) if trial.get("coverage") is not None else None,
                "defaulted_fields": list(trial.get("defaulted_fields") or []),
                "error_code": trial.get("error_code"),
                "error_detail": trial.get("error_detail"),
                "rank": metric.rank if metric is not None else None,
                "indeterminate": (
                    metric.indeterminate
                    if metric is not None
                    else trial.get("verdict") not in (None, "ok") or dsr is None
                ),
            }
        )
    generation_payload = _generation_payload(chosen)
    if chosen["status"] == "open":
        generation_payload["n_trial"] = len(trials)
    generation_payload["n_trial_candidates"] = len(trials)
    generation_payload["ranking"] = [
        {
            "trial_id": item.trial_id,
            "rank": item.rank,
            "dsr": item.dsr,
            "indeterminate": item.indeterminate,
        }
        for item in ranking or ()
    ]
    generation_payload["ranking_error"] = ranking_error
    return {
        "campaign": _campaign_payload(conn, campaign),
        "generations": [_generation_payload(item) for item in generations],
        "generation": generation_payload,
        "candidates": candidates,
    }


@router.get("/campaigns/{campaign_id}/diagnostics")
def get_lab_campaign_diagnostics(
    campaign_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    generation_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict[str, Any]:
    _load_campaign(conn, campaign_id, _user(request))
    return _exec(diagnostics, conn, campaign_id, generation_id=generation_id)


# ----------------------------------------------------------------- usage


def _usage_item(row: dict[str, Any]) -> dict[str, Any]:
    budget = dict(row.get("budget") or {})
    usage = dict(row.get("usage") or {})
    level = budget_level(usage, budget)
    return {
        "campaign_id": int(row["campaign_id"]),
        "name": row["name"],
        "status": row["status"],
        "budget": budget,
        "usage": usage,
        "ratios": budget_ratios(usage, budget),
        "level": level.value,
    }


@router.get("/usage")
def get_lab_usage(
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    campaign_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict[str, Any]:
    user = _user(request)
    if campaign_id is not None:
        _load_campaign(conn, campaign_id, user)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT campaign_id, name, status, budget, usage FROM research_campaign "
                "WHERE campaign_id = %s",
                (campaign_id,),
            )
            return _usage_item(dict(require_row(cur.fetchone())))
    owner = _owner(user)
    where = ""
    params: list[Any] = []
    if owner is not None:
        where = "WHERE (owner_id = %s OR (owner_id IS NULL AND created_by = %s))"
        params = [owner, _actor(user)]
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT campaign_id, name, status, budget, usage FROM research_campaign "
            f"{where} ORDER BY created_at DESC, campaign_id DESC",
            tuple(params),
        )
        return {"items": [_usage_item(dict(row)) for row in cur.fetchall()]}


# -------------------------------------------------------------- backfill


def _coverage_payload(report: Any) -> dict[str, Any]:
    return {
        "factor_name": report.factor_name,
        "version": int(report.version),
        "date_from": report.date_from,
        "date_to": report.date_to,
        "expected_days": int(report.expected_days),
        "available_days": int(report.available_days),
        "coverage": float(report.coverage),
        "missing_dates": [item.isoformat() for item in report.missing_dates],
    }


def _job_payload(job: dict[str, Any]) -> dict[str, Any]:
    total = int(job.get("progress_total") or 0)
    done = int(job.get("progress_done") or 0)
    return {
        **job,
        "progress": round(done / total, 6) if total else None,
    }


@router.post("/factors/{factor_name}/backfill")
def start_factor_backfill(
    factor_name: str,
    body: BackfillCreate,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    job_id = _exec(
        start_backfill,
        conn,
        factor_name=factor_name,
        version=body.version,
        date_from=body.date_from,
        date_to=body.date_to,
        actor=_actor(user),
    )
    job = get_backfill_job(conn, int(job_id))
    if job is None:
        raise _error("BACKFILL_NOT_FOUND", f"回填作业不存在：{job_id}", {"job_id": job_id})
    if job["status"] != "done":
        try:
            task = TaskService().create(
                name=f"因子回填 {factor_name} v{body.version}",
                kind="factor_backfill",
                params={"job_id": int(job_id)},
                progress_total=job["progress_total"],
                source_type="factor_backfill",
                source_id=int(job_id),
                conn=conn,
            )
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE factor_backfill_job SET task_id = %s WHERE job_id = %s",
                    (int(task["task_id"]), int(job_id)),
                )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - 任务入队失败要显式回滚作业状态
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE factor_backfill_job SET status = 'failed', finished_at = now() "
                    "WHERE job_id = %s AND status = 'queued'",
                    (int(job_id),),
                )
            conn.commit()
            raise _error("INVALID_VALUE", f"回填任务入队失败：{exc}") from exc
    job = get_backfill_job(conn, int(job_id)) or job
    return {
        "job": _job_payload(job),
        "coverage": _coverage_payload(
            _exec(
                coverage,
                conn,
                factor_name=factor_name,
                version=body.version,
                date_from=body.date_from,
                date_to=body.date_to,
            )
        ),
    }


@router.post("/factors/{factor_name}/backfill/{job_id}/{operation}")
def control_backfill(
    factor_name: str,
    job_id: int,
    operation: Literal["pause", "resume"],
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    target = "paused" if operation == "pause" else "queued"
    allowed = ["queued", "running"] if operation == "pause" else ["paused"]
    updated = conn.execute(
        "UPDATE factor_backfill_job SET status=%s WHERE job_id=%s AND factor_name=%s "
        "AND status=ANY(%s) AND (created_by=%s OR %s) RETURNING job_id",
        (target, job_id, factor_name, allowed, _actor(user), bool(user.get("is_super"))),
    ).fetchone()
    if not updated:
        raise _error("BACKFILL_NOT_FOUND", "作业不可操作或状态已变化")
    return {"job_id": job_id, "status": target}


@router.get("/factors/{factor_name}/backfill")
def get_factor_backfill(
    factor_name: str,
    conn: Annotated[Connection, Depends(lab_conn)],
    job_id: Annotated[int | None, Query(gt=0)] = None,
    version: Annotated[int | None, Query(gt=0)] = None,
    date_from: Annotated[date | None, Query()] = None,
    date_to: Annotated[date | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    jobs: list[dict[str, Any]] = []
    if job_id is not None:
        job = get_backfill_job(conn, job_id)
        if job is None or job["factor_name"] != factor_name:
            raise _error("BACKFILL_NOT_FOUND", f"回填作业不存在：{job_id}", {"job_id": job_id})
        jobs = [job]
    else:
        where: list[LiteralString] = ["factor_name = %s"]
        params: list[Any] = [factor_name]
        if version is not None:
            where.append("version = %s")
            params.append(version)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT job_id, factor_name, version, date_from, date_to, status, "
                "progress_done, progress_total, task_id, created_by, created_at, finished_at "
                f"FROM factor_backfill_job WHERE {' AND '.join(where)} "
                "ORDER BY job_id DESC LIMIT %s",
                (*params, limit),
            )
            jobs = [dict(row) for row in cur.fetchall()]
    latest = jobs[0] if jobs else None
    report = None
    cov_version = version if version is not None else (latest["version"] if latest else None)
    cov_from = date_from if date_from is not None else (latest["date_from"] if latest else None)
    cov_to = date_to if date_to is not None else (latest["date_to"] if latest else None)
    if cov_version is not None and cov_from is not None and cov_to is not None:
        report = _exec(
            coverage,
            conn,
            factor_name=factor_name,
            version=int(cov_version),
            date_from=cov_from,
            date_to=cov_to,
        )
    drift = []
    if report is not None:
        drift = [
            row[0]
            for row in conn.execute(
                "SELECT trade_date FROM factor_value_manifest WHERE factor_name=%s AND version=%s "
                "AND status='drift' AND trade_date BETWEEN %s AND %s ORDER BY trade_date",
                (factor_name, cov_version, cov_from, cov_to),
            )
        ]
    return {
        "factor_name": factor_name,
        "drift_dates": drift,
        "jobs": [_job_payload(job) for job in jobs],
        "coverage": _coverage_payload(report) if report is not None else None,
    }


@router.get("/factors/{factor_name}/coverage")
def get_factor_coverage(
    factor_name: str,
    conn: Annotated[Connection, Depends(lab_conn)],
    version: Annotated[int, Query(gt=0)],
    date_from: Annotated[date, Query()],
    date_to: Annotated[date, Query()],
) -> dict[str, Any]:
    report = _exec(
        coverage,
        conn,
        factor_name=factor_name,
        version=version,
        date_from=date_from,
        date_to=date_to,
    )
    return _coverage_payload(report)


# --------------------------------------------------------------- publish

_LOCKBOX_REPEAT_REASON_MIN = 10


def _audit(
    conn: Connection,
    user: dict[str, Any],
    action: str,
    target: str,
    detail: dict[str, Any],
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO app_audit_log (actor_user_id, action, target, detail) "
            "VALUES (%s, %s, %s, %s)",
            (user.get("user_id"), action, target, Jsonb(detail)),
        )


def _snapshot_target(conn: Connection, snapshot_id: int, user: dict[str, Any]) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT snapshot_id, campaign_id, strategy_id, config_hash "
            "FROM research_snapshot WHERE snapshot_id = %s",
            (snapshot_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise _error(
            "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}", {"snapshot_id": snapshot_id}
        )
    if row["campaign_id"] is not None:
        _load_campaign(conn, int(row["campaign_id"]), user)
    else:
        owner = _owner(user)
        if owner is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT owner_id FROM strategy_config WHERE strategy_id = %s",
                    (row["strategy_id"],),
                )
                strategy_row = cur.fetchone()
            if strategy_row is None or strategy_row[0] != owner:
                raise _error(
                    "BASELINE_FORBIDDEN",
                    "该快照的基线属于其他研究员",
                    {"snapshot_id": snapshot_id, "strategy_id": row["strategy_id"]},
                )
    return dict(row)


def _strategy_badge(conn: Connection, strategy_id: int) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT origin, last_editor, config, ai_campaign_id, ai_trial_id "
            "FROM strategy_config WHERE strategy_id = %s",
            (strategy_id,),
        )
        row = cur.fetchone()
        cur.execute("SELECT name FROM factor_registry WHERE source_type = 'ai'")
        ai_names = {str(item[0]) for item in cur.fetchall()}
    if row is None:
        return {}
    return strategy_origin_payload(
        config=row[2] or {},
        origin=row[0],
        last_editor=row[1],
        ai_campaign_id=row[3],
        ai_trial_id=row[4],
        ai_factor_names=ai_names,
    )


def _load_approval(conn: Connection, approval_id: int) -> dict[str, Any]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT approval_id, snapshot_id, trial_id, strategy_id, requested_by, "
            "approval_by, approval_note, approval_mode, created_at "
            "FROM publish_approval WHERE approval_id = %s",
            (approval_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise _error(
            "APPROVAL_NOT_FOUND", f"审批单不存在：{approval_id}", {"approval_id": approval_id}
        )
    return dict(row)


@router.post("/publish/preview")
def preview_lab_publish(
    body: PublishPreviewRequest,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    _snapshot_target(conn, body.snapshot_id, user)
    preview = _exec(
        preview_publish,
        conn,
        snapshot_id=body.snapshot_id,
        trial_id=body.trial_id,
        mode=body.mode,
    )
    return preview.to_dict()


@router.post("/publish/approvals", status_code=201)
def create_publish_approval(
    body: ApprovalCreate,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    target = _snapshot_target(conn, body.snapshot_id, user)
    if body.trial_id is not None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT snapshot_id FROM research_trial WHERE trial_id = %s",
                (body.trial_id,),
            )
            trial_row = cur.fetchone()
        if trial_row is None:
            raise _error(
                "TRIAL_NOT_FOUND", f"试验不存在：{body.trial_id}", {"trial_id": body.trial_id}
            )
        if int(trial_row[0]) != body.snapshot_id:
            raise _error(
                "ENVELOPE_MISMATCH",
                "试验与快照不属于同一研究快照",
                {
                    "trial_id": body.trial_id,
                    "snapshot_id": body.snapshot_id,
                    "trial_snapshot_id": int(trial_row[0]),
                },
            )
    note = body.approval_note.strip()
    if not note:
        raise _error("INVALID_VALUE", "审批理由不能为空", {"field": "approval_note"})
    requested_by = _actor(user)
    approval_by = (body.approval_by or requested_by).strip()
    if not approval_by:
        raise _error("INVALID_VALUE", "审批人不能为空", {"field": "approval_by"})
    if approval_by == requested_by:
        if not body.confirm:
            raise _error(
                "APPROVAL_REQUIRED",
                "单人审批需二次确认（confirm=true）并填写理由",
                {"approval_mode": "degraded_single"},
            )
        approval_mode = "degraded_single"
    else:
        approval_mode = "dual"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO publish_approval
              (snapshot_id, trial_id, strategy_id, requested_by, approval_by,
               approval_note, approval_mode)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING approval_id, snapshot_id, trial_id, strategy_id, requested_by,
                      approval_by, approval_note, approval_mode, created_at
            """,
            (
                body.snapshot_id,
                body.trial_id,
                int(target["strategy_id"]),
                requested_by,
                approval_by,
                note,
                approval_mode,
            ),
        )
        approval = dict(require_row(cur.fetchone()))
    approval.update(_strategy_badge(conn, int(approval["strategy_id"])))
    _audit(
        conn,
        user,
        "publish_approval",
        f"snapshot:{body.snapshot_id}",
        {
            "approval_id": int(approval["approval_id"]),
            "snapshot_id": body.snapshot_id,
            "trial_id": body.trial_id,
            "approval_mode": approval_mode,
            "approval_by": approval_by,
        },
    )
    return approval


@router.post("/publish")
def execute_lab_publish(
    body: PublishRequest,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    if not get_settings().research_publish_enabled:
        raise HTTPException(
            status_code=403, detail={"code": "PUBLISH_DISABLED", "message": "发布已关闭"}
        )
    approval = _load_approval(conn, body.approval_id)
    if int(approval["snapshot_id"]) != body.snapshot_id or approval["trial_id"] != body.trial_id:
        raise _error(
            "APPROVAL_MISMATCH",
            "审批单与本次发布的目标不一致",
            {
                "approval_id": body.approval_id,
                "approval_snapshot_id": int(approval["snapshot_id"]),
                "approval_trial_id": approval["trial_id"],
                "snapshot_id": body.snapshot_id,
                "trial_id": body.trial_id,
            },
        )
    target = _snapshot_target(conn, body.snapshot_id, user)
    if int(approval["strategy_id"]) != int(target["strategy_id"]):
        raise _error(
            "APPROVAL_MISMATCH",
            "审批单指向的策略与快照基线不一致",
            {"approval_id": body.approval_id, "strategy_id": target["strategy_id"]},
        )
    preview = _exec(
        preview_publish,
        conn,
        snapshot_id=body.snapshot_id,
        trial_id=body.trial_id,
        mode=body.mode,
    )
    if preview.blocking:
        raise _error(
            "PUBLISH_BLOCKED",
            "试发布存在阻断项，禁止发布",
            {"blocking": preview.blocking},
        )
    result = _exec(
        publish_strategy,
        conn,
        snapshot_id=body.snapshot_id,
        trial_id=body.trial_id,
        approval_by=str(approval["approval_by"]),
        approval_note=str(approval["approval_note"]),
        actor=_actor(user),
        mode=body.mode,
        confirm=str(approval["approval_mode"]) == "degraded_single",
    )
    _audit(
        conn,
        user,
        "publish",
        f"strategy:{result.name}",
        {
            "publish_id": result.publish_id,
            "snapshot_id": body.snapshot_id,
            "trial_id": body.trial_id,
            "strategy_id": result.strategy_id,
            "version": result.version,
            "mode": result.mode,
            "approval_id": body.approval_id,
            "approval_mode": result.approval_mode,
            "effective_from": result.effective_from.isoformat(),
            "created": result.created,
        },
    )
    payload = result.to_dict()
    payload["approval_id"] = body.approval_id
    return payload


@router.post("/rollback")
def rollback_lab_strategy(
    body: RollbackRequest,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    owner = _owner(user)
    stored = get_strategy_by_name(conn, body.name, body.to_version, owner=owner)
    if stored is None:
        if owner is not None and get_strategy_by_name(conn, body.name, body.to_version) is not None:
            raise _error(
                "BASELINE_FORBIDDEN",
                "不能回滚其他 owner 的策略",
                {"name": body.name, "to_version": body.to_version},
            )
        raise _error(
            "ROLLBACK_TARGET_NOT_FOUND",
            f"找不到 {body.name} v{body.to_version}",
            {"name": body.name, "to_version": body.to_version},
        )
    reason = body.reason.strip()
    if not reason:
        raise _error("INVALID_VALUE", "回滚理由不能为空", {"field": "reason"})
    approval_by = (body.approval_by or "").strip() or None
    result = _exec(
        rollback_strategy,
        conn,
        name=body.name,
        owner_id=owner,
        to_version=body.to_version,
        actor=_actor(user),
        reason=reason,
        approval_by=approval_by,
        confirm=body.confirm,
    )
    _audit(
        conn,
        user,
        "publish_rollback",
        f"strategy:{result.name}",
        {
            "publish_id": result.publish_id,
            "name": result.name,
            "to_version": body.to_version,
            "from_version": result.previous_version,
            "version": result.version,
            "approval_mode": result.approval_mode,
            "effective_from": result.effective_from.isoformat(),
        },
    )
    return result.to_dict()


@router.get("/publish")
def list_lab_publishes(
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    campaign_id: Annotated[int | None, Query(gt=0)] = None,
    snapshot_id: Annotated[int | None, Query(gt=0)] = None,
    strategy: Annotated[str | None, Query(max_length=80)] = None,
    status: Annotated[str | None, Query(max_length=12)] = None,
    mode: Annotated[str | None, Query(max_length=12)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    user = _user(request)
    owner = _owner(user)
    where: list[LiteralString] = []
    params: list[Any] = []
    if owner is not None:
        where.append("sc.owner_id = %s")
        params.append(owner)
    if campaign_id is not None:
        where.append("rs.campaign_id = %s")
        params.append(campaign_id)
    if snapshot_id is not None:
        where.append("pr.snapshot_id = %s")
        params.append(snapshot_id)
    if strategy is not None:
        where.append("sc.name = %s")
        params.append(strategy)
    if status is not None:
        where.append("pr.status = %s")
        params.append(status)
    if mode is not None:
        where.append("pr.mode = %s")
        params.append(mode)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT count(*) AS n FROM publish_record pr "
            f"JOIN strategy_config sc ON sc.strategy_id = pr.strategy_id "
            f"LEFT JOIN research_snapshot rs ON rs.snapshot_id = pr.snapshot_id {clause}",
            tuple(params),
        )
        total = int(require_row(cur.fetchone())["n"])
        cur.execute(
            f"""
            SELECT pr.publish_id, pr.snapshot_id, pr.trial_id, pr.strategy_id,
                   sc.name AS strategy_name, pr.from_version, pr.to_version,
                   pr.from_config_hash, pr.to_config_hash, pr.mode, pr.approval_by,
                   pr.approval_mode, pr.approval_note, pr.published_by, pr.status,
                   pr.effective_from, pr.published_at, rs.campaign_id,
                   sc.origin, sc.last_editor, sc.config,
                   sc.ai_campaign_id, sc.ai_trial_id
            FROM publish_record pr
            JOIN strategy_config sc ON sc.strategy_id = pr.strategy_id
            LEFT JOIN research_snapshot rs ON rs.snapshot_id = pr.snapshot_id
            {clause}
            ORDER BY pr.publish_id DESC
            LIMIT %s OFFSET %s
            """,
            (*params, limit, offset),
        )
        rows = [dict(row) for row in cur.fetchall()]
        cur.execute("SELECT name FROM factor_registry WHERE source_type = 'ai'")
        ai_names = {str(row["name"]) for row in cur.fetchall()}
    items = []
    for row in rows:
        config = row.pop("config") or {}
        origin = row.pop("origin")
        last_editor = row.pop("last_editor")
        ai_campaign_id = row.pop("ai_campaign_id")
        ai_trial_id = row.pop("ai_trial_id")
        items.append(
            {
                **row,
                **strategy_origin_payload(
                    config=config,
                    origin=origin,
                    last_editor=last_editor,
                    ai_campaign_id=ai_campaign_id,
                    ai_trial_id=ai_trial_id,
                    ai_factor_names=ai_names,
                ),
            }
        )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/campaigns/{campaign_id}/lockbox", status_code=201)
def access_lab_lockbox(
    campaign_id: int,
    body: LockboxRequest,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict[str, Any]:
    user = _user(request)
    _load_campaign(conn, campaign_id, user)
    if not body.confirm:
        raise _error(
            "LOCKBOX_CONFIRM_REQUIRED",
            "访问锁箱前必须显式确认消耗一次",
            {"campaign_id": campaign_id},
        )
    reason = body.reason.strip()
    if not reason:
        raise _error("INVALID_VALUE", "锁箱访问理由不能为空", {"field": "reason"})
    metric_names = list(dict.fromkeys(item.strip() for item in body.metric_names if item.strip()))
    snapshot_id = body.snapshot_id
    trial_id = body.trial_id
    if trial_id is not None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT campaign_id, snapshot_id FROM research_trial WHERE trial_id = %s",
                (trial_id,),
            )
            trial_row = cur.fetchone()
        if trial_row is None:
            raise _error("TRIAL_NOT_FOUND", f"试验不存在：{trial_id}", {"trial_id": trial_id})
        if int(trial_row[0]) != campaign_id:
            raise _error(
                "ENVELOPE_MISMATCH",
                "试验不属于该项目",
                {"trial_id": trial_id, "campaign_id": campaign_id},
            )
        if snapshot_id is None:
            snapshot_id = int(trial_row[1])
        elif snapshot_id != int(trial_row[1]):
            raise _error(
                "ENVELOPE_MISMATCH",
                "试验与快照不属于同一研究快照",
                {"trial_id": trial_id, "snapshot_id": snapshot_id},
            )
    if snapshot_id is not None:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT campaign_id FROM research_snapshot WHERE snapshot_id = %s",
                (snapshot_id,),
            )
            snapshot_row = cur.fetchone()
        if snapshot_row is None:
            raise _error(
                "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}", {"snapshot_id": snapshot_id}
            )
        if snapshot_row[0] is not None and int(snapshot_row[0]) != campaign_id:
            raise _error(
                "ENVELOPE_MISMATCH",
                "快照不属于该项目",
                {"snapshot_id": snapshot_id, "campaign_id": campaign_id},
            )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT access_id FROM research_lockbox_access "
            "WHERE campaign_id = %s ORDER BY access_id",
            (campaign_id,),
        )
        prior = [int(row[0]) for row in cur.fetchall()]
    repeat = bool(prior)
    if repeat and len(reason) < _LOCKBOX_REPEAT_REASON_MIN:
        raise _error(
            "LOCKBOX_REASON_TOO_SHORT",
            f"再次开锁箱需书面理由（至少 {_LOCKBOX_REPEAT_REASON_MIN} 字）",
            {"min_length": _LOCKBOX_REPEAT_REASON_MIN},
        )
    access_no = len(prior) + 1
    supersedes = prior[-1] if repeat else None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO research_lockbox_access
              (campaign_id, snapshot_id, trial_id, granted_by, grant_reason,
               metric_names, access_no, supersedes_access_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING access_id, campaign_id, snapshot_id, trial_id, granted_by,
                      grant_reason, metric_names, access_no, supersedes_access_id,
                      candidate_modified_after, accessed_at
            """,
            (
                campaign_id,
                snapshot_id,
                trial_id,
                _actor(user),
                reason,
                metric_names,
                access_no,
                supersedes,
            ),
        )
        access = dict(require_row(cur.fetchone()))
    _audit(
        conn,
        user,
        "lockbox_access",
        f"campaign:{campaign_id}",
        {
            "access_id": int(access["access_id"]),
            "access_no": access_no,
            "repeat": repeat,
            "supersedes_access_id": supersedes,
            "snapshot_id": snapshot_id,
            "trial_id": trial_id,
            "metric_names": metric_names,
            "reason": reason,
        },
    )
    access["repeat"] = repeat
    access["invalidated_access_id"] = supersedes
    return access


class BanditProposal(BaseModel):
    campaign_id: int = Field(gt=0)
    snapshot_id: int = Field(gt=0)
    chosen: str = Field(min_length=1, max_length=64)
    reward: float = Field(ge=-1, le=1, allow_inf_nan=False)
    turnover: float = Field(ge=0, allow_inf_nan=False)
    idempotency_key: str = Field(min_length=8, max_length=140)


@router.post("/autotune/bandit")
def bandit_step(
    body: BanditProposal, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    user = _user(request)
    campaign = _load_campaign(conn, body.campaign_id, user)
    snapshot = _snapshot_for_action(conn, campaign, body.snapshot_id, user)
    factors = snapshot["config"]["factors"]
    weights = {item["name"]: float(item["weight"]) for item in factors}
    try:
        proposed = exp3(weights, body.chosen, body.reward, body.turnover)
    except (ValueError, PublishError) as exc:
        raise _error("INVALID_VALUE", str(exc)) from exc
    updated = [{**item, "weight": proposed[item["name"]]} for item in factors]
    submission = ActionRequest(
        action=ActionName.PATCH_CONFIG,
        snapshot_id=body.snapshot_id,
        reason=f"EXP3 人工输入 {body.chosen} reward={body.reward} turnover={body.turnover}",
        payload={
            "ops": [
                {"op": "set", "path": "factors", "value": updated},
                {"op": "set", "path": "selection.weighting", "value": "bandit"},
            ]
        },
        idempotency_key=f"bandit:{body.idempotency_key}",
    )
    return submit_lab_action(body.campaign_id, submission, request, conn)


@router.get("/autotune/{search_id}")
def search_detail(
    search_id: int, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM research_search WHERE search_id=%s", (search_id,))
        search = cur.fetchone()
        if not search:
            raise _error("CAMPAIGN_NOT_FOUND", "搜索不存在")
        _load_campaign(conn, search["campaign_id"], _user(request))
        for item in search["proposals"]:
            cur.execute(
                """SELECT t.status,t.error_code,t.error_detail,m.metrics,m.verdict,m.psr
                FROM research_trial t
                LEFT JOIN research_metric m ON t.trial_id=m.trial_id AND m.window_name='research'
                WHERE t.trial_id=%s AND t.campaign_id=%s""",
                (item["trial_id"], search["campaign_id"]),
            )
            row = cur.fetchone()
            if row is None:
                raise _error("INVALID_VALUE", "搜索试验已缺失")
            score = None
            if row["status"] in {"scored", "succeeded"} and row["verdict"] == "ok":
                if search["spec"].get("objective", "psr") == "psr":
                    score = float(row["psr"]) if row["psr"] is not None else None
                else:
                    score = objective_score(row["metrics"] or {})
            pruned = row["error_code"] == "SEARCH_PRUNED"
            item.update(
                status="pruned" if pruned else row["status"],
                score=score,
                reason=row["error_detail"] if pruned else None,
            )
        return search


@router.post("/autotune/search")
def search_step(
    body: Search, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    user = _user(request)
    campaign = _load_campaign(conn, body.campaign_id, user)
    spec = body.model_dump(mode="json")
    conn.execute(
        "INSERT INTO research_search(campaign_id,spec) VALUES(%s,%s) ON CONFLICT DO NOTHING",
        (body.campaign_id, Jsonb(spec)),
    )
    row = conn.execute(
        "SELECT search_id,spec FROM research_search WHERE campaign_id=%s FOR UPDATE",
        (body.campaign_id,),
    ).fetchone()
    # Searches registered before objective versioning always used PSR.
    if row and "objective" not in row[1] and "objective" not in body.model_fields_set:
        spec["objective"] = "psr"
    if not row or {"objective": "psr", **row[1]} != spec:
        raise _error("SEARCH_SPACE_FROZEN", "项目搜索空间已冻结")
    search = search_detail(row[0], request, conn)
    history = search["proposals"]
    if any(item["score"] is None and item["status"] != "pruned" for item in history):
        return {**search, "state": "waiting_or_unscored"}
    snapshot = _snapshot_for_action(conn, campaign, body.snapshot_id, user)
    baseline = {}
    for key in body.space:
        value = snapshot["config"]
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        baseline[key] = value
    proposal = _exec(suggest, body, history, baseline)
    if proposal is None:
        return {**search, "state": "stopped"}
    submission = ActionRequest(
        action=ActionName.PATCH_CONFIG,
        snapshot_id=body.snapshot_id,
        payload={
            "ops": [{"op": "set", "path": key, "value": value} for key, value in proposal.items()]
        },
        idempotency_key=f"autotune:{row[0]}:{len(history)}",
    )
    result = submit_lab_action(body.campaign_id, submission, request, conn)
    if result.get("trial_id") is None:
        raise _error("INVALID_VALUE", "搜索未产生有效试验")
    conn.execute(
        "UPDATE research_search SET proposals=proposals || %s WHERE search_id=%s",
        (Jsonb([{"params": proposal, "trial_id": result["trial_id"]}]), row[0]),
    )
    return search_detail(row[0], request, conn)


@router.get("/risk-model")
def risk_models(conn: Annotated[Connection, Depends(lab_conn)]) -> dict:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT v.*,a.n_stock,a.exposure_hash,a.cov_hash FROM risk_model_version v "
            "JOIN risk_model_artifact a USING(version_id) WHERE a.trade_date=v.effective_date "
            "ORDER BY effective_date DESC,version_id DESC LIMIT 100"
        )
        return {"versions": cursor.fetchall()}


@router.get("/risk-model/{version}/attribution")
def risk_attribution(
    version: int,
    day: date,
    strategy_id: int,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
    end: date | None = None,
) -> dict:
    import pandas as pd

    from quant.pipeline.backend import DefaultBackend
    from quant.risk.model import attribution, cross_section
    from quant.risk.store import load

    owner = _owner(_user(request))
    strategy = get_strategy(conn, strategy_id)
    if not strategy or (owner is not None and strategy.owner_id != owner):
        raise _error("BASELINE_NOT_FOUND", "策略不可用")
    previous = conn.execute(
        "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date<%s", (day,)
    ).fetchone()
    if not previous or not previous[0]:
        raise _error("INVALID_VALUE", "缺少前一交易日")
    prior = previous[0]
    end = end or day
    sessions = [
        row[0]
        for row in conn.execute(
            "SELECT cal_date FROM trade_calendar WHERE is_open AND cal_date BETWEEN %s AND %s "
            "ORDER BY cal_date LIMIT 253",
            (day, end),
        ).fetchall()
    ]
    if not sessions or sessions[0] != day or sessions[-1] != end or len(sessions) > 252:
        raise _error("INVALID_VALUE", "起止日必须为交易日，区间最多 252 个交易日")
    signals = {}
    for signal_day, symbol, weight in conn.execute(
        "SELECT trade_date,symbol,weight FROM strategy_signal WHERE strategy_id=%s "
        "AND trade_date >= %s AND trade_date < %s",
        (strategy_id, prior, end),
    ).fetchall():
        signals.setdefault(signal_day, {})[symbol] = weight
    root = get_settings().data_dir
    daily = []
    cumulative = dict.fromkeys(("style_and_country", "industry", "specific", "total"), 0.0)
    try:
        model = load(conn, root, version, prior)
        bars = DefaultBackend(conn, root).price_bars(list(model.design.index), prior, end)
        prices = bars.pivot(index="trade_date", columns="symbol", values="close")
        prices.index = pd.Index([pd.Timestamp(value).date() for value in prices.index])
        cap = pd.Series(1.0, index=model.design.index)
        for current in sessions:
            if not signals.get(prior):
                raise ValueError(f"{prior} 无信号权重")
            if current not in prices.index or prior not in prices.index:
                raise ValueError(f"{current} 缺少当日或前一交易日行情")
            returns = prices.loc[current].astype(float) / prices.loc[prior].astype(float) - 1
            factors, _ = cross_section(model.design, returns, cap)
            result = attribution(model, pd.Series(signals[prior], dtype=float), factors, returns)
            daily.append({"day": current, **result})
            wealth = 1 + cumulative["total"]
            for key in cumulative:
                cumulative[key] += wealth * result[key]
            prior = current
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise _error("INVALID_VALUE", str(exc)) from exc
    series = pd.DataFrame(daily)
    volatility = series["total"].std()
    ratio = float(series["specific"].std() / volatility) if volatility > 0 else None
    return {
        "version": version,
        "day": day,
        "end": end,
        "source": "signal_close_to_close",
        "regression": "equal_weight",
        "degraded": model.degraded,
        "contributions": cumulative,
        "daily": daily,
        "specific_volatility_ratio": ratio,
    }


@router.get("/campaigns/{campaign_id}/position-runs")
def position_runs(
    campaign_id: int, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    _load_campaign(conn, campaign_id, _user(request))
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """SELECT run_id,algo,env_version,state_dim,action_dim,seed,n_episode,n_step,
                      eff_trials::float8,bc_r2::float8,status,finished_at,checkpoint_hash,
                      reward_spec->>'notice' AS notice,reward_spec->'test_reward' AS test_reward,
                      false AS publishable
               FROM rl_training_run WHERE campaign_id=%s ORDER BY run_id DESC LIMIT 100""",
            (campaign_id,),
        )
        return {"runs": cur.fetchall(), "mode": "shadow"}


@router.get("/shadow")
def shadow_report(
    baseline: int, candidate: int, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    return _exec(compare_paper, conn, baseline, candidate, _owner(_user(request)))


class RolloutPreview(BaseModel):
    factor: str = Field(min_length=1, max_length=64)
    source: int = Field(gt=0)
    target: int = Field(gt=0)
    mode: Literal["partial", "all_or_nothing"] = "partial"
    cross_owner: bool = False


class RolloutAction(BaseModel):
    note: str = Field(default="", max_length=2000)
    confirm: bool = False


@router.post("/rollouts/preview")
def preview_rollout(
    body: RolloutPreview, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    user = _user(request)
    return _exec(rollout.preview, conn, actor=_actor(user), owner=_owner(user), **body.model_dump())


@router.get("/rollouts/{batch_id}")
def rollout_detail(
    batch_id: int, request: Request, conn: Annotated[Connection, Depends(lab_conn)]
) -> dict:
    user = _user(request)
    return _exec(rollout.detail, conn, batch_id, _actor(user), _owner(user))


@router.post("/rollouts/{batch_id}/{operation}")
def rollout_action(
    batch_id: int,
    operation: Literal["approvals", "commit", "rollback"],
    body: RolloutAction,
    request: Request,
    conn: Annotated[Connection, Depends(lab_conn)],
) -> dict:
    user = _user(request)
    return _exec(
        rollout.action, conn, batch_id, _actor(user), _owner(user), operation, **body.model_dump()
    )


__all__ = ["router", "lab_conn", "require_research_enabled"]
