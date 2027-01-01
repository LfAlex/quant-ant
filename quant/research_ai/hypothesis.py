"""假设登记、服务端判定与语义去重。

研究单位是假设而不是提交次数：登记时固定陈述、方向、预期量级、证伪条件与
验证计划；跑完后由服务端按观测计算 `supported/refuted/inconclusive`，模型
不能自填。`refuted` 也入库（写进 `research_memory` 并带原因），同一项目内
等价假设被证伪两次后不得再提交。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from enum import StrEnum
from typing import Any

from psycopg.connection import Connection
from psycopg.types.json import Jsonb

from quant.backtest.multiple_testing import MIN_SAMPLES
from quant.core.db import require_row
from quant.factor.dsl import DslError, canonical, parse_expression, spec_hash, validate_ast

STATEMENT_SIMILARITY_THRESHOLD = 0.85
MAX_STATEMENT_LENGTH = 2000
MAX_REFUTED_BEFORE_BLOCK = 2
SUPPORTED_FALSIFY_KEYS = frozenset(
    {"ic_median_max", "ic_median_min", "require_monotonic", "min_windows_consistent"}
)
OBSERVATION_KEYS = frozenset(
    {"n_samples", "ic_median", "ic_windows", "layer_returns", "data_unavailable"}
)
FORBIDDEN_VERDICT_KEYS = frozenset({"verdict", "verdict_reason", "closed_at", "evidence_trial_ids"})


class HypothesisError(ValueError):
    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.detail = dict(detail or {})
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class Verdict(StrEnum):
    PENDING = "pending"
    SUPPORTED = "supported"
    REFUTED = "refuted"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class HypothesisRef:
    hypothesis_id: int
    campaign_id: int
    statement: str
    expected_direction: str
    spec_hash: str | None
    canonical_expression: str | None
    equivalent_refuted: tuple[int, ...] = ()


@dataclass(frozen=True)
class HypothesisVerdict:
    hypothesis_id: int
    verdict: Verdict
    reason: str
    memory_id: int
    evidence_trial_id: int | None = None
    observation: Mapping[str, Any] = field(default_factory=dict)


def _normalize_statement(statement: str) -> str:
    return re.sub(r"[\W_]+", "", statement.casefold())


def statement_similarity(left: str, right: str) -> float:
    a = _normalize_statement(left)
    b = _normalize_statement(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _validate_falsify(falsify_if: Any) -> dict[str, Any]:
    if not isinstance(falsify_if, Mapping) or not falsify_if:
        raise HypothesisError(
            "SCHEMA_INVALID", "falsify_if 必须是非空对象", {"field": "falsify_if"}
        )
    unknown = sorted(set(falsify_if) - SUPPORTED_FALSIFY_KEYS)
    if unknown:
        raise HypothesisError(
            "SCHEMA_INVALID",
            f"falsify_if 含不支持的证伪条件：{', '.join(unknown)}",
            {"field": "falsify_if", "unknown": unknown},
        )
    result: dict[str, Any] = {}
    for key, value in falsify_if.items():
        if key in ("ic_median_max", "ic_median_min"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise HypothesisError(
                    "SCHEMA_INVALID", f"{key} 必须是数值", {"field": f"falsify_if.{key}"}
                )
            result[key] = float(value)
        elif key == "require_monotonic":
            if not isinstance(value, bool):
                raise HypothesisError(
                    "SCHEMA_INVALID", "require_monotonic 必须是布尔值", {"field": "falsify_if"}
                )
            result[key] = value
        else:
            if isinstance(value, bool) or not isinstance(value, int) or value < 2:
                raise HypothesisError(
                    "SCHEMA_INVALID",
                    "min_windows_consistent 必须是 >=2 的整数",
                    {"field": "falsify_if"},
                )
            result[key] = value
    return result


def _parse_ic_range(value: Any) -> tuple[float, float] | tuple[None, None]:
    if value is None:
        return None, None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise HypothesisError(
            "SCHEMA_INVALID", "expected_ic_range 必须是 [low, high]", {"field": "expected_ic_range"}
        )
    low, high = value
    if (
        isinstance(low, bool)
        or isinstance(high, bool)
        or not isinstance(low, (int, float))
        or not isinstance(high, (int, float))
    ):
        raise HypothesisError(
            "SCHEMA_INVALID", "expected_ic_range 必须是数值", {"field": "expected_ic_range"}
        )
    low, high = float(low), float(high)
    if not (-1.0 <= low < high <= 1.0):
        raise HypothesisError(
            "SCHEMA_INVALID",
            "expected_ic_range 必须满足 -1 <= low < high <= 1",
            {"field": "expected_ic_range"},
        )
    return low, high


def _canonical_expression(value: Any) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if value is None:
        return None, None, None
    try:
        ast = parse_expression(value)
        validate_ast(ast)
    except DslError as exc:
        detail = exc.detail if isinstance(exc.detail, Mapping) else {"message": exc.message}
        raise HypothesisError(
            exc.code, exc.message, {"field": "canonical_expression", **detail}
        ) from exc
    return ast, canonical(ast), spec_hash(ast)


def _load_refuted(conn: Connection, campaign_id: int) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT hypothesis_id, statement, test_plan FROM research_hypothesis "
            "WHERE campaign_id = %s AND verdict = 'refuted' ORDER BY hypothesis_id",
            (campaign_id,),
        )
        rows = cur.fetchall()
    return [
        {
            "hypothesis_id": int(row[0]),
            "statement": str(row[1]),
            "test_plan": dict(row[2] or {}),
        }
        for row in rows
    ]


def _equivalent(
    *,
    statement: str,
    canonical_expression: str | None,
    specs: str | None,
    refuted: Mapping[str, Any],
    threshold: float,
) -> bool:
    plan = refuted["test_plan"]
    if specs and plan.get("spec_hash") and specs == plan["spec_hash"]:
        return True
    if canonical_expression and plan.get("canonical_expression") == canonical_expression:
        return True
    return statement_similarity(statement, str(refuted["statement"])) >= threshold


def register_hypothesis(
    conn: Connection,
    *,
    campaign_id: int,
    statement: str,
    expected_direction: str,
    falsify_if: Mapping[str, Any],
    test_plan: Mapping[str, Any] | None = None,
    expected_ic_range: Sequence[float] | None = None,
    canonical_expression: Mapping[str, Any] | str | None = None,
    similarity_threshold: float = STATEMENT_SIMILARITY_THRESHOLD,
) -> HypothesisRef:
    """先登记再验证；两次等价假设被证伪后拒绝再次提交。"""
    text = str(statement or "").strip()
    if not text:
        raise HypothesisError("SCHEMA_INVALID", "statement 不能为空", {"field": "statement"})
    if len(text) > MAX_STATEMENT_LENGTH:
        raise HypothesisError(
            "SCHEMA_INVALID",
            f"statement 超过 {MAX_STATEMENT_LENGTH} 字符",
            {"field": "statement"},
        )
    if expected_direction not in ("positive", "negative", "nonlinear"):
        raise HypothesisError(
            "SCHEMA_INVALID",
            "expected_direction 只能是 positive/negative/nonlinear",
            {"field": "expected_direction"},
        )
    falsify = _validate_falsify(falsify_if)
    if test_plan is not None and not isinstance(test_plan, Mapping):
        raise HypothesisError("SCHEMA_INVALID", "test_plan 必须是对象", {"field": "test_plan"})
    ic_low, ic_high = _parse_ic_range(expected_ic_range)
    ast, canon, spec = _canonical_expression(canonical_expression)

    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM research_campaign WHERE campaign_id = %s", (campaign_id,))
        if cur.fetchone() is None:
            raise HypothesisError(
                "CAMPAIGN_NOT_FOUND", f"研究项目不存在：{campaign_id}", {"campaign_id": campaign_id}
            )

    refuted = _load_refuted(conn, campaign_id)
    matches = tuple(
        row["hypothesis_id"]
        for row in refuted
        if _equivalent(
            statement=text,
            canonical_expression=canon,
            specs=spec,
            refuted=row,
            threshold=similarity_threshold,
        )
    )
    if len(matches) >= MAX_REFUTED_BEFORE_BLOCK:
        raise HypothesisError(
            "HYPOTHESIS_REFUTED",
            f"等价假设已被证伪 {len(matches)} 次，不再接受新提交",
            {
                "campaign_id": campaign_id,
                "refuted_hypothesis_ids": list(matches),
                "threshold": similarity_threshold,
            },
        )

    plan: dict[str, Any] = dict(test_plan or {})
    if ast is not None:
        plan["canonical_expression"] = canon
        plan["spec_hash"] = spec
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO research_hypothesis
              (campaign_id, statement, expected_direction, expected_ic_low, expected_ic_high,
               falsify_if, test_plan)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING hypothesis_id
            """,
            (
                campaign_id,
                text,
                expected_direction,
                ic_low,
                ic_high,
                Jsonb(falsify),
                Jsonb(plan),
            ),
        )
        hypothesis_id = int(require_row(cur.fetchone())[0])
    return HypothesisRef(
        hypothesis_id=hypothesis_id,
        campaign_id=campaign_id,
        statement=text,
        expected_direction=expected_direction,
        spec_hash=spec,
        canonical_expression=canon,
        equivalent_refuted=matches,
    )


