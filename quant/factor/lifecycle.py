"""因子生命周期与自动降权（票 37）。

规则：
- 连续 3 个月 RankIC < 0.02 或 IR < 0.5 → status=review，权重 ×0.5；
- 连续 6 个月不达标 → status=retired，并从策略配置中移出；
- 人工 pin（必须写理由）后自动任务跳过；
- 每次状态/权重调整写 factor_lifecycle_log，记录 before/after 与依据指标。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.factor.diagnostics import compute_ic
from quant.strategy.config import FactorWeight, StrategyConfig

REVIEW_ACTION = "review"
RETIRE_ACTION = "retire"
HOLD_ACTION = "hold"
SKIP_ACTION = "skip"
PIN_ACTION = "pin"
UNPIN_ACTION = "unpin"
DOWNWEIGHT_ACTION = "downweight"
REMOVE_ACTION = "remove"
REMOVE_FILTER_ACTION = "remove_filter"
REBALANCE_ACTION = "rebalance"


@dataclass(frozen=True)
class LifecycleRules:
    """月度生命周期判定阈值。"""

    review_months: int = 3
    retire_months: int = 6
    rank_ic_floor: float = 0.02
    ir_floor: float = 0.5
    weight_penalty: float = 0.5

    def __post_init__(self) -> None:
        if self.review_months < 1:
            raise ValueError("review_months 至少为 1")
        if self.retire_months <= self.review_months:
            raise ValueError("retire_months 必须大于 review_months")
        if not 0 <= self.rank_ic_floor <= 1:
            raise ValueError("rank_ic_floor 必须在 0~1 内")
        if not 0 <= self.ir_floor <= 10:
            raise ValueError("ir_floor 必须在 0~10 内")
        if not 0 < self.weight_penalty < 1:
            raise ValueError("weight_penalty 必须在 (0,1) 内")


@dataclass(frozen=True)
class MonthlyMetric:
    """单月 RankIC / IR；rank_ic 为 None 表示该月缺失。"""

    month: str
    rank_ic: float | None
    ir: float | None

    def to_dict(self) -> dict[str, Any]:
        return {"month": self.month, "rank_ic": self.rank_ic, "ir": self.ir}


@dataclass
class LifecycleDecision:
    """单因子生命周期判定。"""

    factor_name: str
    from_status: str
    to_status: str
    action: str
    consecutive_fail_months: int
    metrics: list[MonthlyMetric] = field(default_factory=list)
    reason: str = ""
    pinned: bool = False

    @property
    def transitioned(self) -> bool:
        return self.action in (REVIEW_ACTION, RETIRE_ACTION)

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_name": self.factor_name,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "action": self.action,
            "consecutive_fail_months": self.consecutive_fail_months,
            "pinned": self.pinned,
            "reason": self.reason,
            "metrics": [metric.to_dict() for metric in self.metrics],
        }


def monthly_metrics(ic_series: pd.Series) -> list[MonthlyMetric]:
    """日频 RankIC 序列 → 按月均值与 IR（月内 mean/std）。

    缺失月份补 None，供连续性判定识别断档。
    """
    if ic_series is None or ic_series.empty:
        return []
    valid = ic_series.dropna()
    if valid.empty:
        return []
    index = pd.to_datetime(valid.index)
    frame = pd.DataFrame({"ic": valid.to_numpy(dtype=float)}, index=index)
    periods = pd.DatetimeIndex(frame.index).to_period("M")
    grouped = frame.groupby(periods)["ic"]
    by_month = {str(period): series for period, series in grouped}
    span = pd.period_range(periods.min(), periods.max(), freq="M")
    metrics: list[MonthlyMetric] = []
    for period in span:
        series = by_month.get(str(period))
        if series is None or series.empty:
            metrics.append(MonthlyMetric(str(period), None, None))
            continue
        mean = float(series.mean())
        std = float(series.std()) if len(series) > 1 else float("nan")
        ir = mean / std if np.isfinite(std) and std != 0 else None
        metrics.append(
            MonthlyMetric(
                str(period),
                _round(mean),
                _round(ir),
            )
        )
    return metrics


def monthly_ic_metrics(
    factor_values: pd.DataFrame,
    forward_returns: pd.DataFrame,
) -> list[MonthlyMetric]:
    """因子面板 × 次日收益 → 月度 RankIC/IR。"""
    ic_series = compute_ic(factor_values, forward_returns, method="spearman")
    return monthly_metrics(ic_series)


def forward_returns_from_close(close: pd.DataFrame, periods: int = 1) -> pd.DataFrame:
    """date × symbol 收盘价 → 前瞻收益（默认次日）。"""
    if close.empty:
        return close
    return close.shift(-periods) / close - 1.0


def evaluate_lifecycle(
    factor_name: str,
    metrics: Sequence[MonthlyMetric],
    *,
    current_status: str = "active",
    pinned: bool = False,
    pin_reason: str | None = None,
    rules: LifecycleRules | None = None,
) -> LifecycleDecision:
    """按最近连续不达标月份判定状态流转。

    恰好等于阈值视为达标（严格小于才失败）；缺失月份中断连续计数。
    """
    cfg = rules or LifecycleRules()
    streak = _consecutive_failures(metrics, cfg)
    recent = list(metrics)[-max(cfg.retire_months, 1) :]

    if pinned:
        return LifecycleDecision(
            factor_name=factor_name,
            from_status=current_status,
            to_status=current_status,
            action=SKIP_ACTION,
            consecutive_fail_months=streak,
            metrics=recent,
            reason=f"人工 pin，自动降权跳过：{pin_reason or '未填写理由'}",
            pinned=True,
        )

    to_status = current_status
    action = HOLD_ACTION
    if current_status != "retired":
        if streak >= cfg.retire_months:
            to_status, action = "retired", RETIRE_ACTION
        elif streak >= cfg.review_months and current_status == "active":
            to_status, action = "review", REVIEW_ACTION

    reason = _reason(metrics, streak, cfg)
    return LifecycleDecision(
        factor_name=factor_name,
        from_status=current_status,
        to_status=to_status,
        action=action,
        consecutive_fail_months=streak,
        metrics=recent,
        reason=reason,
    )


def adjust_strategy_weights(
    config: StrategyConfig,
    decisions: Mapping[str, LifecycleDecision],
    *,
    rules: LifecycleRules | None = None,
) -> tuple[StrategyConfig | None, list[dict[str, Any]]]:
    """按决策调整配置权重：review ×penalty，retire 移出。

    释放的权重按比例补偿给其余因子，保证权重和仍为 1.0；
    补偿计入 adjustments（action=rebalance），返回新配置与调整明细。
    无变化时新配置为 None；retire 后无因子可用时返回 (None, [])。
    """
    cfg = rules or LifecycleRules()
    adjustments: list[dict[str, Any]] = []
    penalized: set[str] = set()
    factors: list[FactorWeight] = []
    for factor in config.factors:
        decision = decisions.get(factor.name)
        if decision is None or not decision.transitioned:
            factors.append(factor.model_copy())
            continue
        if decision.action == RETIRE_ACTION:
            adjustments.append(
                {
                    "factor_name": factor.name,
                    "action": REMOVE_ACTION,
                    "old_weight": factor.weight,
                    "new_weight": 0.0,
                }
            )
            continue
        new_weight = round(factor.weight * cfg.weight_penalty, 6)
        penalized.add(factor.name)
        adjustments.append(
            {
                "factor_name": factor.name,
                "action": DOWNWEIGHT_ACTION,
                "old_weight": factor.weight,
                "new_weight": new_weight,
            }
        )
        factors.append(factor.model_copy(update={"weight": new_weight}))

    bounds, filter_adjustments = _filter_ref_adjustments(config, decisions)
    adjustments.extend(filter_adjustments)

    if not adjustments:
        return None, []
    if not factors:
        return None, adjustments

    raw = {factor.name: factor.weight for factor in factors}
    total = sum(raw.values())
    deficit = 1.0 - total
    receivers = [name for name in raw if name not in penalized] or list(raw)
    receiver_total = sum(raw[name] for name in receivers)
    if abs(deficit) > 1e-12 and receiver_total > 0:
        for name in receivers:
            raw[name] += deficit * raw[name] / receiver_total

    final_weights = {name: round(weight, 6) for name, weight in raw.items()}
    residual = round(1.0 - sum(final_weights.values()), 6)
    if residual:
        largest = max(final_weights, key=final_weights.__getitem__)
        final_weights[largest] = round(final_weights[largest] + residual, 6)

    old_weights = {factor.name: factor.weight for factor in config.factors}
    updated_factors: list[FactorWeight] = []
    for factor in factors:
        weight = final_weights[factor.name]
        if factor.name in penalized:
            for adjustment in adjustments:
                if (
                    adjustment["factor_name"] == factor.name
                    and adjustment["action"] == DOWNWEIGHT_ACTION
                ):
                    adjustment["new_weight"] = weight
        elif abs(weight - old_weights[factor.name]) > 1e-9:
            adjustments.append(
                {
                    "factor_name": factor.name,
                    "action": REBALANCE_ACTION,
                    "old_weight": old_weights[factor.name],
                    "new_weight": weight,
                }
            )
        updated_factors.append(factor.model_copy(update={"weight": weight}))

    data = config.model_dump()
    data["factors"] = [factor.model_dump() for factor in updated_factors]
    if filter_adjustments:
        data["filters"] = {**data["filters"], **bounds}
    updated = StrategyConfig.model_validate(data)
    return updated, adjustments


def run_lifecycle(
    conn: Connection,
    *,
    as_of: date,
    series: Mapping[str, Sequence[MonthlyMetric]],
    rules: LifecycleRules | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """月度任务入口：判定 → 写日志 → 调整策略权重。

    series: factor_name → 月度指标（升序）。
    """
    cfg = rules or LifecycleRules()
    statuses = load_factor_statuses(conn)
    decisions: list[LifecycleDecision] = []
    skipped_unknown: list[str] = []
    strategy_changes: list[dict[str, Any]] = []
    failures: dict[str, str] = {}

    for name, metrics in series.items():
        info = statuses.get(name)
        if info is None:
            skipped_unknown.append(name)
            continue
        decision = evaluate_lifecycle(
            name,
            metrics,
            current_status=info["status"],
            pinned=bool(info["pinned"]),
            pin_reason=info.get("pin_reason"),
            rules=cfg,
        )
        decisions.append(decision)
        if dry_run:
            continue
        try:
            _record_decision(conn, as_of, decision, cfg)
            if decision.transitioned:
                _update_status(conn, name, decision.to_status)
                changed = _apply_weight_changes(conn, as_of, decision, rules=cfg)
                strategy_changes.extend(changed)
        except Exception as exc:  # noqa: BLE001 - 单因子失败不影响其余因子
            failures[name] = f"{type(exc).__name__}: {exc}"
    if not dry_run:
        conn.commit()

    return {
        "as_of": as_of.isoformat(),
        "dry_run": dry_run,
        "rules": _rules_dict(cfg),
        "decisions": [decision.to_dict() for decision in decisions],
        "strategy_changes": strategy_changes,
        "skipped_unknown": skipped_unknown,
        "failures": failures,
    }


def load_factor_statuses(conn: Connection) -> dict[str, dict[str, Any]]:
    """读取因子注册表状态与 pin 信息。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name, status, pinned, pin_reason
            FROM factor_registry
            ORDER BY name
            """
        )
        rows = cur.fetchall()
    return {
        str(row[0]): {
            "status": str(row[1]),
            "pinned": bool(row[2]),
            "pin_reason": row[3],
        }
        for row in rows
    }


def pin_factor(
    conn: Connection,
    factor_name: str,
    reason: str,
    *,
    as_of: date | None = None,
    pinned: bool = True,
) -> dict[str, Any]:
    """人工 pin/unpin：必须写理由，写入生命周期日志。"""
    if not reason.strip():
        raise ValueError("人工 pin/unpin 必须填写理由")
    day = as_of or date.today()
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE factor_registry
            SET pinned = %s, pin_reason = %s
            WHERE name = %s
            """,
            (pinned, reason.strip(), factor_name),
        )
        if cur.rowcount == 0:
            raise KeyError(f"未知因子 {factor_name}")
        action = PIN_ACTION if pinned else UNPIN_ACTION
        cur.execute(
            """
            INSERT INTO factor_lifecycle_log
              (factor_name, as_of, from_status, to_status, action, metrics, reason, pinned)
            VALUES (
              %s, %s,
              (SELECT status FROM factor_registry WHERE name = %s),
              (SELECT status FROM factor_registry WHERE name = %s),
              %s, '{}'::jsonb, %s, %s
            )
            ON CONFLICT DO NOTHING
            """,
            (factor_name, day, factor_name, factor_name, action, reason.strip(), pinned),
        )
    conn.commit()
    return {"factor_name": factor_name, "pinned": pinned, "as_of": day.isoformat()}


