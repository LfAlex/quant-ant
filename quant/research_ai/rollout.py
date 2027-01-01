"""Owner-scoped factor lineage rollouts with append-only strategy versions."""

from datetime import date
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from quant.core.config import get_settings
from quant.core.jsonutil import jsonable
from quant.factor.values import BackfillIncomplete, require_full_coverage
from quant.research_ai.publish import (
    PublishError,
    _active_row,
    _check_factor_state,
    _config_factor_names,
    _lock_name,
    bump_strategy_version,
    canonical_config_hash,
)
from quant.research_ai.rollout_review import manifest_stamp, review


def policy():
    settings = get_settings()
    if not settings.research_ai_enabled or not settings.rollout_enabled:
        raise PublishError("ROLLOUT_DISABLED", "因子升级开关关闭")
    return settings


def gate(conn: Connection, factor: str, version: int, config: dict, versions: dict) -> str | None:
    row = conn.execute(
        """SELECT r.pinned, v.status, v.known_defect FROM factor_registry r
        JOIN factor_version v ON r.name=v.factor_name
        WHERE r.name=%s AND v.version=%s FOR SHARE""",
        (factor, version),
    ).fetchone()
    if not row or row[0] or row[1] != "active" or row[2]:
        return "FACTOR_STATE_CHANGED"
    backtest = config.get("backtest") or {}
    if not backtest.get("start") or not backtest.get("end"):
        return "PROTOCOL_MISSING"
    try:
        _check_factor_state(conn, config=config, factor_versions={**versions, factor: version})
        report = require_full_coverage(
            conn,
            factor_name=factor,
            version=version,
            protocol_start=date.fromisoformat(backtest["start"]),
            protocol_end=date.fromisoformat(backtest["end"]),
        )
    except (BackfillIncomplete, PublishError) as exc:
        return exc.code
    return None if report.expected_days else "CALENDAR_EMPTY"


