"""strategy_config / strategy_signal 表读写：保存、版本化、克隆、血缘、榜单落库。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, LiteralString

from psycopg.connection import Connection

from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.engine import Signal
from quant.strategy.feasibility import FeasibilityGate, require_feasible

VALID_STATUSES = ("draft", "active", "retired")
VALID_SOURCES = ("manual", "ai", "system")

# 读取时表示「不按归属过滤」（超管、系统任务、脚本）；普通用户传自己的 user_id。
ANY_OWNER: Any = object()

_COLUMNS = (
    "strategy_id, name, version, config, lineage, status, owner_id, created_at, "
    "origin, last_editor, ai_campaign_id, ai_trial_id"
)


@dataclass
class StoredStrategy:
    """strategy_config 行。"""

    strategy_id: int
    name: str
    version: int
    config: StrategyConfig
    lineage: dict[str, Any]
    status: str
    owner_id: int | None = None
    created_at: datetime | None = None
    origin: str = "manual"
    last_editor: str = "manual"
    ai_campaign_id: int | None = None
    ai_trial_id: int | None = None


def _owner_condition(
    owner: Any, *, conjunction: LiteralString = "WHERE"
) -> tuple[LiteralString, tuple[Any, ...]]:
    if owner is ANY_OWNER:
        return "", ()
    return (
        f" {conjunction} owner_id IS NOT DISTINCT FROM %s",
        (owner,),
    )


def save_strategy_config(
    conn: Connection,
    config: StrategyConfig,
    *,
    data_snapshot_date: date | None = None,
    factor_versions: Mapping[str, int] | None = None,
    seed: int = 42,
    status: str = "active",
    extra_lineage: Mapping[str, Any] | None = None,
    owner_id: int | None = None,
    source: str = "manual",
) -> SavedStrategy:
    """保存配置；同配置幂等返回，变更则版本自增。

    血缘记录：{数据快照日、因子版本、权重/组合参数、种子、配置哈希}。
    `origin`/`last_editor` 由本函数按版本链与 `source` 决定，调用方（含 AI）
    不能直接写入；已有版本链的 `origin` 始终继承最新版本。`source='system'`
    表示级联（只改因子版本），`origin` 与 `ai_*` 继承旧版本、`last_editor='system'`。
    """
    _check_status(status)
    if source not in VALID_SOURCES:
        raise ValueError(f"source 必须是 {'/'.join(VALID_SOURCES)}：{source}")
    snapshot = data_snapshot_date or date.today()
    config_dict = config.to_dict()

    lineage: dict[str, Any] = {
        "data_snapshot_date": snapshot.isoformat(),
        "factor_versions": dict(factor_versions or {}),
        "params": {
            "weights": {fw.name: fw.weight for fw in config.factors},
            "selection": config.selection.model_dump(mode="json"),
        },
        "seed": seed,
        "config_hash": config.config_hash,
        "created_at": datetime.now().isoformat(),
    }
    if extra_lineage:
        lineage.update(dict(extra_lineage))
    lineage_json = json.dumps(lineage, ensure_ascii=False, default=str)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, version, config, origin, ai_campaign_id, ai_trial_id "
            "FROM strategy_config "
            "WHERE name = %s AND owner_id IS NOT DISTINCT FROM %s "
            "ORDER BY version DESC LIMIT 1",
            (config.name, owner_id),
        )
        row = cur.fetchone()

        if row is not None:
            existing_id, existing_version, existing_config = row[0], row[1], _as_json(row[2])
            if existing_config == config_dict:
                cur.execute(
                    "UPDATE strategy_config SET lineage = %s WHERE strategy_id = %s",
                    (lineage_json, existing_id),
                )
                return SavedStrategy(
                    strategy_id=existing_id,
                    name=config.name,
                    version=existing_version,
                    config_hash=config.config_hash,
                    created=False,
                )
            version = existing_version + 1
            origin = str(row[3] or "manual")
            inherited_ai = source == "system"
            ai_campaign_id = row[4] if inherited_ai else None
            ai_trial_id = row[5] if inherited_ai else None
        else:
            version = 1
            origin = "ai" if source == "ai" else "manual"
            ai_campaign_id = None
            ai_trial_id = None
        last_editor = source if source in {"ai", "system"} else "manual"

        # 同名只能有一个 active：先退休旧版本再插入，避免唯一部分索引冲突，
        # 也避免「新版本已生效、旧版本还 active」导致下游各取不同版本。
        if status == "active":
            cur.execute(
                "UPDATE strategy_config SET status = 'retired' "
                "WHERE name = %s AND status = 'active' AND owner_id IS NOT DISTINCT FROM %s",
                (config.name, owner_id),
            )

        cur.execute(
            """
            INSERT INTO strategy_config
              (name, version, config, lineage, status, owner_id,
               origin, last_editor, source, ai_campaign_id, ai_trial_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING strategy_id
            """,
            (
                config.name,
                version,
                json.dumps(config_dict, ensure_ascii=False),
                lineage_json,
                status,
                owner_id,
                origin,
                last_editor,
                source,
                ai_campaign_id,
                ai_trial_id,
            ),
        )
        inserted = cur.fetchone()
        strategy_id = inserted[0] if inserted else -1

    return SavedStrategy(
        strategy_id=strategy_id,
        name=config.name,
        version=version,
        config_hash=config.config_hash,
        created=True,
    )


def get_strategy(conn: Connection, strategy_id: int) -> StoredStrategy | None:
    """按 id 读取策略（含配置与血缘）。"""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM strategy_config WHERE strategy_id = %s",
            (strategy_id,),
        )
        row = cur.fetchone()
    return _row_to_stored(row) if row else None


def get_strategy_by_name(
    conn: Connection,
    name: str,
    version: int | None = None,
    *,
    owner: Any = ANY_OWNER,
) -> StoredStrategy | None:
    """按名称读取策略；version=None 取最新版本；owner 缺省不按归属过滤。"""
    owner_sql, owner_params = _owner_condition(owner, conjunction="AND")
    with conn.cursor() as cur:
        if version is None:
            cur.execute(
                f"SELECT {_COLUMNS} FROM strategy_config "
                f"WHERE name = %s{owner_sql} ORDER BY version DESC LIMIT 1",
                (name, *owner_params),
            )
        else:
            cur.execute(
                f"SELECT {_COLUMNS} FROM strategy_config "
                f"WHERE name = %s AND version = %s{owner_sql}",
                (name, version, *owner_params),
            )
        row = cur.fetchone()
    return _row_to_stored(row) if row else None


def list_strategies(
    conn: Connection,
    status: str | None = None,
    *,
    owner: Any = ANY_OWNER,
) -> list[StoredStrategy]:
    """列出策略（同名多版本按版本倒序）；owner 缺省不按归属过滤。"""
    if status is not None:
        _check_status(status)
    owner_sql, owner_params = _owner_condition(owner)
    with conn.cursor() as cur:
        if status is None:
            cur.execute(
                f"SELECT {_COLUMNS} FROM strategy_config{owner_sql} ORDER BY name, version DESC",
                owner_params,
            )
        else:
            extra_sql, extra_params = _owner_condition(owner, conjunction="AND")
            cur.execute(
                f"SELECT {_COLUMNS} FROM strategy_config "
                f"WHERE status = %s{extra_sql} ORDER BY name, version DESC",
                (status, *extra_params),
            )
        rows = cur.fetchall()
    return [_row_to_stored(row) for row in rows]


def active_strategy(conn: Connection, name: str, owner: int | None) -> StoredStrategy | None:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM strategy_config WHERE name = %s "
            "AND owner_id IS NOT DISTINCT FROM %s AND status = 'active' "
            "ORDER BY version DESC LIMIT 1",
            (name, owner),
        )
        row = cur.fetchone()
    return _row_to_stored(row) if row else None


def effective_strategies(
    conn: Connection, active: list[StoredStrategy], as_of: date
) -> list[StoredStrategy]:
    """沿尚未生效的发布或回滚记录回溯，遇到手工版本即停止。"""
    names = [item.name for item in active if item.version > 1]
    if not names:
        return active
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT sc.name, sc.owner_id, pr.to_version, pr.from_version
            FROM publish_record pr JOIN strategy_config sc USING (strategy_id)
            WHERE sc.name = ANY(%s) AND pr.status = 'published'
              AND pr.effective_from > %s AND pr.from_version IS NOT NULL
            """,
            (names, as_of),
        )
        pending = {(name, owner, version): previous for name, owner, version, previous in cur}
    result = []
    for item in active:
        version = item.version
        while (previous := pending.get((item.name, item.owner_id, version))) is not None:
            if previous >= version:
                raise ValueError(f"策略 {item.name} v{version} 发布版本链异常")
            version = previous
        if version == item.version:
            result.append(item)
            continue
        stored = get_strategy_by_name(conn, item.name, version, owner=item.owner_id)
        if stored is None:
            raise ValueError(f"找不到生效策略 {item.name} v{version}")
        result.append(stored)
    return result