def register_from_payload(
    conn: Connection,
    *,
    campaign_id: int,
    payload: Mapping[str, Any],
    similarity_threshold: float = STATEMENT_SIMILARITY_THRESHOLD,
) -> HypothesisRef:
    """模型/API 入口：显式拒绝自填判定字段。"""
    forbidden = sorted(FORBIDDEN_VERDICT_KEYS & set(payload))
    if forbidden:
        raise HypothesisError(
            "VERDICT_FORBIDDEN",
            f"判定字段由服务端写入，模型不能提交：{', '.join(forbidden)}",
            {"fields": forbidden},
        )
    return register_hypothesis(
        conn,
        campaign_id=campaign_id,
        statement=str(payload.get("statement") or ""),
        expected_direction=str(payload.get("expected_direction") or ""),
        falsify_if=payload.get("falsify_if") or {},
        test_plan=payload.get("test_plan"),
        expected_ic_range=payload.get("expected_ic_range"),
        canonical_expression=payload.get("canonical_expression") or payload.get("expression"),
        similarity_threshold=similarity_threshold,
    )


@dataclass(frozen=True)
class _Observation:
    n_samples: int
    ic_median: float | None
    ic_windows: Mapping[str, float]
    layer_returns: tuple[float, ...]
    data_unavailable: tuple[str, ...]