def lifecycle_payload(
    conn: Connection,
    *,
    factor_name: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """API 响应：注册表当前状态 + 最近生命周期日志。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name, category, version, status, pinned, pin_reason
            FROM factor_registry
            ORDER BY name
            """
        )
        factors = [
            {
                "factor_name": str(row[0]),
                "category": str(row[1]),
                "version": int(row[2]),
                "status": str(row[3]),
                "pinned": bool(row[4]),
                "pin_reason": row[5],
            }
            for row in cur.fetchall()
        ]

        sql = """
            SELECT factor_name, as_of, from_status, to_status, action,
                   strategy_id, old_weight, new_weight, metrics, reason, pinned
            FROM factor_lifecycle_log
        """
        params: list[Any] = []
        if factor_name is not None:
            sql += " WHERE factor_name = %s"
            params.append(factor_name)
        sql += " ORDER BY as_of DESC, id DESC LIMIT %s"
        params.append(int(limit))
        cur.execute(sql, params)
        logs = [
            {
                "factor_name": str(row[0]),
                "as_of": row[1].isoformat() if row[1] is not None else None,
                "from_status": str(row[2]),
                "to_status": str(row[3]),
                "action": str(row[4]),
                "strategy_id": int(row[5]) if row[5] is not None else None,
                "old_weight": _float_or_none(row[6]),
                "new_weight": _float_or_none(row[7]),
                "metrics": row[8] or {},
                "reason": row[9],
                "pinned": bool(row[10]),
            }
            for row in cur.fetchall()
        ]
    return {"factors": factors, "log": logs}