def clone_strategy(
    conn: Connection,
    strategy_id: int,
    new_name: str,
    *,
    status: str = "draft",
) -> SavedStrategy:
    """克隆为同配置的新策略（版本从 1 开始）。"""
    source = get_strategy(conn, strategy_id)
    if source is None:
        raise ValueError(f"策略 {strategy_id} 不存在")

    data = source.config.to_dict()
    data["name"] = new_name
    clone = StrategyConfig.from_dict(data, known_factors=_config_factor_names(data))
    return save_strategy_config(
        conn,
        clone,
        data_snapshot_date=_snapshot_date(source.lineage),
        factor_versions=source.lineage.get("factor_versions") or {},
        seed=int(source.lineage.get("seed", 42)),
        status=status,
        extra_lineage={"cloned_from": strategy_id},
        owner_id=source.owner_id,
    )


def set_strategy_status(
    conn: Connection,
    strategy_id: int,
    status: str,
    *,
    feasibility: FeasibilityGate | None = None,
    trade_date: date | None = None,
) -> bool:
    """改状态；转 active 时可带阈值可满足性门禁。

    `feasibility` 给定时：因子阈值在全市场无交集 ⇒ 抛 `ThresholdInfeasible` 拒绝激活
    （不允许「激活了但永远空榜」）。体检拿不到数据 ⇒ `not_measured`/`data_unavailable`，
    放行但由调用方留痕，不能把缺数据当成配置无效。
    """
    _check_status(status)
    if status == "active" and feasibility is not None:
        stored = get_strategy(conn, strategy_id)
        if stored is None:
            raise ValueError(f"策略 {strategy_id} 不存在")
        require_feasible(
            [feasibility(stored.config, trade_date)],
            action=f"激活 {stored.name}#{strategy_id} v{stored.version}",
        )
    with conn.cursor() as cur:
        if status == "active":
            cur.execute(
                "UPDATE strategy_config SET status = 'retired' "
                "WHERE status = 'active' AND strategy_id <> %s "
                "AND name = (SELECT name FROM strategy_config WHERE strategy_id = %s) "
                "AND owner_id IS NOT DISTINCT FROM "
                "(SELECT owner_id FROM strategy_config WHERE strategy_id = %s)",
                (strategy_id, strategy_id, strategy_id),
            )
        cur.execute(
            "UPDATE strategy_config SET status = %s WHERE strategy_id = %s",
            (status, strategy_id),
        )
        return cur.rowcount > 0


