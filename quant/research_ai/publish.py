"""发布事务：研究草稿 → 线上版本（票 110）。

严格顺序：锁基线 → 乐观并发校验 `config_hash` → 校验试运行产物/因子状态 →
退休旧 active → 追加新版本 → 写 `publish_record`。所有写入在调用方同一事务内完成。

口径：
- `config_hash` 唯一入口是 `canonical_config_hash`（等价 `StrategyConfig.config_hash`），
  研究快照、试运行与发布共用，避免下次发布误报 `BASELINE_CHANGED`。
- 研究 trial 永远不写 `strategy_config`；只有发布/回滚/级联才追加版本。
- `effective_from` 控制下单解析：`resolve_effective_config` 在该日期前仍返回旧版本。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.factor.values import BackfillIncomplete, require_full_coverage
from quant.research_ai.resolver import CURRENT_CONFIG_SCHEMA_VERSION
from quant.research_ai.snapshot import Snapshot, SnapshotError, get_snapshot
from quant.strategy.config import SavedStrategy, StrategyConfig, StrategyConfigError
from quant.strategy.store import (
    StoredStrategy,
    active_strategy,
    effective_strategies,
    get_strategy_by_name,
)

PublishMode = Literal["normal", "rebase", "rollback"]

#: 管线每日启动时间；晚于它发布顺延 T+1，早于它当天生效
DEFAULT_PIPELINE_START = time(15, 0)

#: 能被线上加载的因子版本状态；staging/retired 一律拒绝发布
LOADABLE_FACTOR_STATUSES = frozenset({"active", "deprecated"})

#: 只有跑完并评分的 trial 允许发布
PUBLISHABLE_TRIAL_STATUSES = frozenset({"succeeded", "scored"})


class PublishError(ValueError):
    """发布拒绝的明确错误码；调用方不得静默改写为成功。"""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


@dataclass(frozen=True)
class PublishResult:
    publish_id: int
    strategy_id: int
    name: str
    version: int
    previous_version: int | None
    config_hash: str
    previous_config_hash: str | None
    mode: str
    effective_from: date
    approval_mode: str
    created: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "publish_id": self.publish_id,
            "strategy_id": self.strategy_id,
            "name": self.name,
            "version": self.version,
            "previous_version": self.previous_version,
            "config_hash": self.config_hash,
            "previous_config_hash": self.previous_config_hash,
            "mode": self.mode,
            "effective_from": self.effective_from.isoformat(),
            "approval_mode": self.approval_mode,
            "created": self.created,
        }


@dataclass(frozen=True)
class PublishPreview:
    snapshot_id: int
    trial_id: int | None
    strategy_id: int
    strategy_name: str
    mode: str
    active_version: int
    active_config_hash: str
    snapshot_config_hash: str
    candidate_config_hash: str | None
    final_config_hash: str | None
    rebased: bool
    replayed: bool
    diff: list[dict[str, Any]]
    blocking: list[dict[str, Any]]
    warnings: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "trial_id": self.trial_id,
            "strategy_id": self.strategy_id,
            "strategy_name": self.strategy_name,
            "mode": self.mode,
            "active_version": self.active_version,
            "active_config_hash": self.active_config_hash,
            "snapshot_config_hash": self.snapshot_config_hash,
            "candidate_config_hash": self.candidate_config_hash,
            "final_config_hash": self.final_config_hash,
            "rebased": self.rebased,
            "replayed": self.replayed,
            "diff": self.diff,
            "blocking": self.blocking,
            "warnings": self.warnings,
        }


@dataclass(frozen=True)
class _ActiveRow:
    strategy_id: int
    name: str
    version: int
    config: dict[str, Any]
    lineage: dict[str, Any]
    owner_id: int | None
    config_hash: str
    origin: str = "manual"
    ai_campaign_id: int | None = None
    ai_trial_id: int | None = None


def _config_factor_names(data: Mapping[str, Any]) -> set[str]:
    filters = data.get("filters") or {}
    names = {str(item.get("name")) for item in data.get("factors") or [] if item.get("name")}
    names |= set(filters.get("factor_min") or {})
    names |= set(filters.get("factor_max") or {})
    return names


def _load_config(data: Mapping[str, Any], *, where: str) -> StrategyConfig:
    try:
        return StrategyConfig.from_dict(dict(data), known_factors=_config_factor_names(data))
    except StrategyConfigError as exc:
        raise PublishError("CONFIG_INVALID", f"{where} 配置无法规范化：{exc}") from exc


def canonical_config_hash(config: StrategyConfig | Mapping[str, Any]) -> str:
    """研究侧与发布侧唯一的 `config_hash` 算法。"""
    if isinstance(config, StrategyConfig):
        return config.config_hash
    return _load_config(config, where="候选").config_hash


def next_effective_date(now: datetime, pipeline_start: time = DEFAULT_PIPELINE_START) -> date:
    """未过当日管线启动时间当天生效，否则顺延到 T+1（自然日）。"""
    if now.time() >= pipeline_start:
        return now.date() + timedelta(days=1)
    return now.date()


def _saved_to_result(
    saved: SavedStrategy,
    *,
    publish_id: int,
    previous_version: int | None,
    previous_config_hash: str | None,
    mode: str,
    effective_from: date,
    approval_mode: str,
    created: bool,
) -> PublishResult:
    return PublishResult(
        publish_id=publish_id,
        strategy_id=saved.strategy_id,
        name=saved.name,
        version=saved.version,
        previous_version=previous_version,
        config_hash=saved.config_hash,
        previous_config_hash=previous_config_hash,
        mode=mode,
        effective_from=effective_from,
        approval_mode=approval_mode,
        created=created,
    )


def _lock_name(conn: Connection, name: str) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", (name,))


def _active_row(conn: Connection, *, name: str, owner_id: int | None) -> _ActiveRow:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, name, version, config, lineage, owner_id, "
            "origin, ai_campaign_id, ai_trial_id "
            "FROM strategy_config WHERE name = %s AND owner_id IS NOT DISTINCT FROM %s "
            "AND status = 'active' FOR UPDATE",
            (name, owner_id),
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError(
            "BASELINE_NOT_FOUND",
            f"策略 {name} 没有 active 版本",
            {"name": name, "owner_id": owner_id},
        )
    config = dict(row[3] or {})
    lineage = dict(row[4] or {}) if isinstance(row[4], Mapping) else json.loads(row[4] or "{}")
    return _ActiveRow(
        strategy_id=int(row[0]),
        name=str(row[1]),
        version=int(row[2]),
        config=config,
        lineage=lineage,
        owner_id=row[5],
        config_hash=canonical_config_hash(config),
        origin=str(row[6] or "manual"),
        ai_campaign_id=row[7],
        ai_trial_id=row[8],
    )


def _retire_active(conn: Connection, name: str) -> None:
    # 同名唯一索引（不含 owner）要求先退休再插入
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE strategy_config SET status = 'retired' WHERE name = %s AND status = 'active'",
            (name,),
        )


def _next_version(conn: Connection, name: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM strategy_config WHERE name = %s", (name,)
        )
        row = cur.fetchone()
    assert row is not None
    return int(row[0])


def _insert_version(
    conn: Connection,
    *,
    name: str,
    owner_id: int | None,
    config: StrategyConfig,
    lineage: Mapping[str, Any],
    status: str,
    origin: str,
    last_editor: str,
    source: str,
    ai_campaign_id: int | None,
    ai_trial_id: int | None,
    config_schema_version: int,
) -> SavedStrategy:
    version = _next_version(conn, name)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO strategy_config
              (name, version, config, lineage, status, owner_id, origin, last_editor,
               ai_campaign_id, ai_trial_id, config_schema_version, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING strategy_id
            """,
            (
                name,
                version,
                Jsonb(config.to_dict()),
                Jsonb(dict(lineage)),
                status,
                owner_id,
                origin,
                last_editor,
                ai_campaign_id,
                ai_trial_id,
                config_schema_version,
                source,
            ),
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError("INSERT_FAILED", f"策略 {name} 新版本写入失败")
    return SavedStrategy(
        strategy_id=int(row[0]),
        name=name,
        version=version,
        config_hash=config.config_hash,
        created=True,
    )