# ---- 内部 ----


FILTER_BOUNDS = ("factor_min", "factor_max")


def _filter_ref_adjustments(
    config: StrategyConfig,
    decisions: Mapping[str, LifecycleDecision],
) -> tuple[dict[str, dict[str, float]], list[dict[str, Any]]]:
    """retired 因子的硬过滤一并摘掉。

    主链路对非 active 因子是跳过计算，保留 `factor_min[retired]` 等于拿
    不再更新的旧分区当代入门槛：策略照样跑、照样出 0 条或错条，看不出动过。
    review 只降权不动过滤——放宽准入标准是策略作者的决定，不由指标任务代劳。
    """
    bounds = {bound: dict(getattr(config.filters, bound)) for bound in FILTER_BOUNDS}
    adjustments: list[dict[str, Any]] = []
    for bound, table in bounds.items():
        for factor_name in sorted(table):
            decision = decisions.get(factor_name)
            if decision is None or decision.action != RETIRE_ACTION:
                continue
            adjustments.append(
                {
                    "factor_name": factor_name,
                    "action": f"{REMOVE_FILTER_ACTION}:{bound}",
                    "old_weight": None,
                    "new_weight": None,
                    "threshold": table[factor_name],
                }
            )
            table.pop(factor_name)
    return bounds, adjustments