def preview(
    conn: Connection,
    *,
    factor: str,
    source: int,
    target: int,
    actor: str,
    owner: int | None,
    mode: str = "partial",
    cross_owner: bool = False,
) -> dict:
    settings = policy()
    if mode not in {"partial", "all_or_nothing"} or source >= target or source < 1:
        raise PublishError("ROLLOUT_INVALID", "版本或模式无效")
    if mode == "all_or_nothing" and not settings.rollout_allow_atomic:
        raise PublishError("ROLLOUT_DISABLED", "未开启整批提交")
    if cross_owner and (owner is not None or not settings.rollout_include_cross_owner):
        raise PublishError("ROLLOUT_FORBIDDEN", "禁止跨用户升级")
    scope: dict[str, Any] = {"owner": owner, "excluded": [], "implicit": []}
    items = []
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        registry = conn.execute(
            "SELECT pinned FROM factor_registry WHERE name=%s", (factor,)
        ).fetchone()
        if not registry:
            raise PublishError("FACTOR_NOT_FOUND", factor)
        cur.execute("""SELECT strategy_id,name,owner_id,config,lineage,version
          FROM strategy_config WHERE status='active' ORDER BY name""")
        for row in cur.fetchall():
            lineage = row["lineage"] or {}
            versions = lineage.get("factor_versions") or {}
            if factor not in _config_factor_names(row["config"]):
                continue
            if row["owner_id"] != owner and not cross_owner:
                scope["excluded"].append({"reason": "CROSS_OWNER"})
                continue
            if registry[0] or factor in (lineage.get("pinned_factors") or []):
                scope["excluded"].append({"name": row["name"], "reason": "PINNED"})
                continue
            if factor not in versions:
                scope["implicit"].append(row["name"])
                continue
            if versions[factor] != source:
                scope["excluded"].append({"name": row["name"], "reason": "VERSION_MISMATCH"})
                continue
            items.append(row)
        if len(items) > settings.rollout_max_targets:
            raise PublishError("ROLLOUT_LIMIT", "超过单批上限")
        cur.execute(
            """INSERT INTO factor_rollout(factor_name,from_version,to_version,mode,
            scope,include_cross_owner,triggered_by,n_target) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING rollout_id""",
            (factor, source, target, mode, Jsonb(scope), cross_owner, actor, len(items)),
        )
        batch = cur.fetchone()
        assert batch
        batch_id = batch["rollout_id"]
        passed = 0
        for row in items:
            versions = row["lineage"]["factor_versions"]
            reason = gate(conn, factor, target, row["config"], versions)
            evidence = {
                "owner": row["owner_id"],
                "hash": canonical_config_hash(row["config"]),
                "lineage": row["lineage"],
                "version": row["version"],
            }
            if not reason:
                bt = row["config"]["backtest"]
                evidence["manifest"] = manifest_stamp(
                    conn,
                    versions,
                    factor,
                    target,
                    date.fromisoformat(bt["start"]),
                    date.fromisoformat(bt["end"]),
                )
                try:
                    with conn.transaction():
                        result = review(conn, row["config"], versions, factor, target)
                    evidence["review"] = jsonable(result)
                    reason = result["reason"]
                except (ValueError, OSError, RuntimeError) as exc:
                    reason = "ROLLOUT_REVIEW_FAILED"
                    evidence["review"] = {"reason": reason, "detail": str(exc)[:300]}
            passed += int(reason is None)
            cur.execute(
                """INSERT INTO factor_rollout_item(rollout_id,strategy_id,strategy_name,
                from_version,gate_result,status,skip_reason) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    batch_id,
                    row["strategy_id"],
                    row["name"],
                    source,
                    Jsonb(evidence),
                    "preview_failed" if reason else "preview_ok",
                    reason,
                ),
            )
        cur.execute(
            "UPDATE factor_rollout SET status='ready',n_ok=%s WHERE rollout_id=%s",
            (passed, batch_id),
        )
        return detail(conn, batch_id, actor, owner)


def detail(
    conn: Connection, batch_id: int, actor: str, owner: int | None, *, lock: bool = False
) -> dict:
    policy()
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT * FROM factor_rollout WHERE rollout_id=%s AND triggered_by=%s"
            + (" FOR UPDATE" if lock else ""),
            (batch_id, actor),
        )
        batch = cur.fetchone()
        if not batch or batch["scope"]["owner"] != owner:
            raise PublishError("ROLLOUT_NOT_FOUND", "未找到当前用户的升级批次")
        cur.execute(
            "SELECT * FROM factor_rollout_item WHERE rollout_id=%s ORDER BY strategy_name",
            (batch_id,),
        )
        batch["items"] = cur.fetchall()
        return batch


def action(
    conn: Connection,
    batch_id: int,
    actor: str,
    owner: int | None,
    operation: str,
    *,
    note: str = "",
    confirm: bool = False,
) -> dict:
    settings = policy()
    with conn.transaction():
        batch = detail(conn, batch_id, actor, owner, lock=True)
        undo = operation == "rollback"
        allowed = {"committed", "partially_committed"} if undo else {"ready"}
        if batch["status"] not in allowed or operation not in {"approvals", "commit", "rollback"}:
            raise PublishError("ROLLOUT_STATUS", "当前状态不允许该操作")
        if not confirm:
            raise PublishError("APPROVAL_REQUIRED", "请确认操作")
        if operation == "approvals":
            if not note.strip():
                raise PublishError("APPROVAL_REQUIRED", "请填写审批理由")
            conn.execute(
                "UPDATE factor_rollout SET approval_by=%s,approval_note=%s WHERE rollout_id=%s",
                (actor, note.strip(), batch_id),
            )
            return detail(conn, batch_id, actor, owner)
        atomic = batch["mode"] == "all_or_nothing"
        if not batch["approval_by"] or not batch["n_ok"]:
            raise PublishError("APPROVAL_REQUIRED", "需审批且至少一项通过")
        if not undo and (
            batch["n_target"] > settings.rollout_max_targets
            or (atomic and not settings.rollout_allow_atomic)
            or (batch["include_cross_owner"] and not settings.rollout_include_cross_owner)
        ):
            raise PublishError("ROLLOUT_DISABLED", "批次超出当前许可")
        factor = batch["factor_name"]
        target = batch["from_version"] if undo else batch["to_version"]
        skipped = 0
        for item in batch["items"]:
            if undo and item["status"] != "committed":
                continue
            evidence = item["gate_result"]
            name = item["strategy_name"]
            reason = item["skip_reason"]
            if not reason:
                _lock_name(conn, name)
                active = _active_row(conn, name=name, owner_id=evidence["owner"])
                expected = evidence["lineage"] if not undo else evidence["committed_lineage"]
                expected_id = evidence["committed_id"] if undo else item["strategy_id"]
                if (
                    active.strategy_id != expected_id
                    or active.config_hash != evidence["hash"]
                    or active.lineage != expected
                ):
                    raise PublishError("ROLLOUT_ITEM_STALE", name)
                versions = active.lineage["factor_versions"]
                if not undo:
                    reason = gate(conn, factor, target, active.config, versions)
                    if not reason:
                        bt = active.config["backtest"]
                        stamp = manifest_stamp(
                            conn,
                            versions,
                            factor,
                            target,
                            date.fromisoformat(bt["start"]),
                            date.fromisoformat(bt["end"]),
                        )
                        if stamp != evidence.get("manifest") or not evidence.get("review"):
                            reason = "ROLLOUT_REVIEW_STALE"
            if reason:
                if atomic or undo:
                    raise PublishError(reason, name)
                skipped += 1
                conn.execute(
                    "UPDATE factor_rollout_item SET status='skipped',skip_reason=%s "
                    "WHERE item_id=%s",
                    (reason, item["item_id"]),
                )
                continue
            lineage = {**active.lineage, "factor_versions": {**versions, factor: target}}
            if undo:
                _check_factor_state(
                    conn, config=active.config, factor_versions=lineage["factor_versions"]
                )
            saved = bump_strategy_version(
                conn,
                active.strategy_id,
                active.config,
                lineage,
                expected_config_hash=active.config_hash,
                origin=active.origin,
                ai_campaign_id=active.ai_campaign_id,
                ai_trial_id=active.ai_trial_id,
            )
            if not undo:
                evidence["committed_id"] = saved.strategy_id
                evidence["committed_lineage"] = _active_row(
                    conn, name=name, owner_id=active.owner_id
                ).lineage
            conn.execute(
                """UPDATE factor_rollout_item SET status=%s,gate_result=%s,
                to_strategy_version=COALESCE(to_strategy_version,%s),stale_research=true
                WHERE item_id=%s""",
                (
                    "rolled_back" if undo else "committed",
                    Jsonb(evidence),
                    saved.version,
                    item["item_id"],
                ),
            )
        if undo:
            conn.execute(
                "UPDATE factor_rollout SET status='rolled_back' WHERE rollout_id=%s", (batch_id,)
            )
        else:
            status = "partially_committed" if skipped else "committed"
            if skipped == batch["n_target"]:
                status = "failed"
            conn.execute(
                """UPDATE factor_rollout SET status=%s,n_skipped=%s,n_ok=n_target-%s,
                         committed_at=now() WHERE rollout_id=%s""",
                (status, skipped, skipped, batch_id),
            )
        return detail(conn, batch_id, actor, owner)