def _parse_observation(observation: Mapping[str, Any]) -> _Observation:
    if not isinstance(observation, Mapping):
        raise HypothesisError("SCHEMA_INVALID", "observation 必须是对象", {"field": "observation"})
    forbidden = sorted(FORBIDDEN_VERDICT_KEYS & set(observation))
    if forbidden:
        raise HypothesisError(
            "VERDICT_FORBIDDEN",
            f"判定字段由服务端计算，不能提交：{', '.join(forbidden)}",
            {"fields": forbidden},
        )
    unknown = sorted(set(observation) - OBSERVATION_KEYS)
    if unknown:
        raise HypothesisError(
            "SCHEMA_INVALID", f"observation 含未知字段：{', '.join(unknown)}", {"unknown": unknown}
        )
    n_samples = observation.get("n_samples", 0)
    if isinstance(n_samples, bool) or not isinstance(n_samples, (int, float)) or n_samples < 0:
        raise HypothesisError("SCHEMA_INVALID", "n_samples 必须是非负整数", {"field": "n_samples"})
    ic = observation.get("ic_median")
    if ic is not None:
        if isinstance(ic, bool) or not isinstance(ic, (int, float)) or not math.isfinite(float(ic)):
            raise HypothesisError(
                "SCHEMA_INVALID", "ic_median 必须是有限数值", {"field": "ic_median"}
            )
        ic = float(ic)
    windows_raw = observation.get("ic_windows") or {}
    if not isinstance(windows_raw, Mapping):
        raise HypothesisError("SCHEMA_INVALID", "ic_windows 必须是对象", {"field": "ic_windows"})
    windows: dict[str, float] = {}
    for name, value in windows_raw.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise HypothesisError(
                "SCHEMA_INVALID", f"ic_windows.{name} 必须是有限数值", {"field": "ic_windows"}
            )
        windows[str(name)] = float(value)
    layers_raw = observation.get("layer_returns") or ()
    if not isinstance(layers_raw, (list, tuple)):
        raise HypothesisError(
            "SCHEMA_INVALID", "layer_returns 必须是数组", {"field": "layer_returns"}
        )
    layers: list[float] = []
    for value in layers_raw:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise HypothesisError(
                "SCHEMA_INVALID", "layer_returns 只能包含有限数值", {"field": "layer_returns"}
            )
        layers.append(float(value))
    unavailable_raw = observation.get("data_unavailable") or ()
    if isinstance(unavailable_raw, str):
        unavailable = (unavailable_raw,)
    elif isinstance(unavailable_raw, (list, tuple)):
        unavailable = tuple(str(item) for item in unavailable_raw)
    else:
        raise HypothesisError(
            "SCHEMA_INVALID", "data_unavailable 必须是字符串数组", {"field": "data_unavailable"}
        )
    return _Observation(
        n_samples=int(n_samples),
        ic_median=ic,
        ic_windows=windows,
        layer_returns=tuple(layers),
        data_unavailable=unavailable,
    )


