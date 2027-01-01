"""LLM 分析结果与验证检查的存储（票 64）。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date
from typing import Any, LiteralString

from psycopg.connection import Connection

from quant.core.db import require_row
from quant.core.jsonutil import jsonable


def save_analysis(
    conn: Connection,
    *,
    trade_date: date,
    symbol: str,
    model: str,
    prompt_hash: str,
    evidence_hash: str,
    status: str,
    payload: dict[str, Any] | None,
    error: str | None,
    latency_ms: int | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    code_version: str | None,
) -> int:
    body = payload or {}
    conclusion = {key: body[key] for key in body if key != "claims"} if body else None
    claims = body.get("claims") or []
    citations = _citations(body)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO llm_analysis (
              trade_date, symbol, model, prompt_hash, evidence_hash, status,
              conclusion, claims, citations, error, latency_ms,
              prompt_tokens, completion_tokens, code_version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (trade_date, symbol, model, evidence_hash) DO UPDATE SET
              prompt_hash = EXCLUDED.prompt_hash,
              status = EXCLUDED.status,
              conclusion = EXCLUDED.conclusion,
              claims = EXCLUDED.claims,
              citations = EXCLUDED.citations,
              error = EXCLUDED.error,
              latency_ms = EXCLUDED.latency_ms,
              prompt_tokens = EXCLUDED.prompt_tokens,
              completion_tokens = EXCLUDED.completion_tokens,
              code_version = EXCLUDED.code_version,
              created_at = now()
            RETURNING analysis_id
            """,
            (
                trade_date,
                symbol,
                model,
                prompt_hash,
                evidence_hash,
                status,
                json.dumps(jsonable(conclusion), ensure_ascii=False) if conclusion else None,
                json.dumps(jsonable(claims), ensure_ascii=False),
                json.dumps(citations, ensure_ascii=False),
                error,
                latency_ms,
                prompt_tokens,
                completion_tokens,
                code_version,
            ),
        )
        row = require_row(cur.fetchone())
    return int(row[0])


def load_cached_analysis(
    conn: Connection,
    *,
    trade_date: date,
    symbol: str,
    model: str,
    evidence_hash: str,
) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT analysis_id, prompt_hash, conclusion, claims, citations,
                   latency_ms, prompt_tokens, completion_tokens
            FROM llm_analysis
            WHERE trade_date = %s AND symbol = %s AND model = %s
              AND evidence_hash = %s AND status = 'ok'
            ORDER BY analysis_id DESC LIMIT 1
            """,
            (trade_date, symbol, model, evidence_hash),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "analysis_id": int(row[0]),
        "prompt_hash": str(row[1]),
        "payload": {**(row[2] or {}), "claims": row[3] or []},
        "citations": row[4] or [],
        "latency_ms": row[5],
        "prompt_tokens": row[6],
        "completion_tokens": row[7],
        "cached": True,
    }


def load_analyses(
    conn: Connection,
    trade_date: date,
    *,
    symbol: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[LiteralString] = ["a.trade_date = %s"]
    params: list[Any] = [trade_date]
    if symbol:
        clauses.append("a.symbol = %s")
        params.append(symbol)
    sql = f"""
        SELECT DISTINCT ON (a.symbol)
               a.analysis_id, a.trade_date, a.symbol, a.model, a.status,
               a.conclusion, a.claims, a.citations, a.error, a.latency_ms,
               a.prompt_tokens, a.completion_tokens, a.created_at,
               coalesce(c.checks, 0), coalesce(c.bad, 0),
               coalesce(o.checks, 0), coalesce(o.hits, 0)
        FROM llm_analysis a
        LEFT JOIN (
          SELECT analysis_id, count(*) AS checks,
                 count(*) FILTER (WHERE verdict IN ('mismatch', 'not_found')) AS bad
          FROM llm_claim_check GROUP BY analysis_id
        ) c ON c.analysis_id = a.analysis_id
        LEFT JOIN (
          SELECT analysis_id, count(*) AS checks,
                 count(*) FILTER (WHERE verdict = 'hit') AS hits
          FROM llm_outcome_check GROUP BY analysis_id
        ) o ON o.analysis_id = a.analysis_id
        WHERE {" AND ".join(clauses)}
        ORDER BY a.symbol, a.analysis_id DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return [_analysis_row(row) for row in rows]


def load_analysis(
    conn: Connection,
    trade_date: date,
    symbol: str,
) -> dict[str, Any] | None:
    rows = load_analyses(conn, trade_date, symbol=symbol)
    return rows[0] if rows else None