def _review_filter_refs(
    config: StrategyConfig,
    decisions: Mapping[str, LifecycleDecision],
) -> list[str]:
    """review 因子仍被硬过滤引用——不改配置，只报出来给人看。"""
    refs: list[str] = []
    for bound in FILTER_BOUNDS:
        for factor_name in sorted(getattr(config.filters, bound)):
            decision = decisions.get(factor_name)
            if decision is not None and decision.action == REVIEW_ACTION:
                refs.append(f"{factor_name}({bound})")
    return refs


def _consecutive_failures(
    metrics: Sequence[MonthlyMetric],
    rules: LifecycleRules,
) -> int:
    streak = 0
    for metric in reversed(list(metrics)):
        if metric.rank_ic is None:
            break
        failing = metric.rank_ic < rules.rank_ic_floor or (
            metric.ir is not None and metric.ir < rules.ir_floor
        )
        if not failing:
            break
        streak += 1
    return streak


def _reason(
    metrics: Sequence[MonthlyMetric],
    streak: int,
    rules: LifecycleRules,
) -> str:
    if not metrics:
        return "无月度诊断数据"
    latest = metrics[-1]
    values = (
        f"最新 {latest.month}: RankIC={latest.rank_ic}, IR={latest.ir}"
        if latest.rank_ic is not None
        else f"最新 {latest.month}: 缺失"
    )
    return (
        f"{values}；连续 {streak} 个月不达标"
        f"（阈值 RankIC<{rules.rank_ic_floor} 或 IR<{rules.ir_floor}）"
    )


