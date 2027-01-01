"""AI 反馈与模型对比（P2-8）。

反馈：每条 `llm_analysis` 至多一条人工评价（有用/没用 + 备注），用于人工抽检。
对比：按 model / prompt_hash 聚合分析成功率、引用核对通过率、T+N 命中率、
好评率、平均延迟与 token 用量；只看最近 `days` 天内生成的分析。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, LiteralString

from psycopg.connection import Connection
from psycopg.rows import dict_row

from quant.core.db import require_row

FEEDBACK_VERDICTS = ("useful", "not_useful")
DEFAULT_DAYS = 30


def _table_exists(conn: Connection, name: str) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (name,))
            row = cur.fetchone()
    except Exception:  # noqa: BLE001 - 表缺失与连接错误都按未部署处理
        return False
    return bool(row and row[0] is not None)


def _feedback_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "analysis_id": int(row["analysis_id"]),
        "verdict": str(row["verdict"]),
        "note": str(row.get("note") or ""),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def save_feedback(
    conn: Connection,
    analysis_id: int,
    verdict: str,
    note: str = "",
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    """写入或覆盖反馈；分析不存在返回 None。

    反馈按 (owner_id, analysis_id) 归属；owner_id 为 NULL 时唯一索引不生效，
    因此先更新再按需插入。
    """
    if verdict not in FEEDBACK_VERDICTS:
        raise ValueError(f"未知反馈结论：{verdict}")
    if not _table_exists(conn, "llm_feedback"):
        raise ValueError("llm_feedback 表未迁移")
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT 1 FROM llm_analysis WHERE analysis_id = %s", (analysis_id,))
        if cur.fetchone() is None:
            return None
        cur.execute(
            """
            UPDATE llm_feedback SET verdict = %s, note = %s, updated_at = now()
            WHERE analysis_id = %s AND owner_id IS NOT DISTINCT FROM %s
            RETURNING *
            """,
            (verdict, note or "", analysis_id, owner_id),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                """
                INSERT INTO llm_feedback (analysis_id, verdict, note, owner_id)
                VALUES (%s, %s, %s, %s)
                RETURNING *
                """,
                (analysis_id, verdict, note or "", owner_id),
            )
            row = cur.fetchone()
    return _feedback_row(dict(require_row(row)))


def load_feedback(
    conn: Connection,
    analysis_id: int,
    owner_id: int | None = None,
) -> dict[str, Any] | None:
    if not _table_exists(conn, "llm_feedback"):
        return None
    clause = " AND owner_id = %s" if owner_id is not None else ""
    params: tuple[Any, ...] = (analysis_id, owner_id) if owner_id is not None else (analysis_id,)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT * FROM llm_feedback WHERE analysis_id = %s{clause}",
            params,
        )
        row = cur.fetchone()
    return _feedback_row(dict(require_row(row))) if row is not None else None


def clear_feedback(
    conn: Connection,
    analysis_id: int,
    owner_id: int | None = None,
) -> bool:
    if not _table_exists(conn, "llm_feedback"):
        return False
    clause = " AND owner_id = %s" if owner_id is not None else ""
    params: tuple[Any, ...] = (analysis_id, owner_id) if owner_id is not None else (analysis_id,)
    with conn.cursor() as cur:
        cur.execute(
            f"DELETE FROM llm_feedback WHERE analysis_id = %s{clause}",
            params,
        )
        return bool(cur.rowcount)


def recent_feedback(
    conn: Connection,
    *,
    limit: int = 50,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "llm_feedback"):
        return []
    clause = "WHERE f.owner_id = %s " if owner_id is not None else ""
    params: tuple[Any, ...] = (owner_id,) if owner_id is not None else ()
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT f.analysis_id, f.verdict, f.note, f.created_at, f.updated_at,
                   a.trade_date, a.symbol, a.model, a.status,
                   a.conclusion->>'conclusion' AS conclusion
            FROM llm_feedback f
            JOIN llm_analysis a USING (analysis_id)
            {clause}ORDER BY f.updated_at DESC
            LIMIT %s
            """,  # noqa: S608 - 仅拼接常量子句
            (*params, int(limit)),
        )
        rows = cur.fetchall()
    items = []
    for row in rows:
        item = _feedback_row(dict(row))
        item.update(
            {
                "trade_date": row["trade_date"].isoformat()
                if row.get("trade_date") is not None
                else None,
                "symbol": row.get("symbol"),
                "model": row.get("model"),
                "status": row.get("status"),
                "conclusion": row.get("conclusion"),
            }
        )
        items.append(item)
    return items


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _aggregate(conn: Connection, key_expr: LiteralString, days: int) -> list[dict[str, Any]]:
    sql = f"""
        WITH win AS (
          SELECT analysis_id, model, prompt_hash, status, latency_ms,
                 coalesce(prompt_tokens, 0) + coalesce(completion_tokens, 0) AS tokens,
                 created_at
          FROM llm_analysis
          WHERE created_at >= now() - make_interval(days => %s)
        ),
        claim AS (
          SELECT {key_expr} AS group_key,
                 count(*) AS checks,
                 count(*) FILTER (WHERE c.verdict IN ('mismatch', 'not_found')) AS bad
          FROM llm_claim_check c JOIN win w USING (analysis_id)
          GROUP BY {key_expr}
        ),
        outcome AS (
          SELECT {key_expr} AS group_key,
                 count(*) FILTER (WHERE o.verdict IN ('hit', 'miss', 'flat')) AS settled,
                 count(*) FILTER (WHERE o.verdict = 'hit') AS hits
          FROM llm_outcome_check o JOIN win w USING (analysis_id)
          GROUP BY {key_expr}
        ),
        feedback AS (
          SELECT {key_expr} AS group_key,
                 count(*) AS total,
                 count(*) FILTER (WHERE f.verdict = 'useful') AS useful
          FROM llm_feedback f JOIN win w USING (analysis_id)
          GROUP BY {key_expr}
        )
        SELECT {key_expr} AS group_key,
               max(w.model) AS model,
               max(w.prompt_hash) AS prompt_hash,
               count(*) AS analyses,
               count(*) FILTER (WHERE w.status = 'ok') AS ok,
               count(*) FILTER (WHERE w.status IN ('schema_error', 'llm_error')) AS errors,
               count(*) FILTER (WHERE w.status = 'fallback') AS fallback,
               count(DISTINCT w.prompt_hash) AS prompt_versions,
               avg(w.latency_ms) FILTER (WHERE w.latency_ms IS NOT NULL) AS avg_latency_ms,
               sum(w.tokens) AS tokens,
               max(w.created_at) AS last_at,
               coalesce(max(cl.checks), 0) AS claim_checks,
               coalesce(max(cl.bad), 0) AS claim_bad,
               coalesce(max(o.settled), 0) AS outcome_settled,
               coalesce(max(o.hits), 0) AS outcome_hits,
               coalesce(max(f.total), 0) AS feedback_total,
               coalesce(max(f.useful), 0) AS feedback_useful
        FROM win w
        LEFT JOIN claim cl ON cl.group_key = {key_expr}
        LEFT JOIN outcome o ON o.group_key = {key_expr}
        LEFT JOIN feedback f ON f.group_key = {key_expr}
        GROUP BY {key_expr}
        ORDER BY analyses DESC, group_key
    """  # noqa: S608 - key 片段来自本模块白名单
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, (int(days),))
        rows = cur.fetchall()
    items = []
    for row in rows:
        claim_checks = int(row["claim_checks"])
        claim_bad = int(row["claim_bad"])
        feedback_total = int(row["feedback_total"])
        item = {
            "key": str(row["group_key"]),
            "model": row["model"],
            "prompt_hash": row["prompt_hash"],
            "analyses": int(row["analyses"]),
            "ok": int(row["ok"]),
            "errors": int(row["errors"]),
            "fallback": int(row["fallback"]),
            "prompt_versions": int(row["prompt_versions"]),
            "ok_rate": _rate(int(row["ok"]), int(row["analyses"])),
            "claim_checks": claim_checks,
            "claim_bad": claim_bad,
            "claim_pass_rate": _rate(claim_checks - claim_bad, claim_checks),
            "outcome_settled": int(row["outcome_settled"]),
            "outcome_hits": int(row["outcome_hits"]),
            "hit_rate": _rate(int(row["outcome_hits"]), int(row["outcome_settled"])),
            "feedback_total": feedback_total,
            "feedback_useful": int(row["feedback_useful"]),
            "useful_rate": _rate(int(row["feedback_useful"]), feedback_total),
            "avg_latency_ms": round(float(row["avg_latency_ms"]), 1)
            if row["avg_latency_ms"] is not None
            else None,
            "tokens": int(row["tokens"] or 0),
            "last_at": row["last_at"].isoformat()
            if isinstance(row.get("last_at"), datetime)
            else row.get("last_at"),
        }
        items.append(item)
    return items


def model_comparison(conn: Connection, *, days: int = DEFAULT_DAYS) -> dict[str, Any]:
    """模型与提示版本两层聚合；窗口内没有分析时返回空列表。"""
    if not _table_exists(conn, "llm_analysis"):
        return {"days": days, "models": [], "prompts": []}
    return {
        "days": int(days),
        "models": _aggregate(conn, "w.model", days),
        "prompts": _aggregate(conn, "w.model || '|' || w.prompt_hash", days),
    }


__all__ = [
    "FEEDBACK_VERDICTS",
    "clear_feedback",
    "load_feedback",
    "model_comparison",
    "recent_feedback",
    "save_feedback",
]