def bump_strategy_version(
    conn: Connection,
    strategy_id: int,
    new_config: StrategyConfig | Mapping[str, Any],
    lineage: Mapping[str, Any] | None = None,
    *,
    expected_config_hash: str | None = None,
    status: str = "active",
    origin: str = "manual",
    last_editor: str = "manual",
    source: str = "manual",
    ai_campaign_id: int | None = None,
    ai_trial_id: int | None = None,
    config_schema_version: int = CURRENT_CONFIG_SCHEMA_VERSION,
) -> SavedStrategy:
    """在 `strategy_id` 所属策略名上追加新版本；调用方负责事务边界。

    `expected_config_hash` 与当前 active 行比对，不一致抛 `BASELINE_CHANGED`
    （乐观并发）；发布与因子级联共用本入口。
    """
    if status not in {"active", "draft"}:
        raise PublishError("INVALID_STATUS", f"不支持的目标状态：{status}")
    config = (
        new_config
        if isinstance(new_config, StrategyConfig)
        else _load_config(new_config, where="新版本")
    )
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, owner_id, config FROM strategy_config WHERE strategy_id = %s FOR UPDATE",
            (strategy_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError(
            "STRATEGY_NOT_FOUND", f"策略版本不存在：{strategy_id}", {"strategy_id": strategy_id}
        )
    name = str(row[0])
    owner_id = row[1]
    current = _load_config(dict(row[2] or {}), where="当前版本")
    if expected_config_hash is not None and current.config_hash != str(expected_config_hash):
        raise PublishError(
            "BASELINE_CHANGED",
            f"策略 {name} 的线上配置已变化",
            {
                "strategy_id": strategy_id,
                "expected_config_hash": str(expected_config_hash),
                "actual_config_hash": current.config_hash,
            },
        )
    merged = dict(lineage or {})
    merged["config_hash"] = config.config_hash
    merged.setdefault("created_at", datetime.now().isoformat())
    if status == "active":
        _retire_active(conn, name)
    return _insert_version(
        conn,
        name=name,
        owner_id=owner_id,
        config=config,
        lineage=merged,
        status=status,
        origin=origin,
        last_editor=last_editor,
        source=source,
        ai_campaign_id=ai_campaign_id,
        ai_trial_id=ai_trial_id,
        config_schema_version=config_schema_version,
    )


def _load_snapshot(conn: Connection, snapshot_id: int) -> Snapshot:
    try:
        return get_snapshot(conn, snapshot_id)
    except SnapshotError as exc:
        raise PublishError(exc.code, exc.message, exc.detail) from exc


def _baseline_identity(conn: Connection, strategy_id: int) -> tuple[str, int | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, owner_id FROM strategy_config WHERE strategy_id = %s", (strategy_id,)
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError(
            "BASELINE_NOT_FOUND",
            f"快照基线策略不存在：{strategy_id}",
            {"strategy_id": strategy_id},
        )
    return str(row[0]), row[1]


def _load_trial(
    conn: Connection, *, trial_id: int, snapshot_id: int
) -> tuple[dict[str, Any], str, int]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT snapshot_id, status, resolved_config, resolved_config_hash, "
            "config_schema_version,action_type FROM research_trial WHERE trial_id = %s",
            (trial_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError("TRIAL_NOT_FOUND", f"试验不存在：{trial_id}", {"trial_id": trial_id})
    if int(row[0]) != snapshot_id:
        raise PublishError(
            "ENVELOPE_MISMATCH",
            "试验与快照不属于同一研究快照",
            {"trial_id": trial_id, "snapshot_id": snapshot_id, "trial_snapshot_id": int(row[0])},
        )
    if str(row[5]).startswith("rl_"):
        raise PublishError("RL_SHADOW_ONLY", "仓位训练候选仅供影子观察")
    status = str(row[1])
    if status not in PUBLISHABLE_TRIAL_STATUSES:
        raise PublishError(
            "TRIAL_NOT_SCORED",
            f"试验状态 {status} 不可发布",
            {"trial_id": trial_id, "status": status},
        )
    config = dict(row[2] or {})
    return config, str(row[3]), int(row[4] or CURRENT_CONFIG_SCHEMA_VERSION)


def _check_artifacts(conn: Connection, trial_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM research_artifact "
            "WHERE trial_id = %s AND kind = 'trial_result' AND content_hash <> ''",
            (trial_id,),
        )
        row = cur.fetchone()
    if not row or int(row[0]) == 0:
        raise PublishError(
            "ARTIFACT_MISSING",
            "试验缺少可校验的结果产物，不能发布",
            {"trial_id": trial_id},
        )


def _check_coverage(conn: Connection, snapshot: Snapshot, config: StrategyConfig) -> None:
    for name in _config_factor_names(config.to_dict()):
        version = snapshot.ref.factor_versions.get(name)
        row = conn.execute(
            "SELECT version,source FROM factor_version WHERE factor_name=%s "
            "AND version=COALESCE(%s,(SELECT version FROM factor_registry WHERE name=%s))",
            (name, version, name),
        ).fetchone()
        if not row or (row[0] == 1 and row[1] == "manual"):
            continue
        protocol = snapshot.protocol
        start = (protocol.get("research_window") or [None])[0]
        end = (protocol.get("shadow_window") or protocol.get("select_window") or [None])[-1]
        if not start or not end:
            raise PublishError("BACKFILL_INCOMPLETE", f"{name} 缺少回填协议区间")
        try:
            report = require_full_coverage(
                conn,
                factor_name=name,
                version=row[0],
                protocol_start=date.fromisoformat(start),
                protocol_end=date.fromisoformat(end),
            )
        except BackfillIncomplete as exc:
            raise PublishError(exc.code, exc.message, exc.detail) from exc
        if not report.expected_days:
            raise PublishError("BACKFILL_INCOMPLETE", f"{name} 协议区间没有交易日")


def _check_factor_state(
    conn: Connection,
    *,
    config: Mapping[str, Any],
    factor_versions: Mapping[str, int],
) -> None:
    names = sorted(_config_factor_names(config))
    problems: dict[str, str] = {}
    with conn.cursor() as cur:
        for name in names:
            version = factor_versions.get(name)
            if version is None:
                cur.execute("SELECT version, status FROM factor_registry WHERE name = %s", (name,))
                registry = cur.fetchone()
                if registry is None:
                    problems[name] = "NOT_FOUND"
                    continue
                if str(registry[1]) != "active":
                    problems[name] = str(registry[1]).upper()
                    continue
                version = int(registry[0])
            cur.execute(
                "SELECT status FROM factor_version WHERE factor_name = %s AND version = %s",
                (name, int(version)),
            )
            row = cur.fetchone()
            if row is not None:
                status = str(row[0])
                if status not in LOADABLE_FACTOR_STATUSES:
                    problems[name] = status.upper()
                continue
            cur.execute("SELECT 1 FROM factor_registry WHERE name = %s", (name,))
            if cur.fetchone() is None:
                problems[name] = "NOT_FOUND"
    if problems:
        raise PublishError(
            "FACTOR_STATE_CHANGED",
            "配置文件引用的因子版本已不可加载",
            {"factors": problems},
        )


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, Mapping):
            flat.update(_flatten(value, path))
        else:
            flat[path] = value
    return flat


def _set_path(target: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = copy.deepcopy(value)


def _delete_path(target: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    node: Any = target
    for part in parts[:-1]:
        node = node.get(part)
        if not isinstance(node, dict):
            return
    node.pop(parts[-1], None)


def rebase_config(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """把「基线 → 候选」的字段级 diff 应用到当前线上配置。"""
    result = copy.deepcopy(dict(current))
    base_flat = _flatten(baseline)
    cand_flat = _flatten(candidate)
    for path in sorted(set(base_flat) | set(cand_flat)):
        before, after = base_flat.get(path), cand_flat.get(path)
        if path in cand_flat and path in base_flat and before == after:
            continue
        if path in cand_flat:
            _set_path(result, path, after)
        else:
            _delete_path(result, path)
    return result


_MISSING = object()


def _config_diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    old_flat = _flatten(before)
    new_flat = _flatten(after)
    changes: list[dict[str, Any]] = []
    for path in sorted(set(old_flat) | set(new_flat)):
        old = old_flat.get(path, _MISSING)
        new = new_flat.get(path, _MISSING)
        if old is not _MISSING and new is not _MISSING and old == new:
            continue
        if old is _MISSING:
            kind = "added"
        elif new is _MISSING:
            kind = "removed"
        else:
            kind = "modified"
        changes.append(
            {
                "path": path,
                "change": kind,
                "before": None if old is _MISSING else old,
                "after": None if new is _MISSING else new,
            }
        )
    return changes


def _preview_candidate(
    conn: Connection, *, snapshot_id: int, trial_id: int, name: str
) -> tuple[StrategyConfig, list[dict[str, Any]]]:
    """试发布用候选加载：状态问题进 blocking，配置不可解析仍抛错。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT snapshot_id, status, resolved_config, resolved_config_hash "
            "FROM research_trial WHERE trial_id = %s",
            (trial_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise PublishError("TRIAL_NOT_FOUND", f"试验不存在：{trial_id}", {"trial_id": trial_id})
    blocking: list[dict[str, Any]] = []
    trial_snapshot_id = int(row[0])
    status = str(row[1])
    raw = dict(row[2] or {})
    trial_hash = str(row[3])
    if trial_snapshot_id != snapshot_id:
        blocking.append(
            {
                "code": "ENVELOPE_MISMATCH",
                "message": "试验与快照不属于同一研究快照",
                "detail": {
                    "trial_id": trial_id,
                    "snapshot_id": snapshot_id,
                    "trial_snapshot_id": trial_snapshot_id,
                },
            }
        )
    if status not in PUBLISHABLE_TRIAL_STATUSES:
        blocking.append(
            {
                "code": "TRIAL_NOT_SCORED",
                "message": f"试验状态 {status} 不可发布",
                "detail": {"trial_id": trial_id, "status": status},
            }
        )
    candidate = _load_config(raw, where="候选")
    if str(raw.get("name", name)) != name:
        blocking.append(
            {
                "code": "CONFIG_INVALID",
                "message": f"候选配置名 {raw.get('name')} 与基线 {name} 不一致",
                "detail": {"trial_id": trial_id, "name": raw.get("name"), "baseline": name},
            }
        )
    if candidate.config_hash != trial_hash:
        blocking.append(
            {
                "code": "CONFIG_HASH_MISMATCH",
                "message": "试验记录的 resolved_config_hash 与配置内容不一致",
                "detail": {
                    "trial_id": trial_id,
                    "recorded_hash": trial_hash,
                    "actual_hash": candidate.config_hash,
                },
            }
        )
    try:
        _check_artifacts(conn, trial_id)
    except PublishError as exc:
        blocking.append(exc.to_dict())
    return candidate, blocking


def preview_publish(
    conn: Connection,
    *,
    snapshot_id: int,
    trial_id: int | None = None,
    mode: Literal["normal", "rebase"] = "normal",
) -> PublishPreview:
    """试发布：返回与当前 active 的字段级 diff、阻断项与警告，不写任何表。"""
    if mode not in {"normal", "rebase"}:
        raise PublishError("INVALID_MODE", f"发布模式必须是 normal/rebase：{mode}")
    snapshot = _load_snapshot(conn, snapshot_id)
    name, owner_id = _baseline_identity(conn, snapshot.ref.strategy_id)
    blocking: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if trial_id is not None:
        candidate, trial_blocking = _preview_candidate(
            conn, snapshot_id=snapshot_id, trial_id=trial_id, name=name
        )
        blocking.extend(trial_blocking)
    else:
        candidate = _load_config(snapshot.config, where="快照")
    active = _active_row(conn, name=name, owner_id=owner_id)
    snapshot_hash = canonical_config_hash(snapshot.config)
    final_config = candidate
    rebased = False
    if active.config_hash != snapshot_hash:
        if mode == "normal":
            blocking.append(
                {
                    "code": "BASELINE_CHANGED",
                    "message": "线上配置在研究快照之后被改动，请改用 rebase 或放弃发布",
                    "detail": {
                        "snapshot_config_hash": snapshot_hash,
                        "active_config_hash": active.config_hash,
                        "active_version": active.version,
                    },
                }
            )
        else:
            rebased = True
            final_config = _load_config(
                rebase_config(active.config, snapshot.config, candidate.to_dict()),
                where="重基后",
            )
            warnings.append(
                {
                    "code": "REBASE_APPLIED",
                    "message": "线上配置已变化，将把「快照基线 → 候选」的 diff 应用到当前线上配置",
                    "detail": {
                        "snapshot_config_hash": snapshot_hash,
                        "active_config_hash": active.config_hash,
                        "active_version": active.version,
                    },
                }
            )
    try:
        _check_factor_state(
            conn,
            config=final_config.to_dict(),
            factor_versions=snapshot.ref.factor_versions,
        )
        _check_coverage(conn, snapshot, final_config)
    except PublishError as exc:
        blocking.append(exc.to_dict())
    replayed = False
    existing = _find_publish(
        conn, snapshot_id=snapshot_id, to_config_hash=final_config.config_hash, mode=mode
    )
    if existing is not None:
        replayed = True
        blocking = [item for item in blocking if item.get("code") != "BASELINE_CHANGED"]
        warnings = [item for item in warnings if item.get("code") != "REBASE_APPLIED"]
    return PublishPreview(
        snapshot_id=snapshot_id,
        trial_id=trial_id,
        strategy_id=snapshot.ref.strategy_id,
        strategy_name=name,
        mode=mode,
        active_version=active.version,
        active_config_hash=active.config_hash,
        snapshot_config_hash=snapshot_hash,
        candidate_config_hash=candidate.config_hash,
        final_config_hash=final_config.config_hash,
        rebased=rebased,
        replayed=replayed,
        diff=_config_diff(active.config, final_config.to_dict()),
        blocking=blocking,
        warnings=warnings,
    )


def _find_publish(
    conn: Connection, *, snapshot_id: int, to_config_hash: str, mode: str
) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT publish_id, strategy_id, to_version, from_version, to_config_hash, "
            "from_config_hash, effective_from, approval_mode, status, mode "
            "FROM publish_record WHERE snapshot_id = %s AND to_config_hash = %s AND mode = %s",
            (snapshot_id, to_config_hash, mode),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "publish_id": int(row[0]),
        "strategy_id": int(row[1]),
        "to_version": int(row[2]),
        "from_version": int(row[3]) if row[3] is not None else None,
        "to_config_hash": str(row[4]),
        "from_config_hash": str(row[5]) if row[5] is not None else None,
        "effective_from": row[6],
        "approval_mode": str(row[7]),
        "status": str(row[8]),
        "mode": str(row[9]),
    }


def _result_from_record(record: Mapping[str, Any], name: str) -> PublishResult:
    return PublishResult(
        publish_id=int(record["publish_id"]),
        strategy_id=int(record["strategy_id"]),
        name=name,
        version=int(record["to_version"]),
        previous_version=record["from_version"],
        config_hash=str(record["to_config_hash"]),
        previous_config_hash=record["from_config_hash"],
        mode=str(record.get("mode", "normal")),
        effective_from=record["effective_from"],
        approval_mode=str(record["approval_mode"]),
        created=False,
    )


def _approval(*, approval_by: str, approval_note: str, actor: str, confirm: bool) -> str:
    if not approval_by.strip() or not actor.strip():
        raise PublishError("APPROVAL_REQUIRED", "发布人与审批人不能为空")
    if not approval_note.strip():
        raise PublishError("APPROVAL_REQUIRED", "必须填写审批理由")
    if approval_by == actor:
        if not confirm:
            raise PublishError(
                "APPROVAL_REQUIRED",
                "单人发布需二次确认（confirm=true）并填写理由",
                {"approval_mode": "degraded_single"},
            )
        return "degraded_single"
    return "dual"


def _lineage(
    *,
    snapshot: Snapshot,
    config: StrategyConfig,
    mode: str,
    now: datetime,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    lineage: dict[str, Any] = {
        "data_snapshot_date": snapshot.ref.data_snapshot_date.isoformat(),
        "factor_versions": dict(snapshot.ref.factor_versions),
        "params": {
            "weights": {fw.name: fw.weight for fw in config.factors},
            "selection": config.selection.model_dump(mode="json"),
        },
        "seed": int(snapshot.protocol.get("seed", 42)),
        "config_hash": config.config_hash,
        "created_at": now.isoformat(),
        "research": {
            "campaign_id": snapshot.campaign_id,
            "snapshot_id": snapshot.ref.snapshot_id,
            "content_hash": snapshot.ref.content_hash,
            "publish_mode": mode,
        },
    }
    if extra:
        lineage.update(dict(extra))
    return lineage


class _PublishRace(Exception):
    """并发发布同一快照：publish_record 已被先到的事务写入。"""


def publish(
    conn: Connection,
    *,
    snapshot_id: int,
    trial_id: int | None,
    approval_by: str,
    approval_note: str,
    actor: str,
    mode: Literal["normal", "rebase"] = "normal",
    confirm: bool = False,
    now: datetime | None = None,
    pipeline_start: time = DEFAULT_PIPELINE_START,
) -> PublishResult:
    """把快照/试验候选作为一个事务追加为线上版本。

    `BASELINE_CHANGED` 表示研究期间线上换版：`normal` 拒绝，`rebase` 把
    「快照基线 → 候选」的 diff 应用到当前 active 后发布。
    """
    if mode not in {"normal", "rebase"}:
        raise PublishError("INVALID_MODE", f"发布模式必须是 normal/rebase：{mode}")
    approval_mode = _approval(
        approval_by=approval_by, approval_note=approval_note, actor=actor, confirm=confirm
    )
    now = now or datetime.now()
    effective_from = next_effective_date(now, pipeline_start)

    snapshot = _load_snapshot(conn, snapshot_id)
    name, owner_id = _baseline_identity(conn, snapshot.ref.strategy_id)
    if snapshot.protocol.get("agent") is True:
        eligible = conn.execute(
            """SELECT 1 FROM research_metric m JOIN research_trial t USING(trial_id)
            JOIN research_campaign c ON c.campaign_id=t.campaign_id
            WHERE t.trial_id=%s AND t.snapshot_id=%s AND m.window_name='research'
            AND m.metrics->'promotion'->'eligible'='true'::jsonb AND m.verdict='ok'
            AND c.status IN ('converged','awaiting_review','completed')""",
            (trial_id, snapshot_id),
        ).fetchone()
        if not eligible or mode != "normal":
            raise PublishError(
                "INVALID_VALUE", "自动研究候选需通过独立窗口与模拟比较，并按原基线审批"
            )
    if trial_id is not None:
        candidate_raw, trial_hash, schema_version = _load_trial(
            conn, trial_id=trial_id, snapshot_id=snapshot_id
        )
        if str(candidate_raw.get("name", name)) != name:
            raise PublishError(
                "CONFIG_INVALID",
                f"候选配置名 {candidate_raw.get('name')} 与基线 {name} 不一致",
            )
        candidate = _load_config(candidate_raw, where="候选")
        if candidate.config_hash != trial_hash:
            raise PublishError(
                "CONFIG_HASH_MISMATCH",
                "试验记录的 resolved_config_hash 与配置内容不一致",
                {
                    "trial_id": trial_id,
                    "recorded_hash": trial_hash,
                    "actual_hash": candidate.config_hash,
                },
            )
        _check_artifacts(conn, trial_id)
    else:
        candidate = _load_config(snapshot.config, where="快照")
        schema_version = CURRENT_CONFIG_SCHEMA_VERSION

    candidate_hash = candidate.config_hash
    try:
        with conn.transaction():
            _lock_name(conn, name)
            existing = _find_publish(
                conn, snapshot_id=snapshot_id, to_config_hash=candidate_hash, mode=mode
            )
            if existing is not None:
                return _result_from_record(existing, name)
            active = _active_row(conn, name=name, owner_id=owner_id)
            snapshot_hash = canonical_config_hash(snapshot.config)
            if mode == "normal":
                if active.config_hash != snapshot_hash:
                    raise PublishError(
                        "BASELINE_CHANGED",
                        "线上配置在研究快照之后被改动，请重基或放弃发布",
                        {
                            "snapshot_config_hash": snapshot_hash,
                            "active_config_hash": active.config_hash,
                            "active_version": active.version,
                        },
                    )
                final_config = candidate
            else:
                if active.config_hash == snapshot_hash:
                    final_config = candidate
                else:
                    rebased = rebase_config(active.config, snapshot.config, candidate.to_dict())
                    final_config = _load_config(rebased, where="重基后")
            final_hash = final_config.config_hash
            existing = _find_publish(
                conn, snapshot_id=snapshot_id, to_config_hash=final_hash, mode=mode
            )
            if existing is not None:
                return _result_from_record(existing, name)
            _check_factor_state(
                conn,
                config=final_config.to_dict(),
                factor_versions=snapshot.ref.factor_versions,
            )
            _check_coverage(conn, snapshot, final_config)
            extra = (
                {
                    "rebase": {
                        "snapshot_config_hash": snapshot_hash,
                        "active_config_hash": active.config_hash,
                        "active_version": active.version,
                    }
                }
                if mode == "rebase" and final_config is not candidate
                else None
            )
            saved = bump_strategy_version(
                conn,
                active.strategy_id,
                final_config,
                _lineage(snapshot=snapshot, config=final_config, mode=mode, now=now, extra=extra),
                expected_config_hash=active.config_hash,
                status="active",
                origin=active.origin,
                last_editor="ai",
                source="ai",
                ai_campaign_id=snapshot.campaign_id,
                ai_trial_id=trial_id,
                config_schema_version=schema_version,
            )
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO publish_record
                      (snapshot_id, trial_id, strategy_id, from_version, to_version,
                       from_config_hash, to_config_hash, mode, approval_by, approval_note,
                       approval_mode, published_by, status, effective_from)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'published', %s)
                    ON CONFLICT (snapshot_id, to_config_hash, mode) DO NOTHING
                    RETURNING publish_id
                    """,
                    (
                        snapshot_id,
                        trial_id,
                        saved.strategy_id,
                        active.version,
                        saved.version,
                        active.config_hash,
                        final_hash,
                        mode,
                        approval_by,
                        approval_note,
                        approval_mode,
                        actor,
                        effective_from,
                    ),
                )
                row = cur.fetchone()
            if row is None:
                raise _PublishRace
            return _saved_to_result(
                saved,
                publish_id=int(row[0]),
                previous_version=active.version,
                previous_config_hash=active.config_hash,
                mode=mode,
                effective_from=effective_from,
                approval_mode=approval_mode,
                created=True,
            )
    except _PublishRace:
        existing = _find_publish(
            conn, snapshot_id=snapshot_id, to_config_hash=candidate_hash, mode=mode
        )
        if existing is None:
            raise PublishError(
                "PUBLISH_RACE",
                "并发发布冲突，但无法回读已发布版本",
                {"snapshot_id": snapshot_id, "mode": mode},
            ) from None
        return _result_from_record(existing, name)


def rollback(
    conn: Connection,
    *,
    name: str,
    owner_id: int | None,
    to_version: int,
    actor: str,
    reason: str,
    approval_by: str | None = None,
    confirm: bool = False,
    now: datetime | None = None,
    pipeline_start: time = DEFAULT_PIPELINE_START,
) -> PublishResult:
    """把历史版本内容再发一次（不回删），免发布门禁但照样审计。"""
    if not reason.strip():
        raise PublishError("APPROVAL_REQUIRED", "回滚必须填写理由")
    approval_by = approval_by or actor
    approval_mode = _approval(
        approval_by=approval_by, approval_note=reason, actor=actor, confirm=confirm
    )
    now = now or datetime.now()
    effective_from = next_effective_date(now, pipeline_start)
    target = get_strategy_by_name(conn, name, to_version, owner=owner_id)
    if target is None:
        raise PublishError(
            "ROLLBACK_TARGET_NOT_FOUND",
            f"找不到 {name} v{to_version}",
            {"name": name, "version": to_version, "owner_id": owner_id},
        )
    config = _load_config(target.config.to_dict(), where="回滚目标")
    target_hash = config.config_hash
    with conn.transaction():
        _lock_name(conn, name)
        active = _active_row(conn, name=name, owner_id=owner_id)
        existing = _find_rollback(conn, name=name, owner_id=owner_id, to_config_hash=target_hash)
        if existing is not None and active.config_hash == target_hash:
            return _result_from_record(existing, name)
        if active.config_hash == target_hash:
            raise PublishError(
                "ROLLBACK_NOOP",
                "线上已经是该版本内容，无需回滚",
                {"name": name, "version": active.version, "config_hash": target_hash},
            )
        lineage = dict(target.lineage)
        lineage["config_hash"] = target_hash
        lineage["created_at"] = now.isoformat()
        lineage["rollback_from"] = active.version
        lineage["rollback_to"] = to_version
        with conn.cursor() as cur:
            cur.execute(
                "SELECT origin, config_schema_version FROM strategy_config WHERE strategy_id = %s",
                (target.strategy_id,),
            )
            target_row = cur.fetchone()
        target_origin = str(target_row[0]) if target_row else "manual"
        target_schema = int(target_row[1] or CURRENT_CONFIG_SCHEMA_VERSION) if target_row else 1
        research = lineage.get("research")
        campaign_id = research.get("campaign_id") if isinstance(research, Mapping) else None
        saved = bump_strategy_version(
            conn,
            active.strategy_id,
            config,
            lineage,
            expected_config_hash=active.config_hash,
            status="active",
            origin=target_origin,
            last_editor="manual",
            source="manual",
            ai_campaign_id=int(campaign_id) if campaign_id is not None else None,
            ai_trial_id=None,
            config_schema_version=target_schema,
        )
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO publish_record
                  (snapshot_id, trial_id, strategy_id, from_version, to_version,
                   from_config_hash, to_config_hash, mode, approval_by, approval_note,
                   approval_mode, published_by, status, effective_from)
                VALUES (NULL, NULL, %s, %s, %s, %s, %s, 'rollback', %s, %s, %s, %s,
                        'published', %s)
                RETURNING publish_id
                """,
                (
                    saved.strategy_id,
                    active.version,
                    saved.version,
                    active.config_hash,
                    target_hash,
                    approval_by,
                    reason,
                    approval_mode,
                    actor,
                    effective_from,
                ),
            )
            record = cur.fetchone()
            if record is None:
                raise PublishError("ROLLBACK_FAILED", "回滚记录写入失败")
            publish_id = int(record[0])
    return _saved_to_result(
        saved,
        publish_id=publish_id,
        previous_version=active.version,
        previous_config_hash=active.config_hash,
        mode="rollback",
        effective_from=effective_from,
        approval_mode=approval_mode,
        created=True,
    )


def _find_rollback(
    conn: Connection, *, name: str, owner_id: int | None, to_config_hash: str
) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pr.publish_id, pr.strategy_id, pr.to_version, pr.from_version, "
            "pr.to_config_hash, pr.from_config_hash, pr.effective_from, pr.approval_mode, "
            "pr.status "
            "FROM publish_record pr JOIN strategy_config sc ON sc.strategy_id = pr.strategy_id "
            "WHERE pr.mode = 'rollback' AND sc.name = %s "
            "AND sc.owner_id IS NOT DISTINCT FROM %s AND pr.to_config_hash = %s "
            "ORDER BY pr.publish_id DESC LIMIT 1",
            (name, owner_id, to_config_hash),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "publish_id": int(row[0]),
        "strategy_id": int(row[1]),
        "to_version": int(row[2]),
        "from_version": int(row[3]) if row[3] is not None else None,
        "to_config_hash": str(row[4]),
        "from_config_hash": str(row[5]) if row[5] is not None else None,
        "effective_from": row[6],
        "approval_mode": str(row[7]),
        "status": str(row[8]),
    }


def resolve_effective_version(
    conn: Connection, *, name: str, owner_id: int | None, as_of: date
) -> int:
    """按 `effective_from` 解析某日应使用的版本号。"""
    return resolve_effective_config(conn, name=name, owner_id=owner_id, as_of=as_of).version


def resolve_effective_config(
    conn: Connection, *, name: str, owner_id: int | None, as_of: date
) -> StoredStrategy:
    """下单解析入口：`effective_from` 之前仍返回旧配置。"""
    active = active_strategy(conn, name, owner_id)
    if active is None:
        raise PublishError(
            "BASELINE_NOT_FOUND",
            f"策略 {name} 没有可解析版本",
            {"name": name, "owner_id": owner_id},
        )
    try:
        return effective_strategies(conn, [active], as_of)[0]
    except ValueError as exc:
        raise PublishError(
            "STRATEGY_NOT_FOUND", str(exc), {"name": name, "owner_id": owner_id}
        ) from exc