def delete_strategy(conn: Connection, strategy_id: int) -> bool:
    """按 ID 删除单个策略版本，不影响同名其他版本。"""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM strategy_config WHERE strategy_id = %s", (strategy_id,))
        return cur.rowcount > 0


@dataclass(frozen=True)
class BoardWrite:
    """一次榜单整集替换的实测写量（票 57）。

    `inserted` = 本次榜单的行数（逐行 upsert）；
    `deleted` = 库里原本有、但不在本次榜单上而被清掉的行数。
    重放同一份榜 ⇒ `deleted == 0`；重算出新榜 ⇒ 掉出去的行计入 `deleted`，不会留在库里。
    """

    strategy_id: int
    trade_date: date
    inserted: int
    deleted: int


class BoardMismatch(RuntimeError):
    """写完回读发现自己发布的行集 ≠ 库里的行集——榜单被并集了（票 57 的写后门禁）。"""


def save_signals(
    conn: Connection,
    strategy_id: int,
    trade_date: date,
    signals: Sequence[Signal],
) -> BoardWrite:
    """把某策略某日的榜单**整集替换**进 strategy_signal。

    upsert 只覆盖同 key 的行；掉出新榜的旧行若不清掉就是幽灵持仓：库里权重和 >1、
    报告把它算本期持有、胜率分母多一只（票 56 实测 `#14` 31 行 / `sum(weight)=1.033323`）。
    用「upsert + 按符号集合差删除」而不是「先删后插」，是为了保住仍在榜的行上
    事后回填的 `entry_*`/`hit_summary`（票 22/36）与 `created_at`（发布时刻的法医证据）。
    空榜是合法结论（过滤后 0 候选）：那天的行必须清空，不能把旧榜留在库里。
    """
    symbols = [signal.symbol for signal in signals]
    stray = sorted({item.symbol for item in signals if item.trade_date != trade_date})
    if stray:
        raise ValueError(f"{strategy_id}@{trade_date} 榜单里混进了其他交易日的标的：{stray[:5]}")
    if len(set(symbols)) != len(symbols):
        raise ValueError(f"{strategy_id}@{trade_date} 榜单里同一标的出现多次：{symbols}")
    with conn.cursor() as cur:
        for signal in signals:
            cur.execute(
                """
                INSERT INTO strategy_signal
                  (strategy_id, trade_date, symbol, score, weight,
                   reason_codes, factor_contributions)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (strategy_id, trade_date, symbol) DO UPDATE SET
                  score = EXCLUDED.score,
                  weight = EXCLUDED.weight,
                  reason_codes = EXCLUDED.reason_codes,
                  factor_contributions = EXCLUDED.factor_contributions
                """,
                (
                    strategy_id,
                    signal.trade_date,
                    signal.symbol,
                    signal.score,
                    signal.weight,
                    json.dumps(signal.reason_codes, ensure_ascii=False),
                    json.dumps(signal.factor_contributions, ensure_ascii=False),
                ),
            )
        cur.execute(
            """
            DELETE FROM strategy_signal
            WHERE strategy_id = %s AND trade_date = %s
              AND NOT (symbol = ANY(%s))
            """,
            (strategy_id, trade_date, symbols),
        )
        deleted = int(cur.rowcount)
        cur.execute(
            "SELECT symbol FROM strategy_signal WHERE strategy_id = %s AND trade_date = %s",
            (strategy_id, trade_date),
        )
        stored = {str(row[0]) for row in cur.fetchall()}
    expected = set(symbols)
    if stored != expected:
        extra = sorted(stored - expected)
        missing = sorted(expected - stored)
        raise BoardMismatch(
            f"{strategy_id}@{trade_date} 库里榜单与本次发布不等：多 {len(extra)} 只 {extra[:5]}"
            f"｜少 {len(missing)} 只 {missing[:5]}"
        )
    return BoardWrite(
        strategy_id=strategy_id,
        trade_date=trade_date,
        inserted=len(signals),
        deleted=deleted,
    )