def _record_decision(
    conn: Connection,
    as_of: date,
    decision: LifecycleDecision,
    rules: LifecycleRules,
) -> None:
    payload = {
        "consecutive_fail_months": decision.consecutive_fail_months,
        "rules": _rules_dict(rules),
        "recent": [metric.to_dict() for metric in decision.metrics],
    }
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO factor_lifecycle_log
              (factor_name, as_of, from_status, to_status, action, metrics, reason, pinned)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                decision.factor_name,
                as_of,
                decision.from_status,
                decision.to_status,
                decision.action,
                _json(payload),
                decision.reason,
                decision.pinned,
            ),
        )


def _update_status(conn: Connection, factor_name: str, status: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE factor_registry SET status = %s WHERE name = %s",
            (status, factor_name),
        )


def _apply_weight_changes(
    conn: Connection,
    as_of: date,
    decision: LifecycleDecision,
    *,
    rules: LifecycleRules,
) -> list[dict[str, Any]]:
    from quant.strategy.store import list_strategies, save_strategy_config

    latest: dict[str, Any] = {}
    for item in list_strategies(conn, status="active"):
        current = latest.get(item.name)
        if current is None or item.version > current.version:
            latest[item.name] = item

    changes: list[dict[str, Any]] = []
    for name, stored in sorted(latest.items()):
        updated, adjustments = adjust_strategy_weights(
            stored.config, {decision.factor_name: decision}, rules=rules
        )
        refs = _review_filter_refs(stored.config, {decision.factor_name: decision})
        if refs:
            logger.warning(
                "策略 {} 的硬过滤仍引用降权因子 {}：主链路已停止计算该因子，"
                "过滤取的是最后一次落盘的分区，出榜结果不可解释——需人工决定"
                "（因子转回 active 并回补，或去掉该过滤/策略转 draft）",
                name,
                ", ".join(refs),
            )
            changes.append(
                {
                    "strategy_id": stored.strategy_id,
                    "strategy_name": name,
                    "factor_name": decision.factor_name,
                    "action": "stale_filter_ref",
                    "refs": refs,
                }
            )
        if not adjustments:
            continue
        if updated is None:
            changes.append(
                {
                    "strategy_id": stored.strategy_id,
                    "strategy_name": name,
                    "factor_name": decision.factor_name,
                    "action": "skipped",
                    "reason": "移出后无可用因子",
                }
            )
            continue
        saved = save_strategy_config(
            conn,
            updated,
            data_snapshot_date=as_of,
            source="system",
            extra_lineage={
                "auto_lifecycle": {
                    "as_of": as_of.isoformat(),
                    "factor_name": decision.factor_name,
                    "action": decision.action,
                    "adjustments": adjustments,
                    "metrics": [metric.to_dict() for metric in decision.metrics],
                }
            },
        )
        for adjustment in adjustments:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO factor_lifecycle_log
                      (factor_name, as_of, from_status, to_status, action,
                       strategy_id, old_weight, new_weight, metrics, reason)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        adjustment["factor_name"],
                        as_of,
                        decision.from_status,
                        decision.to_status,
                        adjustment["action"],
                        saved.strategy_id,
                        adjustment["old_weight"],
                        adjustment["new_weight"],
                        _json(
                            {
                                "trigger_factor": decision.factor_name,
                                "consecutive_fail_months": decision.consecutive_fail_months,
                                "recent": [metric.to_dict() for metric in decision.metrics],
                            }
                        ),
                        decision.reason,
                    ),
                )
        changes.append(
            {
                "strategy_id": saved.strategy_id,
                "strategy_name": name,
                "factor_name": decision.factor_name,
                "action": decision.action,
                "adjustments": adjustments,
            }
        )
    return changes


def _rules_dict(rules: LifecycleRules) -> dict[str, Any]:
    return {
        "review_months": rules.review_months,
        "retire_months": rules.retire_months,
        "rank_ic_floor": rules.rank_ic_floor,
        "ir_floor": rules.ir_floor,
        "weight_penalty": rules.weight_penalty,
    }


def _round(value: float | None) -> float | None:
    if value is None or not np.isfinite(value):
        return None
    return round(float(value), 6)


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _json(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, default=str)
