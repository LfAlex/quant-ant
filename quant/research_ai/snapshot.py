"""研究快照：把线上策略、因子版本、指纹区间与协议冻结成只读引用。

快照按内容哈希幂等；旧快照不随线上换版变化。锁箱窗数据不进入快照，
数据截止日必须早于锁箱起点。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.backtest.market_rules import RuleSetMissing, load_rule_book
from quant.data.fingerprint import FINGERPRINT_SCOPES, FingerprintGapError, fingerprint_range
from quant.research_ai.protocol import SnapshotError, normalize_protocol
from quant.strategy.config import StrategyConfig, StrategyConfigError


@dataclass(frozen=True)
class SnapshotRef:
    snapshot_id: int
    strategy_id: int
    strategy_version: int
    config_hash: str
    factor_versions: dict[str, int]
    data_snapshot_date: date
    data_fingerprint: str
    rule_set_hash: str
    protocol_hash: str
    content_hash: str


@dataclass(frozen=True)
class Snapshot:
    ref: SnapshotRef
    campaign_id: int | None
    config: dict[str, Any]
    protocol: dict[str, Any]
    created_by: str
    created_at: datetime | None


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if item is not None
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        rounded = round(value, 6)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, Decimal):
        rounded = round(float(value), 6)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def canonical_hash(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(
        _canonical_value(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _last_open_day(conn: Connection, cutoff: date) -> date | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date <= %s",
            (cutoff,),
        )
        row = cur.fetchone()
    return row[0] if row else None


def _baseline_row(
    conn: Connection,
    *,
    strategy_name: str,
    owner_id: int | None,
) -> tuple[int, int, dict[str, Any], dict[str, Any], str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, version, config, lineage FROM strategy_config "
            "WHERE name = %s AND owner_id IS NOT DISTINCT FROM %s AND status = 'active'",
            (strategy_name, owner_id),
        )
        rows = cur.fetchall()
    if not rows:
        raise SnapshotError(
            "BASELINE_NOT_FOUND",
            f"找不到 active 基线：{strategy_name}",
            {"strategy_name": strategy_name, "owner_id": owner_id},
        )
    if len(rows) > 1:
        raise SnapshotError(
            "BASELINE_AMBIGUOUS",
            f"策略 {strategy_name} 存在多个 active 版本",
            {"strategy_name": strategy_name, "strategy_ids": [row[0] for row in rows]},
        )
    strategy_id, version, config, lineage = rows[0]
    config_hash = str((lineage or {}).get("config_hash") or "")
    if not config_hash:
        try:
            config_hash = StrategyConfig.from_dict(config).config_hash
        except StrategyConfigError as exc:
            raise SnapshotError(
                "CONFIG_INVALID",
                f"策略配置无法规范化：{exc}",
                {"strategy_id": strategy_id},
            ) from exc
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE strategy_config "
                "SET lineage = jsonb_set(COALESCE(lineage, '{}'::jsonb), "
                "'{config_hash}', to_jsonb(%s::text), true) "
                "WHERE strategy_id = %s",
                (config_hash, strategy_id),
            )
    return int(strategy_id), int(version), dict(config), dict(lineage or {}), config_hash


def _factor_versions(
    conn: Connection, config: Mapping[str, Any]
) -> tuple[dict[str, int], list[str]]:
    names = sorted(
        {
            str(item.get("name"))
            for item in config.get("factors") or []
            if isinstance(item, Mapping) and item.get("name")
        }
    )
    if not names:
        raise SnapshotError("CONFIG_INVALID", "策略配置没有可绑定的因子", {"field": "factors"})
    with conn.cursor() as cur:
        cur.execute("SELECT name, version FROM factor_registry WHERE name = ANY(%s)", (names,))
        found = {str(name): int(version) for name, version in cur.fetchall()}
    missing = [name for name in names if name not in found]
    if missing:
        raise SnapshotError(
            "FACTOR_NOT_FOUND",
            f"因子未注册：{', '.join(missing)}",
            {"missing": missing},
        )
    return {name: found[name] for name in names}, missing


def _data_fingerprint(
    conn: Connection,
    *,
    start: date,
    snapshot_date: date,
) -> str:
    payload: list[dict[str, Any]] = []
    missing_items: list[dict[str, Any]] = []
    for scope in FINGERPRINT_SCOPES:
        try:
            records = fingerprint_range(conn, scope, start, snapshot_date)
        except FingerprintGapError as exc:
            missing_items.append(
                {
                    "scope": scope,
                    "count": len(exc.missing),
                    "missing": [day.isoformat() for day in exc.missing[:20]],
                }
            )
            continue
        payload.append(
            {
                "scope": scope,
                "days": [
                    {"date": item["fingerprint_date"].isoformat(), "hash": item["content_hash"]}
                    for item in records
                ],
            }
        )
    if missing_items:
        raise SnapshotError(
            "FINGERPRINT_INCOMPLETE",
            "研究区间存在缺失的数据指纹",
            {"start": start.isoformat(), "end": snapshot_date.isoformat(), "items": missing_items},
        )
    return canonical_hash({"scopes": payload})


def verify_inputs(conn: Connection, trial: Mapping[str, Any]) -> None:
    """Refuse comparison if the recorded inputs changed between research rounds."""
    versions, _ = _factor_versions(conn, trial["baseline"])
    if versions != trial["factor_versions"] or load_rule_book(conn).hash != trial["rule_set_hash"]:
        raise SnapshotError("BASELINE_CHANGED", "因子版本或交易规则已更新")
    fingerprint = _data_fingerprint(
        conn,
        start=date.fromisoformat(trial["protocol"]["research_window"][0]),
        snapshot_date=trial["data_snapshot_date"],
    )
    if fingerprint != trial["data_fingerprint"]:
        raise SnapshotError("BASELINE_CHANGED", "数据指纹与研究快照不一致")


def create_snapshot(
    conn: Connection,
    *,
    campaign_id: int,
    strategy_name: str,
    owner_id: int | None,
    protocol: Mapping[str, Any],
    created_by: str,
) -> SnapshotRef:
    """创建（或复用）内容相同的只读快照。"""
    normalized, windows = normalize_protocol(protocol)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.base_strategy_id, base.name FROM research_campaign c "
            "LEFT JOIN strategy_config base ON base.strategy_id = c.base_strategy_id "
            "WHERE c.campaign_id = %s",
            (campaign_id,),
        )
        campaign = cur.fetchone()
    if campaign is None:
        raise SnapshotError(
            "CAMPAIGN_NOT_FOUND", f"研究项目不存在：{campaign_id}", {"campaign_id": campaign_id}
        )
    base_strategy_id, base_name = campaign
    if base_name is not None and str(base_name) != strategy_name:
        raise SnapshotError(
            "BASELINE_FORBIDDEN",
            "策略不在该项目基线内",
            {"campaign_id": campaign_id, "base_strategy_id": base_strategy_id},
        )

    strategy_id, version, config, _lineage, config_hash = _baseline_row(
        conn, strategy_name=strategy_name, owner_id=owner_id
    )
    factor_versions, _ = _factor_versions(conn, config)

    cutoff = date.today()
    snapshot_date = _last_open_day(conn, cutoff)
    required_end = _last_open_day(conn, windows.evaluation_end)
    if (
        snapshot_date is None
        or snapshot_date < windows.research_start
        or required_end is None
        or snapshot_date < required_end
    ):
        raise SnapshotError(
            "FINGERPRINT_INCOMPLETE",
            "研究区间内数据不完整，无法冻结快照",
            {
                "research_window": normalized["research_window"],
                "select_window": normalized["select_window"],
                "data_snapshot_date": snapshot_date.isoformat() if snapshot_date else None,
            },
        )
    if windows.lockbox_start is not None and snapshot_date >= windows.lockbox_start:
        raise SnapshotError(
            "LOCKBOX_OVERLAP",
            "数据截止日覆盖锁箱窗起点，快照会泄露锁箱数据",
            {
                "data_snapshot_date": snapshot_date.isoformat(),
                "lockbox_start": windows.lockbox_start.isoformat(),
            },
        )

    data_fingerprint = _data_fingerprint(
        conn, start=windows.research_start, snapshot_date=snapshot_date
    )
    try:
        rule_set_hash = load_rule_book(conn).hash
    except RuleSetMissing as exc:
        raise SnapshotError("RULE_SET_MISSING", str(exc)) from exc

    protocol_hash = canonical_hash(normalized)
    content_hash = canonical_hash(
        {
            "campaign_id": campaign_id,
            "strategy_id": strategy_id,
            "strategy_version": version,
            "config_hash": config_hash,
            "factor_versions": factor_versions,
            "data_snapshot_date": snapshot_date.isoformat(),
            "data_fingerprint": data_fingerprint,
            "rule_set_hash": rule_set_hash,
            "protocol_hash": protocol_hash,
        }
    )

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_snapshot
              (campaign_id, strategy_id, strategy_version, config_hash, config,
               factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash,
               protocol, protocol_hash, content_hash, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING snapshot_id
            """,
            (
                campaign_id,
                strategy_id,
                version,
                config_hash,
                Jsonb(config),
                Jsonb(factor_versions),
                snapshot_date,
                data_fingerprint,
                rule_set_hash,
                Jsonb(normalized),
                protocol_hash,
                content_hash,
                created_by,
            ),
        )
        inserted = cur.fetchone()
        if inserted is None:
            cur.execute(
                "SELECT snapshot_id FROM research_snapshot WHERE content_hash = %s",
                (content_hash,),
            )
            row = cur.fetchone()
            if row is None:
                raise SnapshotError(
                    "SNAPSHOT_CONFLICT",
                    "快照写入冲突且无法回读",
                    {"content_hash": content_hash},
                )
            snapshot_id = int(row[0])
        else:
            snapshot_id = int(inserted[0])

    return SnapshotRef(
        snapshot_id=snapshot_id,
        strategy_id=strategy_id,
        strategy_version=version,
        config_hash=config_hash,
        factor_versions=factor_versions,
        data_snapshot_date=snapshot_date,
        data_fingerprint=data_fingerprint,
        rule_set_hash=rule_set_hash,
        protocol_hash=protocol_hash,
        content_hash=content_hash,
    )