def _direction_sign(direction: str) -> int:
    return 1 if direction == "positive" else -1 if direction == "negative" else 0


def _monotonic(layers: Sequence[float], sign: int) -> bool:
    if len(layers) < 3:
        return True
    diffs = [layers[index + 1] - layers[index] for index in range(len(layers) - 1)]
    if sign > 0:
        return all(diff > 0 for diff in diffs)
    if sign < 0:
        return all(diff < 0 for diff in diffs)
    return all(diff > 0 for diff in diffs) or all(diff < 0 for diff in diffs)


def compute_verdict(
    *,
    expected_direction: str,
    falsify_if: Mapping[str, Any],
    expected_ic_range: Sequence[float] | None,
    observation: Mapping[str, Any],
) -> tuple[Verdict, str]:
    """服务端判定：方向、量级、分层单调与跨窗口稳定性；缺失/不足一律 inconclusive。"""
    obs = _parse_observation(observation)
    if obs.data_unavailable:
        return Verdict.INCONCLUSIVE, f"数据不可用：{', '.join(obs.data_unavailable)}"
    if obs.n_samples < MIN_SAMPLES:
        return Verdict.INCONCLUSIVE, f"样本不足（n={obs.n_samples}<{MIN_SAMPLES}）"
    if obs.ic_median is None:
        return Verdict.INCONCLUSIVE, "缺少 IC 中位数，无法判定"

    ic = obs.ic_median
    sign = _direction_sign(expected_direction)
    if "ic_median_max" in falsify_if and ic <= float(falsify_if["ic_median_max"]):
        return Verdict.REFUTED, f"触及证伪条件 ic_median <= {float(falsify_if['ic_median_max']):g}"
    if "ic_median_min" in falsify_if and ic >= float(falsify_if["ic_median_min"]):
        return Verdict.REFUTED, f"触及证伪条件 ic_median >= {float(falsify_if['ic_median_min']):g}"
    if sign > 0 and ic <= 0:
        return Verdict.REFUTED, f"方向与 positive 相反（IC={ic:.4f}）"
    if sign < 0 and ic >= 0:
        return Verdict.REFUTED, f"方向与 negative 相反（IC={ic:.4f}）"
    if sign == 0 and ic == 0:
        return Verdict.INCONCLUSIVE, "观测落在零点附近"

    required_windows = int(falsify_if.get("min_windows_consistent", 2))
    if obs.ic_windows:
        if len(obs.ic_windows) < required_windows:
            return (
                Verdict.INCONCLUSIVE,
                f"跨窗口样本不足（{len(obs.ic_windows)}<{required_windows}）",
            )
        for name, value in obs.ic_windows.items():
            if sign > 0 and value <= 0:
                return Verdict.REFUTED, f"窗口 {name} 方向与 positive 相反（IC={value:.4f}）"
            if sign < 0 and value >= 0:
                return Verdict.REFUTED, f"窗口 {name} 方向与 negative 相反（IC={value:.4f}）"

    if expected_ic_range is not None:
        low, high = float(expected_ic_range[0]), float(expected_ic_range[1])
        magnitude = abs(ic)
        if magnitude < low - 1e-12:
            return Verdict.INCONCLUSIVE, f"效果低于预期下界（|IC|={magnitude:.4f}<{low:g}）"
        if magnitude > high + 1e-12:
            return Verdict.INCONCLUSIVE, f"量级超出预期区间（|IC|={magnitude:.4f}>{high:g}）"

    monotonic_required = bool(falsify_if.get("require_monotonic"))
    if obs.layer_returns:
        ok = _monotonic(obs.layer_returns, sign)
        if not ok and monotonic_required:
            return Verdict.REFUTED, "分层单调性不成立"
        if not ok:
            return Verdict.INCONCLUSIVE, "分层单调性不成立"
    elif monotonic_required:
        return Verdict.INCONCLUSIVE, "缺少分层数据，无法验证单调性"

    return Verdict.SUPPORTED, "方向、量级、稳定性与单调性均满足"