def get_signals(conn: Connection, strategy_id: int, trade_date: date) -> list[Signal]:
    """读取某日榜单，按分数倒序编号。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT trade_date, symbol, score, weight,
                   reason_codes, factor_contributions
            FROM strategy_signal
            WHERE strategy_id = %s AND trade_date = %s
            ORDER BY score DESC, symbol
            """,
            (strategy_id, trade_date),
        )
        rows = cur.fetchall()

    return [
        Signal(
            trade_date=row[0],
            symbol=row[1],
            rank=rank,
            score=float(row[2]),
            weight=float(row[3]),
            factor_contributions=_as_json(row[5]) if row[5] else {},
            reason_codes=_as_json(row[4]) if row[4] else [],
        )
        for rank, row in enumerate(rows, start=1)
    ]


def get_signal_hits(
    conn: Connection,
    strategy_id: int,
    trade_date: date,
) -> dict[str, dict[str, Any]]:
    """读取榜单的事后胜率扩展字段（票 22），按 symbol 索引。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol, entry_date, entry_price, entry_deferred_days, hit_summary
            FROM strategy_signal
            WHERE strategy_id = %s AND trade_date = %s
            """,
            (strategy_id, trade_date),
        )
        rows = cur.fetchall()

    hits: dict[str, dict[str, Any]] = {}
    for row in rows:
        entry_date = row[1]
        hits[str(row[0])] = {
            "entry_date": (
                entry_date.isoformat() if hasattr(entry_date, "isoformat") else entry_date
            ),
            "entry_price": float(row[2]) if row[2] is not None else None,
            "entry_deferred_days": int(row[3]) if row[3] is not None else None,
            "hit_summary": _as_json(row[4]) if row[4] else None,
        }
    return hits


def _row_to_stored(row: Sequence[Any]) -> StoredStrategy:
    data = _as_json(row[3])
    return StoredStrategy(
        strategy_id=row[0],
        name=row[1],
        version=row[2],
        # 库里的行在保存时已校验过；读取时按自身引用的因子名放行，
        # 否则因子退役/人工因子会让历史策略无法加载。
        config=StrategyConfig.from_dict(data, known_factors=_config_factor_names(data)),
        lineage=_as_json(row[4]),
        status=row[5],
        owner_id=row[6] if len(row) > 6 else None,
        created_at=row[7] if len(row) > 7 else None,
        origin=str(row[8] or "manual") if len(row) > 8 else "manual",
        last_editor=str(row[9] or "manual") if len(row) > 9 else "manual",
        ai_campaign_id=row[10] if len(row) > 10 else None,
        ai_trial_id=row[11] if len(row) > 11 else None,
    )


def _config_factor_names(data: Mapping[str, Any]) -> set[str]:
    filters = data.get("filters") or {}
    names = {str(item.get("name")) for item in data.get("factors") or [] if item.get("name")}
    names |= set(filters.get("factor_min") or {})
    names |= set(filters.get("factor_max") or {})
    return names


def _as_json(value: Any) -> Any:
    if value is None:
        return {}
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _snapshot_date(lineage: Mapping[str, Any]) -> date | None:
    raw = lineage.get("data_snapshot_date")
    return date.fromisoformat(raw) if raw else None


def _check_status(status: str) -> None:
    if status not in VALID_STATUSES:
        raise ValueError(f"非法策略状态 {status!r}，可选：{list(VALID_STATUSES)}")