def get_snapshot(conn: Connection, snapshot_id: int) -> Snapshot:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT snapshot_id, campaign_id, strategy_id, strategy_version, config_hash, "
            "factor_versions, data_snapshot_date, data_fingerprint, rule_set_hash, "
            "protocol_hash, content_hash, config, protocol, created_by, created_at "
            "FROM research_snapshot WHERE snapshot_id = %s",
            (snapshot_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise SnapshotError(
            "SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id}", {"snapshot_id": snapshot_id}
        )
    ref = SnapshotRef(
        snapshot_id=int(row[0]),
        strategy_id=int(row[2]),
        strategy_version=int(row[3]),
        config_hash=str(row[4]),
        factor_versions={str(k): int(v) for k, v in dict(row[5]).items()},
        data_snapshot_date=row[6],
        data_fingerprint=str(row[7]),
        rule_set_hash=str(row[8]),
        protocol_hash=str(row[9]),
        content_hash=str(row[10]),
    )
    return Snapshot(
        ref=ref,
        campaign_id=int(row[1]) if row[1] is not None else None,
        config=dict(row[11]),
        protocol=dict(row[12]),
        created_by=str(row[13]),
        created_at=row[14],
    )


def get_snapshot_by_content(conn: Connection, content_hash: str) -> Snapshot | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT snapshot_id FROM research_snapshot WHERE content_hash = %s", (content_hash,)
        )
        row = cur.fetchone()
    return None if row is None else get_snapshot(conn, int(row[0]))