def load_analysis_by_id(conn: Connection, analysis_id: int) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT a.analysis_id, a.trade_date, a.symbol, a.model, a.status,
                   a.conclusion, a.claims, a.citations, a.error, a.latency_ms,
                   a.prompt_tokens, a.completion_tokens, a.created_at,
                   coalesce(c.checks, 0), coalesce(c.bad, 0),
                   coalesce(o.checks, 0), coalesce(o.hits, 0)
            FROM llm_analysis a
            LEFT JOIN (
              SELECT analysis_id, count(*) AS checks,
                     count(*) FILTER (WHERE verdict IN ('mismatch', 'not_found')) AS bad
              FROM llm_claim_check GROUP BY analysis_id
            ) c ON c.analysis_id = a.analysis_id
            LEFT JOIN (
              SELECT analysis_id, count(*) AS checks,
                     count(*) FILTER (WHERE verdict = 'hit') AS hits
              FROM llm_outcome_check GROUP BY analysis_id
            ) o ON o.analysis_id = a.analysis_id
            WHERE a.analysis_id = %s
            """,
            (analysis_id,),
        )
        row = cur.fetchone()
    return _analysis_row(row) if row is not None else None


def save_claim_checks(
    conn: Connection,
    analysis_id: int,
    checks: Sequence[dict[str, Any]],
) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM llm_claim_check WHERE analysis_id = %s", (analysis_id,))
        cur.executemany(
            """
            INSERT INTO llm_claim_check (
              analysis_id, claim_path, cited_key, expected, actual, verdict, detail
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    analysis_id,
                    str(item.get("claim_path") or ""),
                    str(item.get("cited_key") or ""),
                    json.dumps(jsonable(item.get("expected")), ensure_ascii=False),
                    json.dumps(jsonable(item.get("actual")), ensure_ascii=False),
                    str(item.get("verdict") or "unsupported"),
                    item.get("detail"),
                )
                for item in checks
            ],
        )


def load_claim_checks(conn: Connection, analysis_id: int) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT check_id, claim_path, cited_key, expected, actual, verdict, detail, checked_at
            FROM llm_claim_check WHERE analysis_id = %s ORDER BY check_id
            """,
            (analysis_id,),
        )
        rows = cur.fetchall()
    return [
        {
            "check_id": int(row[0]),
            "claim_path": str(row[1]),
            "cited_key": str(row[2]),
            "expected": row[3],
            "actual": row[4],
            "verdict": str(row[5]),
            "detail": row[6],
            "checked_at": row[7].isoformat() if row[7] is not None else None,
        }
        for row in rows
    ]


def save_outcome_checks(
    conn: Connection,
    analysis_id: int,
    checks: Sequence[dict[str, Any]],
) -> None:
    with conn.cursor() as cur:
        for item in checks:
            cur.execute(
                """
                INSERT INTO llm_outcome_check (
                  analysis_id, horizon_days, base_close, realized_close,
                  realized_return, verdict
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (analysis_id, horizon_days) DO UPDATE SET
                  base_close = EXCLUDED.base_close,
                  realized_close = EXCLUDED.realized_close,
                  realized_return = EXCLUDED.realized_return,
                  verdict = EXCLUDED.verdict,
                  checked_at = now()
                """,
                (
                    analysis_id,
                    int(item["horizon_days"]),
                    item.get("base_close"),
                    item.get("realized_close"),
                    item.get("realized_return"),
                    str(item.get("verdict") or "unavailable"),
                ),
            )


def load_outcome_checks(conn: Connection, analysis_id: int) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT check_id, horizon_days, base_close, realized_close,
                   realized_return, verdict, checked_at
            FROM llm_outcome_check WHERE analysis_id = %s ORDER BY horizon_days
            """,
            (analysis_id,),
        )
        rows = cur.fetchall()
    return [
        {
            "check_id": int(row[0]),
            "horizon_days": int(row[1]),
            "base_close": float(row[2]) if row[2] is not None else None,
            "realized_close": float(row[3]) if row[3] is not None else None,
            "realized_return": float(row[4]) if row[4] is not None else None,
            "verdict": str(row[5]),
            "checked_at": row[6].isoformat() if row[6] is not None else None,
        }
        for row in rows
    ]


def _citations(payload: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for item in payload.get("claims") or []:
        ids.extend(str(value) for value in item.get("evidence_ids") or [])
    for key in ("risks", "catalysts"):
        for item in payload.get(key) or []:
            ids.extend(str(value) for value in item.get("evidence_ids") or [])
    return sorted(set(ids))


def _analysis_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "analysis_id": int(row[0]),
        "trade_date": str(row[1]),
        "symbol": str(row[2]),
        "model": str(row[3]),
        "status": str(row[4]),
        "conclusion": row[5] or {},
        "claims": row[6] or [],
        "citations": row[7] or [],
        "error": row[8],
        "latency_ms": row[9],
        "prompt_tokens": row[10],
        "completion_tokens": row[11],
        "created_at": row[12].isoformat() if row[12] is not None else None,
        "claim_checks": int(row[13]),
        "claim_mismatches": int(row[14]),
        "outcome_checks": int(row[15]),
        "outcome_hits": int(row[16]),
    }