def _load_hypothesis(conn: Connection, hypothesis_id: int) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT hypothesis_id, campaign_id, statement, expected_direction, "
            "expected_ic_low, expected_ic_high, falsify_if, verdict "
            "FROM research_hypothesis WHERE hypothesis_id = %s FOR UPDATE",
            (hypothesis_id,),
        )
        row = cur.fetchone()
    if row is None:
        raise HypothesisError(
            "HYPOTHESIS_NOT_FOUND", f"假设未登记：{hypothesis_id}", {"hypothesis_id": hypothesis_id}
        )
    return {
        "hypothesis_id": int(row[0]),
        "campaign_id": int(row[1]),
        "statement": str(row[2]),
        "expected_direction": str(row[3]),
        "expected_ic_range": (
            None if row[4] is None or row[5] is None else (float(row[4]), float(row[5]))
        ),
        "falsify_if": dict(row[6] or {}),
        "verdict": str(row[7]),
    }


def verify_hypothesis(
    conn: Connection,
    hypothesis_id: int,
    observation: Mapping[str, Any],
    *,
    trial_id: int | None = None,
    valid_from: date | None = None,
    visible_as_of: date | None = None,
) -> HypothesisVerdict:
    """服务端判定并落库；`refuted` 也写进记忆并带原因。"""
    with conn.transaction():
        record = _load_hypothesis(conn, hypothesis_id)
        if record["verdict"] != Verdict.PENDING:
            raise HypothesisError(
                "HYPOTHESIS_CLOSED",
                f"假设已判定（{record['verdict']}），不能重复覆盖",
                {"hypothesis_id": hypothesis_id, "verdict": record["verdict"]},
            )
        verdict, reason = compute_verdict(
            expected_direction=record["expected_direction"],
            falsify_if=record["falsify_if"],
            expected_ic_range=record["expected_ic_range"],
            observation=observation,
        )
        with conn.cursor() as cur:
            if trial_id is None:
                cur.execute(
                    "UPDATE research_hypothesis SET verdict = %s, closed_at = now() "
                    "WHERE hypothesis_id = %s",
                    (verdict.value, hypothesis_id),
                )
            else:
                cur.execute(
                    "UPDATE research_hypothesis SET verdict = %s, closed_at = now(), "
                    "evidence_trial_ids = array_append(evidence_trial_ids, %s) "
                    "WHERE hypothesis_id = %s",
                    (verdict.value, trial_id, hypothesis_id),
                )
            day = valid_from or date.today()
            visible = visible_as_of or day
            cur.execute(
                """
                INSERT INTO research_memory
                  (campaign_id, claim, evidence, source_trial_id, valid_from, visible_as_of)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING memory_id
                """,
                (
                    record["campaign_id"],
                    f"{record['statement']}（{verdict.value}：{reason}）",
                    Jsonb(
                        {
                            "hypothesis_id": hypothesis_id,
                            "verdict": verdict.value,
                            "reason": reason,
                            "observation": dict(observation),
                        }
                    ),
                    trial_id,
                    day,
                    visible,
                ),
            )
            memory_id = int(require_row(cur.fetchone())[0])
    return HypothesisVerdict(
        hypothesis_id=hypothesis_id,
        verdict=verdict,
        reason=reason,
        memory_id=memory_id,
        evidence_trial_id=trial_id,
        observation=dict(observation),
    )


def list_hypotheses(
    conn: Connection,
    campaign_id: int,
    *,
    visible_as_of: date | None = None,
    verdict: str | None = None,
) -> list[dict[str, Any]]:
    """按时间截面取假设；判定在截面之后才产生的，按 pending 呈现。"""
    if verdict is not None and verdict not in {item.value for item in Verdict}:
        raise HypothesisError("INVALID_VALUE", f"未知判定：{verdict}", {"verdict": verdict})
    with conn.cursor() as cur:
        cur.execute(
            "SELECT hypothesis_id, campaign_id, statement, expected_direction, "
            "expected_ic_low, expected_ic_high, falsify_if, test_plan, verdict, "
            "evidence_trial_ids, created_at, closed_at "
            "FROM research_hypothesis WHERE campaign_id = %s ORDER BY hypothesis_id",
            (campaign_id,),
        )
        rows = cur.fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        created = row[10].date() if row[10] is not None else None
        if visible_as_of is not None and (created is None or created > visible_as_of):
            continue
        shown_verdict = str(row[8])
        evidence = list(row[9] or [])
        if visible_as_of is not None:
            closed = row[11].date() if row[11] is not None else None
            if closed is None or closed > visible_as_of:
                shown_verdict = Verdict.PENDING.value
                evidence = []
        if verdict is not None and shown_verdict != verdict:
            continue
        result.append(
            {
                "hypothesis_id": int(row[0]),
                "campaign_id": int(row[1]),
                "statement": str(row[2]),
                "expected_direction": str(row[3]),
                "expected_ic_range": (
                    None if row[4] is None or row[5] is None else [float(row[4]), float(row[5])]
                ),
                "falsify_if": dict(row[6] or {}),
                "test_plan": dict(row[7] or {}),
                "verdict": shown_verdict,
                "evidence_trial_ids": evidence,
                "created_at": row[10],
                "closed_at": row[11],
            }
        )
    return result


def list_memory(
    conn: Connection,
    campaign_id: int,
    *,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    query = (
        "SELECT memory_id, claim, evidence, source_trial_id, valid_from, visible_as_of, status "
        "FROM research_memory WHERE campaign_id = %s AND status = 'active'"
    )
    params: list[Any] = [campaign_id]
    if as_of is not None:
        query += " AND visible_as_of <= %s"
        params.append(as_of)
    with conn.cursor() as cur:
        cur.execute(query + " ORDER BY visible_as_of DESC, memory_id DESC", params)
        rows = cur.fetchall()
    return [
        {
            "memory_id": int(row[0]),
            "claim": str(row[1]),
            "evidence": dict(row[2] or {}),
            "source_trial_id": int(row[3]) if row[3] is not None else None,
            "valid_from": row[4],
            "visible_as_of": row[5],
            "status": str(row[6]),
        }
        for row in rows
    ]


def hypothesis_report(
    conn: Connection,
    campaign_id: int,
    *,
    visible_as_of: date | None = None,
) -> dict[str, Any]:
    """三类判定分开统计，负结论列出来源与原因。"""
    rows = list_hypotheses(conn, campaign_id, visible_as_of=visible_as_of)
    counts = Counter(row["verdict"] for row in rows)
    refuted_ids = {row["hypothesis_id"] for row in rows if row["verdict"] == Verdict.REFUTED}
    reasons: dict[int, str] = {}
    if refuted_ids:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT evidence->>'hypothesis_id', evidence->>'reason' FROM research_memory "
                "WHERE campaign_id = %s AND status = 'active' AND evidence ? 'hypothesis_id' "
                "ORDER BY memory_id",
                (campaign_id,),
            )
            for hypothesis_id, reason in cur.fetchall():
                if hypothesis_id is not None and int(hypothesis_id) in refuted_ids:
                    reasons[int(hypothesis_id)] = str(reason or "")
    return {
        "campaign_id": campaign_id,
        "n_hypotheses": len(rows),
        "supported": counts[Verdict.SUPPORTED],
        "refuted": counts[Verdict.REFUTED],
        "inconclusive": counts[Verdict.INCONCLUSIVE],
        "pending": counts[Verdict.PENDING],
        "refuted_hypotheses": [
            {
                "hypothesis_id": item["hypothesis_id"],
                "statement": item["statement"],
                "reason": reasons.get(item["hypothesis_id"], ""),
            }
            for item in rows
            if item["verdict"] == Verdict.REFUTED
        ],
    }
